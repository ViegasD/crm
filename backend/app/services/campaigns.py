"""Resolve marketing permission before queueing and again before broker delivery."""

from contextlib import asynccontextmanager
import re
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import AsyncSessionLocal
from app.models.audit import SecurityAuditLog
from app.models.campaign import Campaign, CampaignPermission, CampaignTarget
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation
from app.models.enums import ContactStatus
from app.models.privacy import PrivacySubject

PHONE = re.compile(r"[1-9][0-9]{7,14}", re.ASCII)
OPT_OUT = {"sair", "parar", "cancelar mensagens", "stop", "unsubscribe"}


def eligible_protocols(workspace_id, channel_id):
    from app.services.shared_whatsapp import inbound_peer

    identity = Conversation.channel_meta["shared_whatsapp_inbound"]["recipient"].astext
    attached_number = select(ContactPhone.id).where(
        ContactPhone.workspace_id == Conversation.workspace_id, ContactPhone.contact_id == Conversation.contact_id,
        ContactPhone.phone == identity,
    ).exists()
    withheld = select(PrivacySubject.contact_id).where(
        PrivacySubject.workspace_id == Conversation.workspace_id,
        PrivacySubject.contact_id == Conversation.contact_id,
        (PrivacySubject.consent == "withdrawn") | PrivacySubject.anonymized_at.is_not(None),
    ).exists()
    return select(Conversation, Contact, CampaignPermission).join(
        Contact, and_(Contact.id == Conversation.contact_id, Contact.workspace_id == Conversation.workspace_id),
    ).outerjoin(CampaignPermission, and_(
        CampaignPermission.workspace_id == Conversation.workspace_id, CampaignPermission.contact_id == Contact.id,
        CampaignPermission.channel_account_id == Conversation.channel_account_id, CampaignPermission.number == identity,
    )).where(
        Conversation.workspace_id == workspace_id, Conversation.channel_account_id == channel_id,
        Conversation.is_private.is_(False), Conversation.channel_meta["is_group"].astext.is_distinct_from("true"),
        Contact.status != ContactStatus.blocked, identity.op("~")(PHONE.pattern), attached_number, ~withheld,
    )


async def set_permission(db, *, workspace_id, channel_id, contact_id, number, actor_id, granted, source):
    values = {
        "workspace_id": workspace_id, "contact_id": contact_id, "actor_id": actor_id, "granted": granted,
        "source": source, "revision": uuid4(),
    }
    query = insert(CampaignPermission).values(channel_account_id=channel_id, number=number, **values)
    await db.execute(query.on_conflict_do_update(
        index_elements=[CampaignPermission.channel_account_id, CampaignPermission.number],
        set_={**values, "updated_at": func.now()},
        where=CampaignPermission.workspace_id == workspace_id,
    ))


async def maybe_opt_out(db, channel, conversation, event) -> bool:
    if not (event.provider == "meta_cloud" and not event.is_group and isinstance(event.contact_phone, str)
            and PHONE.fullmatch(event.contact_phone)):
        return False
    text = " ".join((event.text or "").strip().casefold().split()).rstrip(".!")
    if text not in OPT_OUT:
        return False
    await set_permission(
        db, workspace_id=channel.workspace_id, channel_id=channel.id, contact_id=conversation.contact_id,
        number=event.contact_phone, actor_id=None, granted=False, source="incoming",
    )
    db.add(SecurityAuditLog(
        workspace_id=channel.workspace_id, action="whatsapp_campaign_withdrawn",
        target_id=conversation.contact_id, target_type="whatsapp_campaign", new_value={"source": "incoming"},
    ))
    return True


@asynccontextmanager
async def authorize_campaign_send(message, channel, marker):
    """Hold the launch and permission rows while the provider accepts the message."""
    try:
        campaign_id = UUID(marker["campaign_id"])
    except (ValueError, TypeError, KeyError):
        yield 409
        return
    async with AsyncSessionLocal() as db:
        campaign = await db.scalar(select(Campaign).where(
            Campaign.id == campaign_id, Campaign.workspace_id == channel.workspace_id,
            Campaign.channel_account_id == channel.id, Campaign.status == "queued",
        ).with_for_update(read=True))
        if campaign is None:
            yield 409
            return
        target = await db.scalar(select(CampaignTarget).where(
            CampaignTarget.campaign_id == campaign_id, CampaignTarget.message_id == message.id,
            CampaignTarget.conversation_id == message.conversation_id, CampaignTarget.number == marker["to"],
        ))
        row = (await db.execute(eligible_protocols(channel.workspace_id, channel.id).where(
            Conversation.id == message.conversation_id, CampaignPermission.granted.is_(True),
        ))).one_or_none()
        if target is None or row is None:
            yield 409
            return
        _, contact, _ = row
        permission = await db.scalar(select(CampaignPermission).where(
            CampaignPermission.channel_account_id == channel.id, CampaignPermission.number == target.number,
            CampaignPermission.workspace_id == channel.workspace_id, CampaignPermission.contact_id == contact.id,
            CampaignPermission.revision == target.permission_revision, CampaignPermission.granted.is_(True),
        ).with_for_update(read=True))
        yield None if permission else 409
