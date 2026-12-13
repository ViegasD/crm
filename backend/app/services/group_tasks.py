"""Availability and provenance for WhatsApp group operations."""

import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.channel import ChannelAccount
from app.models.contact import ContactPhone
from app.models.conversation import Conversation, Message
from app.models.enums import ChannelType, MessageOrigin, SenderType, WhatsAppProvider


PARTICIPANT = re.compile(r"[0-9]+(?::[0-9]+)?@(?:s\.whatsapp\.net|lid)", re.ASCII)


def bound_group(conversation: Conversation) -> str | None:
    group = (conversation.channel_meta or {}).get("group_jid")
    return group if isinstance(group, str) and group.endswith("@g.us") else None


def group_tasks_available(conversation: Conversation, channel: ChannelAccount | None) -> bool:
    return bool(
        channel
        and channel.workspace_id == conversation.workspace_id
        and channel.channel_type == ChannelType.whatsapp
        and channel.provider in {WhatsAppProvider.evolution_baileys, WhatsAppProvider.evolution_cloud}
        and bound_group(conversation) is not None
    )


async def group_message_participant(
    db: AsyncSession, conversation: Conversation, message_id: UUID,
) -> tuple[str, str | None]:
    message = await db.scalar(select(Message).where(
        Message.id == message_id,
        Message.workspace_id == conversation.workspace_id,
        Message.conversation_id == conversation.id,
        Message.sender_type == SenderType.contact,
        Message.sender_id == conversation.contact_id,
        Message.origin == MessageOrigin.customer,
    ).with_for_update(read=True, key_share=True))
    metadata = (message.metadata_ or {}) if message else {}
    participant = metadata.get("group_participant_id")
    group = metadata.get("group_jid")
    if (
        metadata.get("is_group") is not True
        or not isinstance(participant, str)
        or len(participant) > 64
        or not PARTICIPANT.fullmatch(participant)
        or not group or group != bound_group(conversation)
    ):
        raise HTTPException(422, "Escolha uma mensagem recebida com participante identificado.")
    matches = await db.scalar(select(ContactPhone.id).where(
        ContactPhone.workspace_id == conversation.workspace_id,
        ContactPhone.contact_id == conversation.contact_id,
        ContactPhone.phone == group,
    ).limit(1))
    if not matches:
        raise HTTPException(422, "A mensagem não corresponde ao grupo desta conversa.")
    name = metadata.get("sender_name")
    return participant, (name.strip()[:160] or None) if isinstance(name, str) else None
