"""Issue official WhatsApp invitations and redeem them into isolated webchat protocols."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
from secrets import token_urlsafe
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.database import AsyncSessionLocal
from app.core.encryption import decrypt_payload, encrypt_payload
from app.models.channel import ChannelAccount
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation, ConversationEvent, ConversationParticipant, Message
from app.models.enums import ChannelType, ContactStatus, ConversationStatus, ConvEventType, SenderType, WhatsAppProvider
from app.models.privacy import PrivacySubject
from app.models.webchat import WebchatSession, WebchatSite
from app.models.webchat_continuity import WebchatContinuity, WebchatDeviceHandoff
from app.models.workspace import UserWorkspaceMembership
from app.schemas.message import SendMessageRequest
from app.services import shared_whatsapp, webchat
from app.services.conversation_service import get_visible_conversation_or_404


INVITE_TTL = timedelta(minutes=15)
DEVICE_HANDOFF_TTL = timedelta(minutes=5)
WHATSAPP_WINDOW = timedelta(hours=24)
OUTBOX_MARKER = "webchat_continuity_id"
ENC_PAYLOAD = "webchat_continuity_payload"
PUBLIC_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


def unavailable() -> HTTPException:
    return HTTPException(404, "Link de atendimento indisponível.", headers=PUBLIC_HEADERS)


def _ineligible() -> HTTPException:
    return HTTPException(409, "Não é possível continuar este atendimento pelo chat.")


def _public_origin() -> str | None:
    origin = os.getenv("CRM_PUBLIC_WEB_URL", "").rstrip("/")
    if any(char.isspace() or ord(char) < 32 for char in origin) or any(char in origin for char in "\\?#"):
        return None
    try:
        url = urlsplit(origin)
        if url.scheme == "https" and url.hostname and url.username is None and not url.path and url.port != 0:
            return origin
    except ValueError:
        pass
    return None


def _proof(source: Conversation, now: datetime) -> tuple[str, datetime] | None:
    metadata = source.channel_meta or {}
    inbound = metadata.get("shared_whatsapp_inbound")
    if (
        source.status == ConversationStatus.resolved or metadata.get("is_group") or metadata.get("group_jid")
        or not isinstance(inbound, dict) or inbound.get("automation_allowed") is not True
    ):
        return None
    peer, timestamp = inbound.get("recipient"), inbound.get("at")
    if (
        not isinstance(peer, str) or not re.fullmatch(r"[1-9][0-9]{6,14}", peer)
        or type(timestamp) is not int or not 0 <= now.timestamp() - timestamp < WHATSAPP_WINDOW.total_seconds()
    ):
        return None
    return peer, datetime.fromtimestamp(timestamp, timezone.utc) + WHATSAPP_WINDOW


def _blocked_subject(workspace_id, contact_id):
    return select(PrivacySubject.contact_id).where(
        PrivacySubject.workspace_id == workspace_id, PrivacySubject.contact_id == contact_id,
        or_(PrivacySubject.consent == "withdrawn", PrivacySubject.anonymized_at.is_not(None)),
    ).exists()


async def _pin_contact(db: AsyncSession, workspace_id: UUID, contact_id: UUID) -> bool:
    # Privacy writes take this lock before changing consent or anonymizing a contact.
    return bool(await db.scalar(select(Contact.id).where(
        Contact.id == contact_id, Contact.workspace_id == workspace_id, Contact.status != ContactStatus.blocked,
    ).with_for_update()))


async def _destination(db: AsyncSession, source: Conversation, now: datetime):
    proof = _proof(source, now)
    if proof is None:
        return None
    channel = await db.get(ChannelAccount, source.channel_account_id)
    if (
        channel is None or channel.workspace_id != source.workspace_id or channel.channel_type != ChannelType.whatsapp
        or channel.provider != WhatsAppProvider.meta_cloud or not channel.is_official
        or not (channel.waba_id and channel.phone_number_id)
        or not shared_whatsapp.active(channel) or not shared_whatsapp.enrolled(channel)
    ):
        return None
    peer, window_end = proof
    permitted = await db.scalar(select(ContactPhone.id).join(Contact, and_(
        Contact.id == ContactPhone.contact_id, Contact.workspace_id == ContactPhone.workspace_id,
    )).where(
        ContactPhone.workspace_id == source.workspace_id, ContactPhone.contact_id == source.contact_id,
        ContactPhone.phone == peer, Contact.status != ContactStatus.blocked,
        ~_blocked_subject(source.workspace_id, source.contact_id),
    ).limit(1))
    return (channel, peer, window_end) if permitted else None


def _sites(workspace_id: UUID):
    return webchat._available_sites().where(WebchatSite.workspace_id == workspace_id)


async def _site(db: AsyncSession, workspace_id: UUID, site_id: UUID):
    return (await db.execute(_sites(workspace_id).where(WebchatSite.id == site_id)
                             .with_for_update(read=True, of=(WebchatSite, ChannelAccount)))).one_or_none()


def _link_already_issued(workspace_id: UUID, source_id: UUID, now: datetime):
    return select(WebchatContinuity.id).where(
        WebchatContinuity.workspace_id == workspace_id, WebchatContinuity.source_conversation_id == source_id,
        or_(
            WebchatContinuity.redeemed_at.is_not(None),
            and_(WebchatContinuity.revoked_at.is_(None), WebchatContinuity.expires_at > now),
        ),
    ).limit(1)


async def available_sites(db: AsyncSession, workspace_id: UUID, source_id: UUID, actor_id: UUID):
    source = await get_visible_conversation_or_404(db, workspace_id, source_id, actor_id)
    now = _now()
    if (not _public_origin() or not shared_whatsapp.broker_config()
            or not await _destination(db, source, now)
            or await db.scalar(_link_already_issued(workspace_id, source_id, now))):
        return []
    return (await db.execute(_sites(workspace_id).order_by(WebchatSite.display_name, WebchatSite.id))).scalars().all()


async def linked_protocol(db: AsyncSession, workspace_id: UUID, conversation_id: UUID, actor_id: UUID):
    thread = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor_id)
    row = (await db.execute(select(WebchatContinuity.source_conversation_id, WebchatSession.conversation_id).join(
        WebchatSession, WebchatSession.id == WebchatContinuity.session_id,
    ).where(
        WebchatContinuity.workspace_id == workspace_id, WebchatContinuity.contact_id == thread.contact_id,
        WebchatContinuity.redeemed_at.is_not(None), WebchatContinuity.revoked_at.is_(None),
        or_(WebchatContinuity.source_conversation_id == conversation_id, WebchatSession.conversation_id == conversation_id),
    ).limit(1))).one_or_none()
    if not row:
        return None
    from_webchat = row[1] == conversation_id
    target_id = row[0] if from_webchat else row[1]
    if target_id is None:
        return None
    try:
        target = await get_visible_conversation_or_404(db, workspace_id, target_id, actor_id)
    except HTTPException:
        return None
    if target.contact_id == thread.contact_id:
        return {"conversation_id": target.id, "channel": "whatsapp" if from_webchat else "live_chat"}
    return None


async def issue(db: AsyncSession, workspace_id: UUID, source_id: UUID, actor_id: UUID, site_id: UUID):
    source = await get_visible_conversation_or_404(db, workspace_id, source_id, actor_id)
    contact_id = source.contact_id
    if not await _pin_contact(db, workspace_id, contact_id):
        raise _ineligible()
    source = await get_visible_conversation_or_404(db, workspace_id, source_id, actor_id, lock=True)
    if source.contact_id != contact_id:
        raise _ineligible()
    if await _site(db, workspace_id, site_id) is None:
        raise HTTPException(404, "Chat indisponível neste workspace.")
    return await _queue_invitation(db, source, site_id, actor_id=actor_id)


async def issue_for_document_request(db, source, request):
    return await issue_for_flow_request(db, source, document_request_id=request.id)


async def issue_for_flow_request(db, source, **request_ref):
    # The flow has already locked the contact before writing the demand.
    sites = (await db.scalars(_sites(source.workspace_id).with_only_columns(WebchatSite.id).limit(2))).all()
    if len(sites) != 1 or await _site(db, source.workspace_id, sites[0]) is None:
        return None
    return await _queue_invitation(db, source, sites[0], **request_ref)


async def _queue_invitation(db, source, site_id, *, actor_id=None, document_request_id=None, booking_request_id=None):
    origin = _public_origin()
    if not origin or not shared_whatsapp.broker_config():
        raise HTTPException(503, "O envio de links de atendimento está indisponível.")
    now = _now()
    destination = await _destination(db, source, now)
    if destination is None or await db.scalar(_link_already_issued(source.workspace_id, source.id, now)):
        raise _ineligible()
    channel, peer, window_end = destination
    token = token_urlsafe(32)
    invite = WebchatContinuity(
        id=uuid4(), workspace_id=source.workspace_id, source_conversation_id=source.id, source_channel_id=channel.id,
        contact_id=source.contact_id, site_id=site_id, actor_id=actor_id, token_hash=_digest(token),
        created_at=now, expires_at=min(now + INVITE_TTL, window_end),
    )
    if document_request_id:
        content = "Convite para enviar o documento pelo chat."
        prompt = "Envie o documento solicitado neste atendimento pelo chat"
    elif booking_request_id:
        content = "Convite para agendar pelo chat."
        prompt = "Escolha um horário para seu atendimento pelo chat"
    else:
        content = "Convite para continuar o atendimento pelo chat."
        prompt = "Continue seu atendimento pelo chat"
    message = await shared_whatsapp.queue_message(
        db, channel, source, actor_id or channel.id, SendMessageRequest(content=content),
        invite.id, automation={"recipient": peer, "window_until": int(invite.expires_at.timestamp())},
    )
    link = f"{origin}/webchat/{site_id}/join#{token}"
    message.metadata_ = {**message.metadata_, "shared_whatsapp": {
        **message.metadata_["shared_whatsapp"],
        OUTBOX_MARKER: str(invite.id),
        ENC_PAYLOAD: encrypt_payload({"text": f"{prompt}: {link}"}),
        **({"document_request_id": str(document_request_id)} if document_request_id else {}),
        **({"booking_request_id": str(booking_request_id)} if booking_request_id else {}),
    }}
    invite.message_id = message.id
    db.add(invite)
    await db.flush()
    return invite


def outbox_content(marker: dict) -> dict:
    """Transport-only content. The message shown in the CRM remains redacted."""
    try:
        body = decrypt_payload(marker[ENC_PAYLOAD])["text"]
        if not isinstance(body, str) or not body:
            raise ValueError
    except (InvalidTag, KeyError, TypeError, ValueError):
        raise ValueError("Webchat continuity payload unavailable") from None
    return {"type": "text", "text": {"body": body, "preview_url": False}}


def _pending(invite: WebchatContinuity, now: datetime) -> bool:
    return invite.revoked_at is None and invite.redeemed_at is None and now < invite.expires_at


async def _current_source(db: AsyncSession, invite: WebchatContinuity):
    if invite.source_conversation_id is None:
        return None
    source = await db.get(Conversation, invite.source_conversation_id, with_for_update=True, populate_existing=True)
    if source and (source.workspace_id, source.contact_id, source.channel_account_id) == (
        invite.workspace_id, invite.contact_id, invite.source_channel_id,
    ):
        return source
    return None


def _matches_message(invite: WebchatContinuity, message: Message, marker: dict) -> bool:
    return (
        message.id == invite.message_id and message.workspace_id == invite.workspace_id
        and message.conversation_id == invite.source_conversation_id and marker.get(OUTBOX_MARKER) == str(invite.id)
        and marker.get("automated") is True and marker.get("window_until") == int(invite.expires_at.timestamp())
    )


async def _issuer_can_send(db, invite, source, marker):
    if invite.actor_id is None:
        if booking_id := marker.get("booking_request_id"):
            from app.services.service_booking import validate_automatic_invitation as validate_booking

            return not source.is_private and await validate_booking(db, booking_id, invite, source)
        from app.services.document_requests import validate_automatic_invitation

        return not source.is_private and await validate_automatic_invitation(
            db, marker.get("document_request_id"), invite, source,
        )
    if not await db.scalar(select(UserWorkspaceMembership.id).where(
        UserWorkspaceMembership.workspace_id == invite.workspace_id,
        UserWorkspaceMembership.user_id == invite.actor_id,
    )):
        return False
    try:
        await get_visible_conversation_or_404(db, invite.workspace_id, source.id, invite.actor_id)
    except HTTPException:
        return False
    return True


@asynccontextmanager
async def authorize_send(message: Message, channel: ChannelAccount, marker: dict, now: datetime):
    """Hold the contact lock until the broker call returns, serializing privacy withdrawal with dispatch."""
    try:
        invite_id = UUID(marker[OUTBOX_MARKER])
    except (KeyError, TypeError, ValueError, AttributeError):
        yield 409
        return
    async with AsyncSessionLocal.begin() as db:
        invite = await db.get(WebchatContinuity, invite_id)
        if (
            invite is None or invite.workspace_id != channel.workspace_id or invite.source_channel_id != channel.id
            or not _matches_message(invite, message, marker)
            or not await _pin_contact(db, invite.workspace_id, invite.contact_id)
        ):
            yield 409
            return
        await db.refresh(invite)
        if not _pending(invite, now):
            yield 410 if now >= invite.expires_at else 409
            return
        source = await _current_source(db, invite)
        if source is None or not await _issuer_can_send(db, invite, source, marker):
            yield 409
            return
        destination = await _destination(db, source, now)
        if (
            destination is None or destination[1] != marker.get("to")
            or await _site(db, invite.workspace_id, invite.site_id) is None
        ):
            yield 409
            return
        yield None


async def redeem(db: AsyncSession, site_id: UUID, token: str):
    if not webchat.TOKEN_FORMAT.fullmatch(token):
        raise unavailable()
    invitation_query = select(WebchatContinuity).where(
        WebchatContinuity.site_id == site_id, WebchatContinuity.token_hash == _digest(token),
    )
    invite = await db.scalar(invitation_query)
    if invite is None or not _pending(invite, _now()):
        raise unavailable()
    if not await _pin_contact(db, invite.workspace_id, invite.contact_id):
        raise unavailable()
    # Both the token check and the new session are committed together.
    invite = await db.scalar(invitation_query.with_for_update().execution_options(populate_existing=True))
    if invite is None or not _pending(invite, _now()):
        raise unavailable()
    source = await _current_source(db, invite)
    target = await _site(db, invite.workspace_id, site_id)
    if source is None or target is None:
        raise unavailable()
    message = await db.get(Message, invite.message_id) if invite.message_id else None
    marker = (message.metadata_ or {}).get("shared_whatsapp", {}) if message else {}
    now = _now()
    destination = await _destination(db, source, now)
    if (not _pending(invite, now) or not message or not _matches_message(invite, message, marker)
            or destination is None or marker.get("to") != destination[1]):
        raise unavailable()
    if marker.get("state") == "queued":
        raise HTTPException(409, "O WhatsApp ainda está confirmando o envio.", headers=PUBLIC_HEADERS)
    if marker.get("state") != "confirmed" or message.provider_status == "failed":
        raise unavailable()
    site, channel = target
    conversation = Conversation(
        workspace_id=invite.workspace_id, channel_account_id=channel.id, contact_id=invite.contact_id,
        assignee_id=source.assignee_id, sector_id=channel.sector_id, is_private=source.is_private,
        channel_meta={"webchat_continuity": True},
    )
    db.add(conversation)
    await db.flush()
    if source.is_private:
        participants = await db.scalars(select(ConversationParticipant.user_id).where(
            ConversationParticipant.workspace_id == source.workspace_id,
            ConversationParticipant.conversation_id == source.id,
        ))
        db.add_all(ConversationParticipant(
            workspace_id=source.workspace_id, conversation_id=conversation.id, user_id=user_id,
        ) for user_id in participants)
    db.add_all([
        ConversationEvent(
            workspace_id=site.workspace_id, conversation_id=conversation.id,
            type=ConvEventType.new_protocol_created, actor_type="system", payload={"reason": "webchat_continuity"},
        ),
        ConversationEvent(
            workspace_id=site.workspace_id, conversation_id=conversation.id,
            type=ConvEventType.opened, actor_type="system", payload={},
        ),
    ])
    resume_token = token_urlsafe(32)
    session = WebchatSession(
        site_id=site.id, conversation_id=conversation.id, contact_id=invite.contact_id,
        token_hash=_digest(resume_token), expires_at=now + webchat.SESSION_TTL,
    )
    db.add(session)
    await db.flush()
    invite.redeemed_at = now
    invite.session_id = session.id
    await db.flush()
    return session, conversation, resume_token


def session_allowed():
    """Add to webchat._active_sessions() for both visitor and agent use."""
    linked = select(WebchatContinuity.id).where(WebchatContinuity.session_id == WebchatSession.id)
    verified = linked.where(
        WebchatContinuity.workspace_id == Conversation.workspace_id,
        WebchatContinuity.contact_id == WebchatSession.contact_id,
        WebchatContinuity.site_id == WebchatSession.site_id,
        WebchatContinuity.redeemed_at.is_not(None), WebchatContinuity.revoked_at.is_(None),
        WebchatContinuity.source_conversation_id.is_not(None),
        ~_blocked_subject(Conversation.workspace_id, WebchatSession.contact_id),
        Contact.status != ContactStatus.blocked,
    ).correlate(WebchatSession, Conversation, Contact)
    return or_(and_(
        ~linked.exists(), Conversation.channel_meta["webchat_continuity"].as_boolean().is_distinct_from(True),
    ), verified.exists())


def _device_session(site_id: UUID, proof):
    return webchat._active_sessions().add_columns(proof).join(proof, and_(
        proof.session_id == WebchatSession.id, proof.site_id == WebchatSite.id,
        proof.workspace_id == WebchatSite.workspace_id, proof.contact_id == WebchatSession.contact_id,
    )).where(WebchatSite.id == site_id)


async def _lock_device_session(db: AsyncSession, query):
    row = (await db.execute(query())).one_or_none()
    if row is None:
        raise unavailable()
    _, _, session, conversation, *_ = row
    if not await _pin_contact(db, conversation.workspace_id, session.contact_id):
        raise unavailable()
    # Take the contact lock before the conversation lock, as in WhatsApp issuance.
    await db.scalar(select(Conversation.id).where(Conversation.id == conversation.id).with_for_update())
    # Recheck credentials, expiry and consent after waiting for either lock.
    row = (await db.execute(query().execution_options(populate_existing=True))).one_or_none()
    if row is None:
        raise unavailable()
    return row


def _bearer_hash(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not webchat.TOKEN_FORMAT.fullmatch(token):
        raise unavailable()
    return _digest(token)


async def issue_device_handoff(db: AsyncSession, site_id: UUID, authorization: str):
    digest = _bearer_hash(authorization)
    proof_alias = aliased(WebchatContinuity)

    def query():
        return _device_session(site_id, proof_alias).where(
            WebchatSession.token_hash == digest, Conversation.status != ConversationStatus.resolved,
        )

    _, _, session, _, proof = await _lock_device_session(db, query)
    token = token_urlsafe(32)
    expires_at = min(_now() + DEVICE_HANDOFF_TTL, session.expires_at)
    await db.merge(WebchatDeviceHandoff(
        continuity_id=proof.id, token_hash=_digest(token), session_token_hash=session.token_hash, expires_at=expires_at,
    ))
    return token, expires_at


async def redeem_device_handoff(db: AsyncSession, site_id: UUID, token: str):
    if not webchat.TOKEN_FORMAT.fullmatch(token):
        raise unavailable()
    digest = _digest(token)
    proof = aliased(WebchatContinuity)

    def query():
        return _device_session(site_id, proof).add_columns(WebchatDeviceHandoff).join(
            WebchatDeviceHandoff, WebchatDeviceHandoff.continuity_id == proof.id,
        ).where(
            WebchatDeviceHandoff.token_hash == digest,
            WebchatDeviceHandoff.session_token_hash == WebchatSession.token_hash,
            WebchatDeviceHandoff.expires_at > _now(),
            Conversation.status != ConversationStatus.resolved,
        )

    _, _, session, _, _, handoff = await _lock_device_session(db, query)
    resume_token = token_urlsafe(32)
    session.token_hash = _digest(resume_token)
    await db.delete(handoff)
    return session, resume_token


async def logout_device(db: AsyncSession, site_id: UUID, authorization: str):
    digest = _bearer_hash(authorization)
    proof_alias = aliased(WebchatContinuity)

    def query():
        return _device_session(site_id, proof_alias).where(WebchatSession.token_hash == digest)

    _, _, session, _, proof = await _lock_device_session(db, query)
    await db.execute(delete(WebchatDeviceHandoff).where(WebchatDeviceHandoff.continuity_id == proof.id))
    session.expires_at = _now()


async def revoke_for_contact(db: AsyncSession, workspace_id: UUID, contact_id: UUID) -> None:
    """Persist withdrawal in the existing privacy transaction while it holds the contact lock."""
    await db.execute(delete(WebchatDeviceHandoff).where(WebchatDeviceHandoff.continuity_id.in_(
        select(WebchatContinuity.id).where(
            WebchatContinuity.workspace_id == workspace_id, WebchatContinuity.contact_id == contact_id,
        ),
    )))
    await db.execute(update(WebchatContinuity).where(
        WebchatContinuity.workspace_id == workspace_id, WebchatContinuity.contact_id == contact_id,
        WebchatContinuity.revoked_at.is_(None),
    ).values(revoked_at=_now()))


async def revoke_invitation(db: AsyncSession, workspace_id: UUID, message_id: UUID) -> None:
    await db.execute(update(WebchatContinuity).where(
        WebchatContinuity.workspace_id == workspace_id, WebchatContinuity.message_id == message_id,
        WebchatContinuity.redeemed_at.is_(None), WebchatContinuity.revoked_at.is_(None),
    ).values(revoked_at=_now()))
