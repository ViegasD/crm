"""Queue and reconcile opted-in satisfaction surveys on official WhatsApp."""

from datetime import datetime, timedelta, timezone
import os
import re
import secrets
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models.channel import ChannelAccount
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation
from app.models.enums import ContactStatus, ConversationStatus, MessageType
from app.models.privacy import PrivacySubject
from app.models.stage9_extras import CsatSurvey
from app.schemas.message import SendMessageRequest
from app.services.notifier import dispatch


SURVEY_WINDOW = timedelta(days=30)
LIVE_STATUSES = {"sent", "delivered", "read", "responded"}


def survey_origin():
    origin = os.getenv("CRM_PUBLIC_WEB_URL", "").rstrip("/")
    try:
        parsed = urlsplit(origin)
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and not parsed.path and not parsed.query and not parsed.fragment):
            return origin
    except ValueError:
        pass
    return None


def remember_whatsapp_inbound(conversation, event, automation_allowed, now):
    recipient = event.contact_phone
    try:
        at = datetime.fromisoformat(event.timestamp)
    except (ValueError, TypeError):
        return
    if (not at.tzinfo or at > now + timedelta(minutes=5)
            or not isinstance(recipient, str) or not re.fullmatch(r"[1-9][0-9]{6,14}", recipient)):
        return
    stamp = int(min(at, now).timestamp())
    metadata = conversation.channel_meta or {}
    if stamp >= (metadata.get("shared_whatsapp_inbound") or {}).get("at", 0):
        conversation.channel_meta = {**metadata, "shared_whatsapp_inbound": {
            "recipient": recipient, "at": stamp, "automation_allowed": automation_allowed is True,
        }}


def survey_window(conversation, now):
    metadata = conversation.channel_meta or {}
    inbound = metadata.get("shared_whatsapp_inbound") or {}
    at = inbound.get("at")
    if (conversation.is_private or metadata.get("is_group") or inbound.get("automation_allowed") is not True
            or not isinstance(at, int) or not 0 <= int(now.timestamp()) - at < 86_400):
        return None
    return inbound["recipient"], at + 86_400


async def survey_for(db, conversation):
    return await db.scalar(select(CsatSurvey).where(
        CsatSurvey.workspace_id == conversation.workspace_id,
        CsatSurvey.conversation_id == conversation.id,
        CsatSurvey.delivery_status != "unverified",
    ).order_by(CsatSurvey.sent_at.desc()).limit(1))


async def available(db, conversation):
    from app.services.shared_whatsapp import active, broker_config, enrolled

    window = survey_window(conversation, datetime.now(timezone.utc))
    if not window or not survey_origin() or not broker_config():
        return False
    channel = await db.get(ChannelAccount, conversation.channel_account_id)
    return bool(channel and channel.workspace_id == conversation.workspace_id and active(channel)
                and enrolled(channel) and not await survey_for(db, conversation)
                and await permitted(db, conversation, window[0]))


async def queue_survey(db, conversation, actor_id):
    from app.services.shared_whatsapp import queue_message

    if await survey_for(db, conversation):
        return
    if not await available(db, conversation):
        raise HTTPException(409, "A pesquisa não pode ser enviada neste canal ou a janela de atendimento expirou.")
    now = datetime.now(timezone.utc)
    window = survey_window(conversation, now)
    origin = survey_origin()
    if not window or not origin:
        raise HTTPException(409, "A janela de atendimento expirou.")
    recipient, until = window
    channel = await db.get(ChannelAccount, conversation.channel_account_id)
    token = secrets.token_urlsafe(24)
    survey = CsatSurvey(
        workspace_id=conversation.workspace_id, conversation_id=conversation.id, contact_id=conversation.contact_id,
        assignee_id=conversation.assignee_id, sector_id=conversation.sector_id, token=token,
        delivery_status="queued", sent_at=now,
    )
    db.add(survey)
    await db.flush()
    await queue_message(
        db, channel, conversation, actor_id,
        SendMessageRequest(content=f"Como foi seu atendimento? Avalie em {origin}/avaliar/{token}", type=MessageType.text),
        survey.id, automation={"recipient": recipient, "window_until": until, "csat_survey_id": str(survey.id)},
    )


async def permitted(db, conversation, recipient):
    contact = await db.get(Contact, conversation.contact_id)
    subject = await db.get(PrivacySubject, (conversation.workspace_id, conversation.contact_id))
    if (not contact or contact.workspace_id != conversation.workspace_id or contact.status == ContactStatus.blocked
            or (subject and (subject.consent == "withdrawn" or subject.anonymized_at is not None))):
        return False
    return bool(await db.scalar(select(ContactPhone.id).where(
        ContactPhone.workspace_id == conversation.workspace_id,
        ContactPhone.contact_id == conversation.contact_id, ContactPhone.phone == recipient,
    ).limit(1)))


async def can_dispatch(message, channel, marker, now):
    async with AsyncSessionLocal() as db:
        survey = await db.get(CsatSurvey, UUID(marker["csat_survey_id"]))
        conversation = await db.get(Conversation, message.conversation_id)
        if (not survey or not conversation or survey.workspace_id != channel.workspace_id
                or survey.conversation_id != conversation.id or survey.contact_id != conversation.contact_id
                or survey.delivery_status != "queued" or conversation.workspace_id != channel.workspace_id
                or conversation.channel_account_id != channel.id or conversation.status != ConversationStatus.resolved):
            return False
        window = survey_window(conversation, now)
        return bool(window and window[0] == marker["to"] and await permitted(db, conversation, window[0]))


async def record_delivery(db, message, status):
    survey_id = (message.metadata_.get("shared_whatsapp") or {}).get("csat_survey_id")
    if not survey_id:
        return
    survey = await db.get(CsatSurvey, UUID(survey_id), with_for_update=True)
    if (survey and survey.workspace_id == message.workspace_id and survey.conversation_id == message.conversation_id
            and survey.responded_at is None):
        previous = survey.delivery_status
        survey.delivery_status = status
        if previous == "queued" and status in LIVE_STATUSES:
            survey.sent_at = datetime.now(timezone.utc)


def can_respond(survey):
    return bool(survey and survey.delivery_status in LIVE_STATUSES
                and datetime.now(timezone.utc) - survey.sent_at < SURVEY_WINDOW)


async def record_response(token: str, score: int, feedback: str | None) -> CsatSurvey | None:
    if not (1 <= score <= 5):
        return None
    async with AsyncSessionLocal() as db:
        survey = await db.scalar(select(CsatSurvey).where(CsatSurvey.token == token).with_for_update())
        if not can_respond(survey) or survey.responded_at is not None:
            return survey if can_respond(survey) else None
        subject = await db.get(PrivacySubject, (survey.workspace_id, survey.contact_id)) if survey.contact_id else None
        if subject and (subject.consent == "withdrawn" or subject.anonymized_at is not None):
            return None
        survey.score = score
        survey.feedback = feedback
        survey.responded_at = datetime.now(timezone.utc)
        survey.delivery_status = "responded"
        await db.commit()
    await dispatch(
        survey.workspace_id, event_type="csat.responded", title=f"CSAT response: {score}/5", body="",
        payload={"conversation_id": str(survey.conversation_id), "score": score},
    )
    return survey
