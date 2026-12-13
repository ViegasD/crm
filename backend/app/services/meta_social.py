"""Scoped messages for Messenger and Instagram."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import re
from uuid import UUID, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy import select, text

from app.core.encryption import decrypt_payload
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.conversation import Conversation, Message
from app.models.enums import ChannelAccountStatus, ChannelType, ContactStatus, MessageOrigin, MessageType, SenderType
from app.models.meta_social import MetaSocialBinding
from app.services.contact_identity import TERMINAL_TEXT, accept_proof, confirmation_code
from app.services.social_media import MAX_ATTACHMENTS, IncomingAttachment, meta_media_url, read_upload, register_downloads
from app.services.timeline_service import log_message_event, resolve_inbound_conversation


HOSTS = {"instagram": "graph.instagram.com", "page": "graph.facebook.com"}
CHANNEL_TYPES = {"instagram": ChannelType.instagram, "page": ChannelType.facebook}
ATTACHMENT_TYPES = {
    "image": MessageType.image, "video": MessageType.video, "audio": MessageType.audio, "file": MessageType.file,
}
OUTBOUND_FORMATS = {
    "instagram": {"image/png", "image/jpeg", "video/mp4", "audio/wav", "audio/mp4", "application/pdf"},
    "page": {"image/png", "image/jpeg", "video/mp4", "audio/mpeg", "audio/wav", "audio/ogg", "audio/mp4", "application/pdf"},
}
EXTERNAL_ID = re.compile(r"[0-9]{1,64}(?:_[0-9]{1,64})?")
MESSAGE_ID = re.compile(r"[A-Za-z0-9._=:/+-]{1,255}")
ALIAS = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
NAMESPACE = UUID("7ac5931f-81a2-4e40-9002-c4d83d53bcd0")


def configuration(alias):
    try:
        configured = json.loads(os.getenv("CRM_META_SOCIAL_APPS", "{}"))
        app = configured.get(alias, {})
        if not ALIAS.fullmatch(alias) or not isinstance(app.get("app_secret"), str) or len(app["app_secret"]) < 16:
            return None
        if not isinstance(app.get("verify_token"), str) or len(app["verify_token"]) < 16:
            return None
        return app
    except (ValueError, AttributeError, TypeError):
        return None


def external_id(value):
    return isinstance(value, str) and bool(EXTERNAL_ID.fullmatch(value))


async def graph(object_type, token, method, path, *, params=None, payload=None):
    version = os.getenv("CRM_META_SOCIAL_GRAPH_VERSION", "v26.0")
    if not re.fullmatch(r"v\d{1,3}\.\d{1,2}", version):
        raise HTTPException(503, "A versão da API social da Meta está indisponível.")
    try:
        async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
            response = await client.request(
                method, f"https://{HOSTS[object_type]}/{version}/{path}", params=params, json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
        if 400 <= response.status_code < 500:
            raise HTTPException(409, "A Meta recusou a operação neste canal.")
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("error"):
            raise ValueError
        return result
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "A Meta não confirmou a operação.") from None


def records(value):
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def value_at(item, field, key):
    nested = item.get(field)
    return nested.get(key) if isinstance(nested, dict) else None


def inbound_time(value, now):
    try:
        if type(value) is int and value > 0:
            timestamp = datetime.fromtimestamp(value / 1000, timezone.utc)
        else:
            return None
        return min(timestamp, now) if timestamp <= now + timedelta(minutes=5) else None
    except (ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class SocialEvent:
    kind: str
    event_id: str
    source_id: str
    participant: str | None
    name: str | None
    body: str | None
    at: datetime | None
    attachments: tuple[IncomingAttachment, ...] = ()


def _attachments(message):
    items = []
    for entry in records(message.get("attachments"))[:MAX_ATTACHMENTS]:
        kind = ATTACHMENT_TYPES.get(entry.get("type")) if isinstance(entry.get("type"), str) else None
        if not kind:
            continue
        url = meta_media_url(value_at(entry, "payload", "url"))
        name = value_at(entry, "payload", "filename")
        items.append(IncomingAttachment(kind, url, name, None if url else "Anexo indisponível na Meta."))
    return tuple(items)


def parse_events(object_type, account_id, entry):
    now = datetime.now(timezone.utc)
    for item in records(entry.get("messaging")):
        sender = value_at(item, "sender", "id")
        message = item.get("message")
        if (not external_id(sender) or sender == account_id or value_at(item, "recipient", "id") != account_id
                or not isinstance(message, dict) or message.get("is_echo")):
            continue
        body, mid = message.get("text"), message.get("mid")
        attachments = _attachments(message)
        body = body if isinstance(body, str) and body.strip() and len(body) <= 8000 else None
        if (body or attachments) and isinstance(mid, str) and MESSAGE_ID.fullmatch(mid):
            yield SocialEvent("direct", mid, sender, sender, None, body, inbound_time(item.get("timestamp"), now), attachments)
    for change in records(entry.get("changes")):
        value = change.get("value")
        if not isinstance(value, dict):
            continue
        if object_type == "instagram" and change.get("field") == "comments":
            event_id, body = value.get("id"), value.get("text")
        elif (object_type == "page" and change.get("field") == "feed" and value.get("item") == "comment"
                and value.get("verb") == "add"):
            event_id, body = value.get("comment_id"), value.get("message")
        else:
            continue
        participant = value_at(value, "from", "id")
        if participant == account_id or not external_id(event_id) or not isinstance(body, str) or not body.strip() or len(body) > 8000:
            continue
        name = value_at(value, "from", "username") or value_at(value, "from", "name")
        yield SocialEvent("public", event_id, event_id, participant if external_id(participant) else None,
                          name[:255] if isinstance(name, str) else None, body, None)


async def get_channel(db, workspace_id, channel_id):
    binding = await db.get(MetaSocialBinding, channel_id)
    channel = await db.get(ChannelAccount, channel_id)
    if (not binding or not channel or binding.workspace_id != workspace_id or channel.workspace_id != workspace_id
            or channel.channel_type != CHANNEL_TYPES.get(binding.object_type)
            or channel.status != ChannelAccountStatus.active or not channel.enabled):
        raise HTTPException(409, "O canal social precisa ser conectado.")
    return binding, channel


async def ingest(db, binding, channel, event):
    message_id = uuid5(NAMESPACE, f"{channel.id}:{event.kind}:{event.event_id}")
    contact_key = f"meta-social:{channel.id}:{event.kind}:{event.source_id}"
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:contact_key, 0))"), {"contact_key": contact_key})
    if await db.get(Message, message_id):
        return None
    contact = await db.scalar(select(Contact).where(Contact.workspace_id == channel.workspace_id,
                                                     Contact.integration_id == contact_key))
    if contact is None:
        title = "Comentário público" if event.kind == "public" else (
            "Contato do Instagram" if binding.object_type == "instagram" else "Contato do Messenger"
        )
        contact = Contact(workspace_id=channel.workspace_id, name=event.name or title, integration_id=contact_key)
        db.add(contact)
        await db.flush()
    if contact.status == ContactStatus.blocked:
        return None
    result = await resolve_inbound_conversation(
        db, workspace_id=channel.workspace_id, contact_id=contact.id,
        channel_account_id=channel.id, sector_id_hint=channel.sector_id,
    )
    conversation = result.conversation
    metadata = {**(conversation.channel_meta or {}), "meta_social_mode": event.kind,
                "meta_social_source_id": event.source_id}
    if event.at:
        metadata["meta_last_inbound"] = max(event.at.isoformat(), metadata.get("meta_last_inbound") or "")
    conversation.channel_meta = metadata
    code = confirmation_code(event.body) if event.kind == "direct" and not event.attachments else None
    row = Message(
        id=message_id, workspace_id=channel.workspace_id, conversation_id=conversation.id,
        sender_type=SenderType.contact, sender_id=contact.id, origin=MessageOrigin.customer,
        type=event.attachments[0].kind if len(event.attachments) == 1 else MessageType.text,
        content=TERMINAL_TEXT if code else event.body,
        metadata_={"meta_message_id": event.event_id, "sender_name": event.name},
    )
    db.add(row)
    conversation.unread_agent_count += 1
    await db.flush()
    if event.attachments:
        register_downloads(db, channel, row, event.attachments)
    if code:
        await accept_proof(db, conversation, event.source_id, row, code)
    await log_message_event(db, workspace_id=channel.workspace_id, conversation_id=conversation.id,
                            direction="inbound", message_id=row.id, actor_type="contact")
    return conversation, row


async def conversation_target(db, conversation, kind):
    binding, _ = await get_channel(db, conversation.workspace_id, conversation.channel_account_id)
    metadata = conversation.channel_meta or {}
    source = metadata.get("meta_social_source_id")
    contact = await db.get(Contact, conversation.contact_id)
    if (not contact or contact.workspace_id != conversation.workspace_id or contact.status == ContactStatus.blocked
            or metadata.get("meta_social_mode") != kind or not external_id(source)
            or contact.integration_id != f"meta-social:{conversation.channel_account_id}:{kind}:{source}"):
        raise HTTPException(409, "O destinatário deste canal não está disponível.")
    return binding, source


async def send_direct(db, conversation, message):
    if (conversation.channel_meta or {}).get("meta_social_mode") == "public":
        raise HTTPException(409, "Revise a resposta pública antes de publicar.")
    if message.attachments:
        if message.content and message.content.strip():
            raise HTTPException(422, "Envie o texto e o anexo em mensagens separadas neste canal.")
    elif message.type != MessageType.text or not message.content or not message.content.strip() or len(message.content) > 1000:
        raise HTTPException(422, "Escreva uma mensagem de texto de até 1.000 caracteres.")
    binding, destination = await conversation_target(db, conversation, "direct")
    at = (conversation.channel_meta or {}).get("meta_last_inbound")
    try:
        elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(at)
        if not timedelta(0) <= elapsed < timedelta(days=1):
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(409, "A janela de 24 horas terminou. Aguarde uma nova mensagem do contato.") from None
    token = decrypt_payload(binding.encrypted_token)["access_token"]
    if message.attachments:
        upload = await read_upload(conversation.workspace_id, message, OUTBOUND_FORMATS[binding.object_type])
        content = {"attachment": {"type": message.type.value, "payload": {"url": upload.provider_url()}}}
        message.attachments = [upload.attachment()]
    else:
        content = {"text": message.content}
    payload = {"recipient": {"id": destination}, "message": content}
    if binding.object_type == "page":
        payload["messaging_type"] = "RESPONSE"
    try:
        result = await graph(binding.object_type, token, "POST", f"{binding.provider_id}/messages", payload=payload)
        if not result.get("message_id"):
            raise HTTPException(502)
        message.metadata_ = {**message.metadata_, "delivery_status": "sent", "meta_message_id": result["message_id"]}
    except HTTPException as error:
        if error.status_code != 502:
            raise
        message.metadata_ = {**message.metadata_, "delivery_status": "unknown"}
