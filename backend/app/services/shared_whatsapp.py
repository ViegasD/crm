"""Shared-number outbox and conversation projection for the CRM."""

import asyncio
from datetime import datetime, timezone
import logging
import os
from time import time
from urllib.parse import urlsplit
from uuid import UUID, uuid5

from fastapi import HTTPException
import httpx
from sqlalchemy import or_, select

from app.core.database import AsyncSessionLocal
from app.core.encryption import decrypt_payload
from app.models.channel import ChannelAccount, ChannelCredential
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation, Message, MessageIdentity
from app.models.enums import ChannelAccountStatus, ContactStatus, MessageOrigin, MessageType, SenderType, WhatsAppProvider


logger = logging.getLogger(__name__)
IDENTITY_NAMESPACE = UUID("e34b17f4-be14-492f-a786-24199f973a16")
DELIVERY_ORDER = {"queued": 0, "sent": 1, "failed": 1, "delivered": 2, "read": 3}
META_SIGNUP_MARKER = "crm:meta-embedded-signup"


def enrolled_ids():
    configured = os.getenv("WHATSAPP_ROUTER_CONNECTION_IDS", "")
    return frozenset(UUID(value.strip()) for value in configured.split(",") if value.strip())


def enrolled(channel):
    return channel.provider == WhatsAppProvider.meta_cloud and (
        managed_signup(channel) or channel.id in enrolled_ids()
    )


def managed_signup(channel):
    return channel.provider == WhatsAppProvider.meta_cloud and channel.external_account_id == META_SIGNUP_MARKER


async def signup_token(db, channel):
    credential = await db.scalar(select(ChannelCredential).where(
        ChannelCredential.channel_account_id == channel.id, ChannelCredential.workspace_id == channel.workspace_id,
        ChannelCredential.credential_type == "meta_cloud",
    ))
    try:
        details = decrypt_payload(credential.encrypted_payload) if credential else {}
    except (ValueError, TypeError):
        return None
    if details.get("app_id") == os.getenv("WHATSAPP_ROUTER_META_APP_ID"):
        return details.get("access_token")
    return None


def active(channel):
    return channel.enabled and channel.status == ChannelAccountStatus.active


async def queue_message(db, channel, conversation, actor, body, key=None):
    if not active(channel) or channel.workspace_id != conversation.workspace_id or not channel.waba_id or not channel.phone_number_id:
        raise HTTPException(409, "Canal compartilhado indisponível")
    if body.type != MessageType.text or body.attachments or not isinstance(body.content, str) or not body.content.strip():
        raise HTTPException(422, "O envio pelo canal compartilhado aceita mensagens de texto")
    if len(body.content) > 4096:
        raise HTTPException(422, "A mensagem excede o limite de texto")
    contact = await db.get(Contact, conversation.contact_id)
    if not contact or contact.workspace_id != channel.workspace_id or contact.status == ContactStatus.blocked:
        raise HTTPException(409, "Contato indisponível para envio")
    if key:
        key = uuid5(IDENTITY_NAMESPACE, f"{channel.workspace_id}:{conversation.id}:{actor}:{key}")
        existing = await db.get(Message, key)
        if existing:
            if existing.content != body.content:
                raise HTTPException(409, "Identificador já usado para outra mensagem")
            return existing
    to = await db.scalar(select(ContactPhone.phone).where(
        ContactPhone.workspace_id == channel.workspace_id,
        ContactPhone.contact_id == conversation.contact_id,
    ).order_by(ContactPhone.is_primary.desc(), ContactPhone.created_at).limit(1))
    if not to:
        raise HTTPException(409, "O contato não tem um número de WhatsApp")
    now = datetime.now(timezone.utc)
    msg = Message(
        workspace_id=channel.workspace_id, conversation_id=conversation.id, sender_type=SenderType.agent,
        sender_id=actor, origin=MessageOrigin.crm_agent, type=MessageType.text, content=body.content,
        attachments=[], is_read=True, metadata_={
            "shared_whatsapp": {"state": "queued", "to": to, "next_attempt": int(now.timestamp())},
            "delivery_status": "queued",
        },
    )
    if key:
        msg.id = key
    db.add(msg)
    if not conversation.first_replied_at:
        conversation.first_replied_at = now
    await db.flush()
    return msg


async def mirror_outbound(db, channel, provider_id, graph_payload, origin, request_id=None):
    from app.services.message_service import build_idempotency_key, get_or_create_contact_by_phone, get_or_create_conversation

    if not isinstance(provider_id, str) or not provider_id or len(provider_id) > 255:
        raise HTTPException(422, "Invalid message ID")
    identity = build_idempotency_key("meta_cloud", channel.id, provider_id)
    existing = await db.scalar(select(Message).join(MessageIdentity).where(
        MessageIdentity.workspace_id == channel.workspace_id,
        MessageIdentity.channel_account_id == channel.id, MessageIdentity.idempotency_key == identity,
    ))
    if existing:
        return existing
    recipient = graph_payload.get("to")
    if not isinstance(recipient, str) or not recipient or len(recipient) > 60:
        raise HTTPException(422, "Invalid recipient")
    if origin == "crm":
        try:
            local_id = UUID(request_id)
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(422, "Invalid origin request ID") from None
        msg = await db.scalar(select(Message).join(Conversation).where(
            Message.id == local_id, Message.workspace_id == channel.workspace_id,
            Conversation.channel_account_id == channel.id, Conversation.workspace_id == channel.workspace_id,
        ).with_for_update(of=Message))
        graph_text = graph_payload.get("text")
        if (
            not msg or (msg.metadata_.get("shared_whatsapp") or {}).get("to") != recipient
            or not isinstance(graph_text, dict) or graph_text.get("body") != msg.content
        ):
            raise HTTPException(409, "Confirmation does not match the originating message")
    else:
        contact = await get_or_create_contact_by_phone(db, channel.workspace_id, recipient)
        conversation, _ = await get_or_create_conversation(db, channel.workspace_id, channel, contact)
        kind = graph_payload.get("type", "text")
        content = graph_payload.get(kind) if isinstance(kind, str) else None
        content = content if isinstance(content, dict) else {}
        description = content.get("body") or content.get("caption") or content.get("name")
        if not isinstance(description, str):
            description = {"image": "Imagem", "video": "Vídeo", "audio": "Áudio",
                           "document": "Documento", "sticker": "Figurinha", "reaction": "Reação"}.get(kind, "Mensagem")
        msg = Message(
            workspace_id=channel.workspace_id, conversation_id=conversation.id, sender_type=SenderType.agent,
            sender_id=channel.id, origin=(MessageOrigin.whatsapp_business_app if origin == "phone" else MessageOrigin.provider_api),
            type=MessageType.text, content=description, attachments=[], is_read=True,
            metadata_={"shared_whatsapp_origin": origin},
        )
        db.add(msg)
        await db.flush()
    msg.metadata_ = {**msg.metadata_, "delivery_status": "sent"}
    if origin == "crm":
        msg.metadata_ = {**msg.metadata_, "shared_whatsapp": {"state": "confirmed", "to": recipient}}
    db.add(MessageIdentity(
        workspace_id=channel.workspace_id, message_id=msg.id, channel_account_id=channel.id,
        provider=WhatsAppProvider.meta_cloud, external_message_id=provider_id, wamid=provider_id,
        idempotency_key=identity, direction="outbound",
    ))
    await db.flush()
    return msg


async def apply_status(db, channel, item):
    message_id, status = item.get("id"), item.get("status")
    if not isinstance(message_id, str) or not isinstance(status, str) or status not in DELIVERY_ORDER:
        return None
    msg = await db.scalar(select(Message).join(MessageIdentity).where(
        MessageIdentity.channel_account_id == channel.id, MessageIdentity.workspace_id == channel.workspace_id,
        MessageIdentity.wamid == message_id, MessageIdentity.direction == "outbound",
    ).with_for_update(of=Message))
    if not msg:
        # Keep broker statuses available for re-delivery until their message arrives.
        marker = item.get("biz_opaque_callback_data")
        if isinstance(marker, str) and marker.startswith("router-"):
            raise HTTPException(503, "Awaiting the corresponding outbound message")
        return None
    current = msg.metadata_.get("delivery_status", "queued")
    if DELIVERY_ORDER[status] > DELIVERY_ORDER.get(current, 0) or (current == "sent" and status == "failed"):
        msg.metadata_ = {**msg.metadata_, "delivery_status": status}
    return msg


def broker_config():
    base = os.getenv("WHATSAPP_ROUTER_URL", "").rstrip("/")
    token = os.getenv("WHATSAPP_ROUTER_TOKEN", "")
    url = urlsplit(base)
    private_http = url.scheme == "http" and url.hostname in {"whatsapp-router", "127.0.0.1", "localhost"}
    if not token or not url.hostname or url.username or url.password or url.query or url.fragment or (
        url.scheme != "https" and not private_http
    ):
        return None
    return base, token


async def send_pending_once(client, now=None):
    ids = enrolled_ids()
    config = broker_config()
    if not config:
        return
    base, token = config
    now = int(time()) if now is None else now
    async with AsyncSessionLocal() as db:
        pending = (await db.execute(select(Message, ChannelAccount, Contact.status)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(ChannelAccount, ChannelAccount.id == Conversation.channel_account_id)
            .join(Contact, Contact.id == Conversation.contact_id)
            .where(
            or_(ChannelAccount.id.in_(ids), ChannelAccount.external_account_id == META_SIGNUP_MARKER),
            ChannelAccount.enabled.is_(True),
            ChannelAccount.status == ChannelAccountStatus.active, ChannelAccount.provider == WhatsAppProvider.meta_cloud,
            ChannelAccount.workspace_id == Message.workspace_id, Conversation.workspace_id == Message.workspace_id,
            Message.metadata_["shared_whatsapp"]["state"].as_string() == "queued",
            or_(Message.metadata_["shared_whatsapp"]["next_attempt"].as_integer().is_(None),
                Message.metadata_["shared_whatsapp"]["next_attempt"].as_integer() <= now),
        ).order_by(Message.created_at).limit(10))).all()
        pending = [(msg, channel, status, await signup_token(db, channel) if managed_signup(channel) else None)
                   for msg, channel, status in pending]
    for msg, channel, contact_status, provider_token in pending:
        current = msg.metadata_["shared_whatsapp"]
        graph = {"messaging_product": "whatsapp", "type": "text", "to": current["to"], "text": {"body": msg.content}}
        expired = now - int(msg.created_at.timestamp()) >= 86400 * 7
        blocked = contact_status == ContactStatus.blocked
        missing_token = managed_signup(channel) and not provider_token
        status = 410 if expired else 409 if blocked or missing_token else 503
        result = None
        if not expired and not blocked and not missing_token:
            try:
                response = await client.post(base + "/internal/v1/send", json={
                    "workspace_id": str(channel.workspace_id), "connection_id": str(channel.id),
                    "request_id": str(msg.id), "automated": False, "payload": graph,
                    **({"access_token": provider_token} if provider_token else {}),
                }, headers={"Authorization": f"Bearer {token}"})
                status = response.status_code
                if response.is_success:
                    result = response.json()["messages"][0]["id"]
                    if not isinstance(result, str) or not result:
                        result = None
            except (httpx.HTTPError, ValueError, IndexError, KeyError, TypeError):
                status = 503
        async with AsyncSessionLocal() as db:
            locked_channel = await db.get(ChannelAccount, channel.id, with_for_update=True)
            latest = await db.get(Message, msg.id, with_for_update=True)
            if not latest or not locked_channel or not active(locked_channel) or not enrolled(locked_channel):
                continue
            marker = latest.metadata_.get("shared_whatsapp") or {}
            if marker.get("state") != "queued":
                continue
            if result:
                await mirror_outbound(db, locked_channel, result, graph, "crm", str(msg.id))
            else:
                tries = int(marker.get("attempts", 0)) + 1
                terminal = 400 <= status < 500 and status != 429
                delivery_status = ("unknown" if expired else "failed") if terminal else "queued"
                latest.metadata_ = {**latest.metadata_, "delivery_status": delivery_status, "shared_whatsapp": {
                    **marker, "state": delivery_status, "attempts": tries,
                    "next_attempt": now + min(1800, 5 * 2**min(tries, 9)),
                }}
            await db.commit()
        from app.websocket.manager import manager
        await manager.broadcast(str(msg.workspace_id), {
            "type": "message.new", "conversation_id": str(msg.conversation_id), "message_id": str(msg.id),
        })


async def run_sender():
    async with httpx.AsyncClient(timeout=16, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                await send_pending_once(client)
            except Exception as error:
                logger.error("Shared WhatsApp outbox tick failed (%s)", type(error).__name__)
            await asyncio.sleep(2)
