"""
Media worker tasks.

download_provider_media: Downloads a media file from a provider's temporary URL
(e.g. Meta Graph API media URL) and re-uploads to MinIO. Updates the message
attachments field when done.
"""
import base64
import logging
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx

from app.core.minio import generate_presigned_url, upload_file
from app.websocket.events import MessageChange, notify
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def _normalize_provider_url(provider_url: str) -> str:
    parts = urlsplit(provider_url)
    if parts.hostname not in {"localhost", "127.0.0.1"}:
        return provider_url

    port = f":{parts.port}" if parts.port else ""
    netloc = f"host.docker.internal{port}"
    if parts.username:
        auth = parts.username
        if parts.password:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"

    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@celery_app.task(bind=True, max_retries=3, default_retry_delay=10)
def download_and_store_media(
    self,
    workspace_id: str,
    message_id: str,
    attachment_index: int,
    provider_url: str,
    mime_type: str,
    original_filename: str | None,
    minio_key: str,
    minio_bucket: str,
    provider_method: str = "GET",
    provider_headers: dict | None = None,
    provider_payload: dict | None = None,
    response_kind: str = "binary",
    inline_base64: str | None = None,
):
    """Download media from provider URL and store in MinIO."""
    try:
        if response_kind == "inline_base64":
            if not inline_base64:
                raise ValueError("Inline base64 media content was missing")
            data = _decode_base64_value(inline_base64)
        else:
            headers = dict(provider_headers or {})
            request_url = _normalize_provider_url(provider_url)

            with httpx.Client(timeout=30) as client:
                r = client.request(
                    provider_method.upper(),
                    request_url,
                    headers=headers,
                    json=provider_payload,
                    follow_redirects=True,
                )
                r.raise_for_status()
                data = _read_response_bytes(r, response_kind)

        _store_message_attachment(workspace_id, message_id, attachment_index, minio_key, minio_bucket, data, mime_type)

    except Exception as exc:
        logger.error("Failed to download media for message %s: %s", message_id, exc)
        raise self.retry(exc=exc)


def _read_response_bytes(response: httpx.Response, response_kind: str) -> bytes:
    if response_kind == "json_base64":
        payload = response.json()
        encoded = _find_base64_value(payload)
        if not encoded:
            raise ValueError("Provider response did not include base64 media content")
        return _decode_base64_value(encoded)
    return response.content


def _find_base64_value(payload) -> str | None:
    if isinstance(payload, str):
        return payload if payload.strip() else None
    if isinstance(payload, list):
        for item in payload:
            value = _find_base64_value(item)
            if value:
                return value
        return None
    if isinstance(payload, dict):
        for key in ("base64", "data", "message", "media", "file", "buffer"):
            if key in payload:
                value = _find_base64_value(payload[key])
                if value:
                    return value
        for value in payload.values():
            nested = _find_base64_value(value)
            if nested:
                return nested
    return None


def _decode_base64_value(value: str) -> bytes:
    raw = value.strip()
    if raw.startswith("data:"):
        _, _, raw = raw.partition(",")
    return base64.b64decode(raw)


def _store_message_attachment(
    workspace_id: str, message_id: str, attachment_index: int, key: str, bucket: str, data: bytes, mime_type: str,
) -> None:
    """Serialize the storage write with the message update and privacy removal."""
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.core.config import settings
    from app.models.conversation import Message

    sync_url = settings.database_url.replace("+asyncpg", "+psycopg2")
    engine = create_engine(sync_url)
    try:
        with Session(engine) as session, session.begin():
            message = session.scalar(select(Message).where(
                Message.id == UUID(message_id), Message.workspace_id == UUID(workspace_id),
            ).with_for_update())
            if message is None or not 0 <= attachment_index < len(message.attachments):
                return
            attachments = list(message.attachments)
            attachment = dict(attachments[attachment_index])
            if attachment.get("ready") is True and attachment.get("key") == key:
                return
            url = generate_presigned_url(bucket, key)
            upload_file(bucket, key, data, mime_type)
            attachment.update(key=key, bucket=bucket, url=url, ready=True, sizeBytes=len(data))
            attachments[attachment_index] = attachment
            message.attachments = attachments
            session.execute(notify(MessageChange(type="message.updated", workspace_id=message.workspace_id,
                                                 conversation_id=message.conversation_id, message_id=message.id)))
    finally:
        engine.dispose()
