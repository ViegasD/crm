"""Channel-scoped Telegram messages and Bot API transport."""

from datetime import datetime, timezone
import re
from uuid import UUID, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy import select, text

from app.core.encryption import decrypt_payload
from app.models.channel import ChannelCredential
from app.models.contact import Contact
from app.models.conversation import Message
from app.models.enums import ChannelAccountStatus, ContactStatus, MessageOrigin, MessageType, SenderType
from app.services.contact_identity import TERMINAL_TEXT, accept_proof, confirmation_code
from app.services.social_media import FORMATS, LIMIT, IncomingAttachment, read_upload, register_downloads
from app.services.timeline_service import log_message_event, resolve_inbound_conversation


TELEGRAM_NAMESPACE = UUID("143144fd-5d03-4d03-9ec3-82516063e313")
FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,512}", re.ASCII)
INBOUND_MEDIA = {
    "document": MessageType.file, "audio": MessageType.audio, "voice": MessageType.audio, "video": MessageType.video,
}
OUTBOUND_MEDIA = {
    "image/jpeg": ("sendPhoto", "photo"), "image/png": ("sendPhoto", "photo"),
    "audio/mpeg": ("sendAudio", "audio"), "audio/ogg": ("sendVoice", "voice"),
    "audio/wav": ("sendDocument", "document"), "audio/mp4": ("sendAudio", "audio"),
    "video/mp4": ("sendVideo", "video"),
    "application/pdf": ("sendDocument", "document"),
}


async def channel_credentials(db, channel):
    row = await db.scalar(select(ChannelCredential).where(
        ChannelCredential.workspace_id == channel.workspace_id,
        ChannelCredential.channel_account_id == channel.id,
        ChannelCredential.credential_type == "telegram_bot",
    ))
    return decrypt_payload(row.encrypted_payload) if row else {}


async def bot_request(token, method, parameters=None, *, files=None):
    try:
        async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
            body = {"data": parameters or {}, "files": files} if files else {"json": parameters or {}}
            response = await client.post(f"https://api.telegram.org/bot{token}/{method}", **body)
        payload = response.json()
        if not response.is_success or not isinstance(payload, dict) or payload.get("ok") is not True:
            if 400 <= response.status_code < 500:
                raise HTTPException(409, "O Telegram recusou a operação.")
            raise ValueError
        return payload["result"]
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise HTTPException(502, "O Telegram não confirmou a operação.") from None


def _telegram_file(value, kind):
    if not isinstance(value, dict):
        return None
    name, file_id, size = value.get("file_name"), value.get("file_id"), value.get("file_size")
    if type(size) is int and size > LIMIT:
        return IncomingAttachment(kind, None, name, "O arquivo excede 8 MB.")
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id):
        return IncomingAttachment(kind, None, name, "O Telegram não identificou este arquivo.")
    return IncomingAttachment(kind, file_id, name)


def _attachment(item):
    photos = item.get("photo")
    if isinstance(photos, list):
        choices = [_telegram_file(photo, MessageType.image) for photo in photos[-10:]]
        return next((choice for choice in reversed(choices) if choice and choice.locator),
                    next((choice for choice in reversed(choices) if choice), None))
    for field, kind in INBOUND_MEDIA.items():
        if field in item:
            return _telegram_file(item[field], kind)
    return None


async def ingest_message(db, channel, item):
    if not isinstance(item, dict) or not isinstance(item.get("chat"), dict) or not isinstance(item.get("from"), dict):
        return None
    chat, sender = item["chat"], item["from"]
    chat_id, message_id = chat.get("id"), item.get("message_id")
    attachment = _attachment(item)
    content = item.get("caption") if attachment else item.get("text")
    if not isinstance(content, str) or not content.strip() or len(content) > 4096:
        content = None
    if (chat.get("type") != "private" or type(chat_id) is not int or not 0 < chat_id < 2**52
            or sender.get("id") != chat_id or sender.get("is_bot") is True
            or type(message_id) is not int or message_id <= 0 or not (content or attachment)):
        return None
    message_uuid = uuid5(TELEGRAM_NAMESPACE, f"{channel.id}:{chat_id}:{message_id}")
    identity = f"telegram:{channel.id}:{chat_id}"
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"), {"scope": identity})
    if await db.get(Message, message_uuid):
        return None
    contact = await db.scalar(select(Contact).where(
        Contact.workspace_id == channel.workspace_id, Contact.integration_id == identity,
    ))
    if contact is None:
        parts = [sender.get("first_name"), sender.get("last_name")]
        name = " ".join(value.strip() for value in parts if isinstance(value, str) and value.strip())[:255]
        contact = Contact(workspace_id=channel.workspace_id, name=name or "Contato do Telegram", integration_id=identity)
        db.add(contact)
        await db.flush()
    if contact.status == ContactStatus.blocked:
        return None
    resolution = await resolve_inbound_conversation(
        db, workspace_id=channel.workspace_id, contact_id=contact.id,
        channel_account_id=channel.id, sector_id_hint=channel.sector_id,
    )
    conversation = resolution.conversation
    code = confirmation_code(content) if attachment is None else None
    msg = Message(
        id=message_uuid, workspace_id=channel.workspace_id, conversation_id=conversation.id,
        sender_type=SenderType.contact, sender_id=contact.id, type=attachment.kind if attachment else MessageType.text,
        origin=MessageOrigin.customer,
        content=TERMINAL_TEXT if code else content,
        metadata_={"telegram_message_id": message_id, "sender_name": contact.name},
    )
    db.add(msg)
    await db.flush()
    if attachment:
        register_downloads(db, channel, msg, [attachment])
    if code:
        await accept_proof(db, conversation, str(chat_id), msg, code)
    conversation.unread_agent_count += 1
    await db.flush()
    await log_message_event(db, workspace_id=channel.workspace_id, conversation_id=conversation.id,
                            direction="inbound", message_id=msg.id, actor_type="contact")
    if channel.auto_assignment:
        from app.services.sla_service import assign_conversation_if_needed

        await assign_conversation_if_needed(db, conversation, method="inbound_auto")
    return conversation, msg


async def send_message(db, channel, conversation, message):
    if message.attachments:
        if len(message.content or "") > 1024:
            raise HTTPException(422, "Use até 1.024 caracteres na legenda do Telegram.")
    elif (message.type != MessageType.text or not message.content or not message.content.strip()
          or len(message.content) > 4096):
        raise HTTPException(422, "O Telegram aceita até 4.096 caracteres nesta conversa.")
    contact = await db.get(Contact, conversation.contact_id)
    prefix = f"telegram:{channel.id}:"
    if (not contact or contact.workspace_id != channel.workspace_id or contact.status == ContactStatus.blocked
            or not (contact.integration_id or "").startswith(prefix) or not channel.enabled
            or channel.status != ChannelAccountStatus.active):
        raise HTTPException(409, "A identidade do Telegram desta conversa não está disponível.")
    target = contact.integration_id.removeprefix(prefix)
    credentials = await channel_credentials(db, channel)
    if not target.isascii() or not target.isdecimal() or not credentials.get("token"):
        raise HTTPException(409, "O canal Telegram precisa ser configurado.")
    upload = await read_upload(channel.workspace_id, message, set(FORMATS)) if message.attachments else None
    if upload:
        method, field = OUTBOUND_MEDIA[upload.mime]
        body = {"chat_id": target}
        if message.content:
            body["caption"] = message.content
        message.attachments = [upload.attachment()]
    try:
        if upload:
            result = await bot_request(credentials["token"], method, body, files={field: (upload.name, upload.content, upload.mime)})
        else:
            result = await bot_request(credentials["token"], "sendMessage", {"chat_id": int(target), "text": message.content})
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise HTTPException(502)
    except HTTPException as error:
        if error.status_code != 502:
            raise
        # A provider timeout can occur after delivery; automatic repeats would duplicate the message.
        message.metadata_ = {**message.metadata_, "delivery_status": "unknown"}
        return
    message.metadata_ = {
        **message.metadata_, "delivery_status": "sent", "telegram_message_id": result["message_id"],
        "delivery_status_updated_at": datetime.now(timezone.utc).isoformat(),
    }
