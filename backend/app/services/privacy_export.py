"""Assemble a bounded, workspace-scoped data subject export."""

import asyncio
from collections import defaultdict
from io import BytesIO
import json
import re
from uuid import UUID
from zipfile import ZIP_STORED, ZipFile

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select

from app.core.config import settings
from app.core.minio import get_minio_client
from app.models.channel import ChannelAccount
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation, Message
from app.models.enums import ChannelType, MessageOrigin, MessageType, SenderType, WhatsAppProvider
from app.services.conversation_service import conversation_visible_to


MAX_EXPORT_FILES = 100
MAX_EXPORT_FILE_BYTES = 25 * 1024 * 1024
MAX_EXPORT_BYTES = 50 * 1024 * 1024
EXPORT_STORAGE_SECONDS = 45
MISSING_OBJECT_CODES = {"404", "NoSuchKey", "NotFound"}


async def group_messages(db, workspace_id, actor_id, contact_id, phone, *, message_limit, group_limit, lock=False):
    """Return only incoming messages whose exact phone and group bindings were confirmed."""
    matches = await db.scalars(
        select(ContactPhone.contact_id)
        .join(Contact, (Contact.id == ContactPhone.contact_id) & (Contact.workspace_id == workspace_id))
        .where(ContactPhone.workspace_id == workspace_id, ContactPhone.phone.op("~")(r"^[+0-9 ()-]{8,30}$"),
               func.regexp_replace(ContactPhone.phone, "[^0-9]", "", "g") == phone)
        .distinct().limit(2),
    )
    if set(matches) != {contact_id}:
        raise HTTPException(409, "Confirme um número completo vinculado somente a este titular no workspace.")

    metadata = Message.metadata_
    participant = metadata["group_participant_id"].as_string()
    group = Conversation.channel_meta["group_jid"].as_string()
    group_phone = select(ContactPhone.id).where(
        ContactPhone.workspace_id == workspace_id, ContactPhone.contact_id == Conversation.contact_id,
        ContactPhone.phone == group,
    ).exists()
    statement = (
        select(Message, Conversation).select_from(Message)
        .join(Conversation, (Conversation.id == Message.conversation_id) & (Conversation.workspace_id == workspace_id))
        .join(Contact, (Contact.id == Conversation.contact_id) & (Contact.workspace_id == workspace_id))
        .join(ChannelAccount, (ChannelAccount.id == Conversation.channel_account_id)
              & (ChannelAccount.workspace_id == workspace_id))
        .where(Message.workspace_id == workspace_id, Message.sender_type == SenderType.contact,
               Message.sender_id == Conversation.contact_id, Message.origin == MessageOrigin.customer,
               Message.type.not_in((MessageType.internal_note, MessageType.activity)),
               Conversation.contact_id != contact_id, conversation_visible_to(actor_id),
               ChannelAccount.channel_type == ChannelType.whatsapp,
               ChannelAccount.provider.in_((WhatsAppProvider.evolution_baileys, WhatsAppProvider.evolution_cloud)),
               func.jsonb_typeof(metadata["is_group"]) == "boolean",
               metadata["is_group"].as_string() == "true", group.op("~")(r"^[0-9-]+@g\.us$"),
               metadata["group_jid"].as_string() == group, group_phone,
               func.split_part(func.split_part(participant, "@", 1), ":", 1) == phone,
               participant.op("~")(rf"^{phone}(:[0-9]+)?@s\.whatsapp\.net$"))
    )
    if lock:
        # Group-task writers also lock the protocol before selecting the source message.
        candidates = await db.scalars(statement.with_only_columns(Conversation.id).distinct().limit(group_limit + 1))
        group_ids = candidates.all()
        if len(group_ids) > group_limit:
            raise HTTPException(413, "O histórico coletivo excede o limite desta solicitação.")
        if group_ids:
            await db.execute(select(Conversation.id).where(
                Conversation.workspace_id == workspace_id, Conversation.id.in_(group_ids),
            ).order_by(Conversation.id).with_for_update())
        statement = (statement.where(Conversation.id.in_(group_ids))
                     .execution_options(populate_existing=True).with_for_update(of=Message))
    rows = (await db.execute(statement.order_by(Message.created_at, Message.id).limit(message_limit + 1))).all()
    groups = defaultdict(list)
    for message, conversation in rows:
        groups[conversation.id].append(message)
    if len(rows) > message_limit or len(groups) > group_limit:
        raise HTTPException(413, "O histórico coletivo excede o limite de uma exportação. Revise o escopo do pedido.")
    return groups


def storage_key(message, attachment):
    """Accept known CRM media keys, never provider URLs or a supplied bucket."""
    if not isinstance(attachment, dict) or attachment.get("bucket") not in (None, settings.minio_bucket):
        return None
    key = attachment.get("key")
    if not isinstance(key, str) or len(key.encode("utf-8")) > 1024:
        return None
    segments = key.split("/")
    if (segments[0] != str(message.workspace_id)
            or any(part in ("", ".", "..") or "\\" in part or not part.isprintable() for part in segments)):
        return None
    if len(segments) == 3 and segments[1] == str(message.id) and attachment.get("ready") is not False:
        return key
    if len(segments) == 4 and segments[1] == "uploads" and message.sender_type == SenderType.agent:
        try:
            if str(UUID(segments[2])) == segments[2]:
                return key
        except ValueError:
            return None
    return None


def _export_name(attachment, key):
    name = attachment.get("name") or key.rsplit("/", 1)[-1]
    if not isinstance(name, str):
        name = "arquivo"
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    safe = re.sub(r"[^\w.() \-]", "_", name).strip(". ")[:150]
    return safe or "arquivo"


def describe_attachments(message, row, files):
    if not message.attachments:
        return
    row["attachments"] = []
    for index, item in enumerate(message.attachments, start=1):
        key = storage_key(message, item)
        descriptor = {"status": "available_in_zip" if key else "manual_review"}
        if key is not None:
            descriptor["name"] = _export_name(item, key)
            files.append((key, f"arquivos/{message.id}/{index}-{descriptor['name']}", descriptor))
        row["attachments"].append(descriptor)


def _size_error():
    return HTTPException(413, "Os anexos excedem o limite do ZIP. Use a exportação JSON para revisar o inventário.")


def _storage_error():
    return HTTPException(503, "O armazenamento de anexos está indisponível. Tente gerar o ZIP novamente.")


def _read_object(key, remaining):
    try:
        record = get_minio_client().get_object(Bucket=settings.minio_bucket, Key=key)
        body = record["Body"]
        try:
            size = record.get("ContentLength")
            if type(size) is not int or size < 0:
                raise _storage_error()
            if size > min(remaining, MAX_EXPORT_FILE_BYTES):
                raise _size_error()
            data = body.read(size + 1)
        finally:
            body.close()
        if len(data) != size:
            raise _storage_error()
        return data
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in MISSING_OBJECT_CODES:
            return None
        raise _storage_error() from None
    except (BotoCoreError, OSError, KeyError):
        raise _storage_error() from None


async def build_zip(payload, files):
    if len(files) > MAX_EXPORT_FILES:
        raise _size_error()
    remaining = MAX_EXPORT_BYTES
    buffer = BytesIO()
    try:
        async with asyncio.timeout(EXPORT_STORAGE_SECONDS):
            with ZipFile(buffer, "w", compression=ZIP_STORED) as archive:
                for key, path, descriptor in files:
                    data = await asyncio.to_thread(_read_object, key, remaining)
                    if data is None:
                        descriptor["status"] = "missing_in_storage"
                        continue
                    archive.writestr(path, data)
                    remaining -= len(data)
                    descriptor.update(status="included", path=path, bytes=len(data))
                archive.writestr("dados.json", json.dumps(jsonable_encoder(payload), ensure_ascii=False, indent=2))
    except TimeoutError:
        raise _storage_error() from None
    return buffer.getvalue()
