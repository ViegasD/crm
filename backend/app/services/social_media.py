"""Download signed-inbound social attachments and verify CRM uploads."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import and_, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.minio import generate_presigned_url, get_minio_client, upload_file
from app.models.channel import ChannelAccount
from app.models.conversation import Conversation, Message
from app.models.enums import ChannelAccountStatus, ChannelType, MessageType, SenderType
from app.models.social_media import SocialMediaDownload
from app.websocket.manager import manager


logger = logging.getLogger(__name__)
LIMIT = 8 * 1024 * 1024
MAX_ATTACHMENTS = 10
FORMATS = {
    "image/jpeg": (MessageType.image, ".jpg"),
    "image/png": (MessageType.image, ".png"),
    "audio/mpeg": (MessageType.audio, ".mp3"),
    "audio/ogg": (MessageType.audio, ".ogg"),
    "audio/wav": (MessageType.audio, ".wav"),
    "audio/mp4": (MessageType.audio, ".m4a"),
    "video/mp4": (MessageType.video, ".mp4"),
    "application/pdf": (MessageType.file, ".pdf"),
}
LABELS = {MessageType.image: "Imagem", MessageType.audio: "Áudio", MessageType.video: "Vídeo", MessageType.file: "Documento"}
TELEGRAM_FILE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", re.ASCII)
META_HOSTS = ("fbcdn.net", "cdninstagram.com", "fbsbx.com")


@dataclass(frozen=True)
class IncomingAttachment:
    kind: MessageType
    locator: str | None
    name: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Upload:
    key: str
    name: str
    mime: str
    content: bytes

    def attachment(self):
        return stored_attachment(self.key, self.name, self.mime, len(self.content))

    def provider_url(self):
        url = generate_presigned_url(settings.minio_bucket, self.key, expires=900)
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
            raise HTTPException(503, "O armazenamento precisa disponibilizar o anexo por HTTPS.")
        return url


def inbound_media_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"OggS") and (b"OpusHead" in data[:4096] or b"\x01vorbis" in data[:4096]):
        return "audio/ogg"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"ID3") or (len(data) >= 4 and data[0] == 255 and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4" if data[8:12] in (b"M4A ", b"M4B ") else "video/mp4"
    return None


def safe_name(name: str | None, kind: MessageType, extension: str = "") -> str:
    if isinstance(name, str):
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        name = "".join(char for char in name if char.isprintable()).strip(" .")[:100]
        if name:
            if extension:
                stem, _, suffix = name.rpartition(".")
                name = (stem if suffix and stem else name).rstrip(" .") + extension
            return name
    return LABELS[kind] + extension


def meta_media_url(value):
    if not isinstance(value, str) or not value.isascii() or not 1 <= len(value) <= 4096:
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    try:
        uri = urlsplit(value)
        host = (uri.hostname or "").lower()
        if (uri.scheme == "https" and uri.port in (None, 443) and not uri.username and not uri.password
                and not uri.fragment and any(host == root or host.endswith("." + root) for root in META_HOSTS)):
            return value
    except ValueError:
        pass
    return None


def stored_attachment(key: str, name: str, mime: str, size: int) -> dict:
    return {
        "key": key, "bucket": settings.minio_bucket, "name": name, "mimeType": mime,
        "sizeBytes": size, "ready": True, "type": FORMATS[mime][0].value,
    }


def register_downloads(db, channel, message, attachments):
    available_at = datetime.now(timezone.utc)
    items = []
    for index, attachment in enumerate(attachments[:MAX_ATTACHMENTS]):
        name = safe_name(attachment.name, attachment.kind)
        error = attachment.error or ("Anexo indisponível neste canal." if not attachment.locator or not channel.external_account_id else None)
        item = {"type": attachment.kind.value, "name": name, "ready": False}
        if error:
            item.update(downloadStatus="failed", downloadError=error)
        else:
            item["downloadStatus"] = "pending"
            db.add(SocialMediaDownload(
                message_id=message.id, attachment_index=index, workspace_id=message.workspace_id,
                channel_account_id=channel.id, channel_identity=channel.external_account_id,
                kind=attachment.kind.value, locator=attachment.locator, available_at=available_at,
            ))
        items.append(item)
    message.attachments = items


async def _download(url):
    try:
        async with asyncio.timeout(12), httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                if response.status_code in (404, 410):
                    raise HTTPException(404, "O arquivo não está mais disponível no provedor.")
                response.raise_for_status()
                size = response.headers.get("Content-Length")
                if size and size.isdecimal() and int(size) > LIMIT:
                    raise HTTPException(413, "O arquivo excede 8 MB.")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise HTTPException(415, "O provedor retornou um formato de transferência incompatível.")
                body = bytearray()
                async for chunk in response.aiter_raw(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > LIMIT:
                        raise HTTPException(413, "O arquivo excede 8 MB.")
                    body.extend(chunk)
                if not body:
                    raise HTTPException(415, "O arquivo está vazio.")
                return bytes(body)
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise HTTPException(502, "O provedor não disponibilizou o arquivo.") from None


async def _provider_download(db, job, channel):
    if channel.channel_type == ChannelType.telegram:
        from app.services.telegram import bot_request, channel_credentials

        credentials = await channel_credentials(db, channel)
        token = credentials.get("token")
        if not isinstance(token, str) or token.partition(":")[0] != job.channel_identity:
            raise HTTPException(409, "A conexão do Telegram mudou.")
        try:
            result = await bot_request(token, "getFile", {"file_id": job.locator})
        except HTTPException as error:
            if error.status_code == 409:
                raise HTTPException(404, "O Telegram não disponibiliza este arquivo.") from None
            raise
        size = result.get("file_size") if isinstance(result, dict) else None
        if type(size) is int and size > LIMIT:
            raise HTTPException(413, "O arquivo excede 8 MB.")
        path = result.get("file_path") if isinstance(result, dict) else None
        if (not isinstance(path, str) or len(path) > 512 or not TELEGRAM_FILE.fullmatch(path)
                or any(part in (".", "..") for part in path.split("/"))):
            raise HTTPException(502, "O Telegram não forneceu o arquivo.")
        return await _download(f"https://api.telegram.org/file/bot{token}/{path}")
    if channel.channel_type in (ChannelType.facebook, ChannelType.instagram):
        from app.services.meta_social import get_channel

        binding, _ = await get_channel(db, job.workspace_id, channel.id)
        url = meta_media_url(job.locator)
        if binding.provider_id != job.channel_identity or not url:
            raise HTTPException(409, "O anexo não corresponde à conexão social.")
        return await _download(url)
    raise HTTPException(409, "O canal do anexo está indisponível.")


async def process_next_download(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    async with AsyncSessionLocal.begin() as db:
        row = (await db.execute(select(SocialMediaDownload, Message, Conversation).join(
            Message, and_(Message.id == SocialMediaDownload.message_id, Message.workspace_id == SocialMediaDownload.workspace_id),
        ).join(Conversation, and_(
            Conversation.id == Message.conversation_id, Conversation.workspace_id == Message.workspace_id,
            Conversation.channel_account_id == SocialMediaDownload.channel_account_id,
        )).where(
            SocialMediaDownload.available_at <= now,
            Message.sender_type == SenderType.contact,
        ).order_by(SocialMediaDownload.available_at, SocialMediaDownload.message_id, SocialMediaDownload.attachment_index)
          .limit(1).with_for_update(of=SocialMediaDownload, skip_locked=True))).one_or_none()
        if row is None:
            return False
        job, message, conversation = row
        channel = await db.get(ChannelAccount, job.channel_account_id)
        items = list(message.attachments)
        if job.attachment_index >= len(items) or items[job.attachment_index].get("downloadStatus") != "pending":
            await db.delete(job)
            return True

        item = items[job.attachment_index]
        try:
            if (not channel or channel.workspace_id != job.workspace_id or not channel.enabled
                    or channel.status != ChannelAccountStatus.active or channel.external_account_id != job.channel_identity):
                raise HTTPException(409, "O canal do anexo está indisponível.")
            kind = MessageType(job.kind)
            content = await _provider_download(db, job, channel)
            mime = inbound_media_type(content)
            if mime not in FORMATS or FORMATS[mime][0] != kind:
                raise HTTPException(415, "O conteúdo do arquivo não corresponde a um formato aceito.")
            name = safe_name(item["name"], kind, FORMATS[mime][1])
            key = f"{message.workspace_id}/{message.id}/{job.attachment_index}-{name}"
            await asyncio.wait_for(asyncio.to_thread(
                upload_file, settings.minio_bucket, key, content, mime, download=kind == MessageType.file,
            ), timeout=12)
            items[job.attachment_index] = stored_attachment(key, name, mime, len(content))
        except (HTTPException, BotoCoreError, ClientError, TimeoutError, OSError, ValueError, KeyError) as error:
            job.attempts += 1
            code = error.status_code if isinstance(error, HTTPException) else 503
            if code >= 500 and job.attempts < 4:
                job.available_at = now + timedelta(seconds=10 * 2 ** (job.attempts - 1))
                return True
            text = error.detail if isinstance(error, HTTPException) else "Não foi possível guardar o arquivo."
            items[job.attachment_index] = {**item, "downloadStatus": "failed", "downloadError": text}
        refreshed = await db.scalar(select(Message).where(
            Message.id == job.message_id, Message.workspace_id == job.workspace_id,
            Message.conversation_id == conversation.id,
        ).execution_options(populate_existing=True).with_for_update(skip_locked=True))
        if refreshed is None:
            # A simultaneous message write may own the row. Leave the job for the next tick.
            job.available_at = now + timedelta(seconds=5)
            return True
        latest = list(refreshed.attachments)
        if job.attachment_index < len(latest) and latest[job.attachment_index].get("downloadStatus") == "pending":
            latest[job.attachment_index] = items[job.attachment_index]
            refreshed.attachments = latest
        await db.delete(job)
        await db.refresh(conversation, attribute_names=["is_private"])
        update = None if conversation.is_private else (str(message.workspace_id), str(conversation.id), str(message.id))
    if update:
        workspace_id, conversation_id, message_id = update
        await manager.broadcast(workspace_id, {
            "type": "message.updated", "conversation_id": conversation_id, "message_id": message_id,
        })
    return True


async def run_downloads():
    while True:
        try:
            for _ in range(4):
                if not await process_next_download():
                    break
        except Exception as error:
            logger.warning("Social attachment worker failed: %s", type(error).__name__)
        await asyncio.sleep(5)


def _load_upload(key: str, name: str, kind: MessageType, allowed: set[str]) -> Upload:
    try:
        record = get_minio_client().get_object(Bucket=settings.minio_bucket, Key=key)
        stream = record["Body"]
        try:
            mime = record.get("ContentType", "").split(";", 1)[0].lower()
            if mime not in allowed or FORMATS[mime][0] != kind:
                raise HTTPException(415, "O tipo deste arquivo não é aceito por este canal.")
            length = record.get("ContentLength")
            if type(length) is not int or not 0 < length <= LIMIT:
                raise HTTPException(413, "Envie um arquivo de até 8 MB.")
            data = stream.read(LIMIT + 1)
        finally:
            stream.close()
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            raise HTTPException(404, "Arquivo indisponível.") from None
        raise HTTPException(503, "Não foi possível consultar o arquivo.") from None
    except (BotoCoreError, OSError, KeyError):
        raise HTTPException(503, "Não foi possível consultar o arquivo.") from None
    if len(data) != length or inbound_media_type(data) != mime:
        raise HTTPException(415, "O conteúdo armazenado não corresponde ao formato do anexo.")
    return Upload(key, safe_name(name, kind, FORMATS[mime][1]), mime, data)


async def read_upload(workspace_id: UUID, message: Message, allowed: set[str]) -> Upload:
    if len(message.attachments) != 1:
        raise HTTPException(422, "Anexe um arquivo por mensagem.")
    key = message.attachments[0].get("key")
    try:
        owner, prefix, upload_id, name = key.split("/")
        if (owner != str(workspace_id) or prefix != "uploads" or str(UUID(upload_id)) != upload_id
                or not name.isprintable() or "\\" in name or name in (".", "..")
                or len(name.encode("utf-8")) > 255):
            raise ValueError
    except (AttributeError, ValueError):
        raise HTTPException(422, "Use um arquivo enviado por esta empresa.") from None
    try:
        return await asyncio.wait_for(asyncio.to_thread(_load_upload, key, name, message.type, allowed), timeout=12)
    except TimeoutError:
        raise HTTPException(503, "O armazenamento demorou para verificar o arquivo.") from None
