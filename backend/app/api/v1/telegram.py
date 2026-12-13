"""Connect a Telegram bot and route authenticated private messages into the inbox."""

import base64
import hmac
import json
import os
import re
import secrets
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import require_roles
from app.core.encryption import encrypt_payload
from app.models.channel import ChannelAccount, ChannelCredential
from app.models.enums import ChannelAccountStatus, ChannelType
from app.models.workspace import User
from app.services import telegram
from app.websocket.manager import manager


router = APIRouter(tags=["telegram"])
DB = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[User, Depends(require_roles("admin"))]
WEBHOOK_PREFIX = "/api/v1/public/telegram/"


class ConnectBot(BaseModel):
    token: SecretStr


@router.post("/workspaces/{workspace_id}/channels/{channel_id}/telegram/connect")
async def connect_bot(workspace_id: UUID, channel_id: UUID, body: ConnectBot, db: DB, admin: Admin):
    base = os.getenv("CRM_PUBLIC_API_URL", "").rstrip("/")
    parsed = urlsplit(base)
    try:
        key = base64.b64decode(settings.credential_encryption_key, validate=True)
    except ValueError:
        key = b""
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query
            or parsed.fragment or parsed.path or len(key) != 32 or key == bytes(32)):
        raise HTTPException(503, "Configure o endereço público HTTPS e o armazenamento de credenciais.")
    token = body.token.get_secret_value().strip()
    if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,96}", token):
        raise HTTPException(422, "Informe um token válido do bot.")
    channel = await db.scalar(select(ChannelAccount).where(
        ChannelAccount.id == channel_id, ChannelAccount.workspace_id == workspace_id,
        ChannelAccount.channel_type == ChannelType.telegram,
    ).with_for_update())
    if not channel:
        raise HTTPException(404, "Canal Telegram não encontrado.")
    identity, _, _ = token.partition(":")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                     {"scope": f"telegram-bot:{identity}"})
    if channel.external_account_id and channel.external_account_id != identity:
        raise HTTPException(409, "Use um novo canal para conectar outro bot.")
    existing = await db.scalar(select(ChannelAccount.id).where(
        ChannelAccount.channel_type == ChannelType.telegram, ChannelAccount.external_account_id == identity,
        ChannelAccount.id != channel.id,
    ).limit(1))
    if existing:
        raise HTTPException(409, "Este bot já está conectado a outro canal.")
    bot = await telegram.bot_request(token, "getMe")
    if not isinstance(bot, dict) or str(bot.get("id")) != identity or bot.get("is_bot") is not True:
        raise HTTPException(502, "O Telegram não confirmou a identidade do bot.")
    webhook = base + WEBHOOK_PREFIX + str(channel_id)
    current = await telegram.bot_request(token, "getWebhookInfo")
    if not isinstance(current, dict) or current.get("url") not in ("", webhook):
        raise HTTPException(409, "O bot está configurado para outro endereço.")
    credential = await db.scalar(select(ChannelCredential).where(
        ChannelCredential.workspace_id == workspace_id, ChannelCredential.channel_account_id == channel.id,
        ChannelCredential.credential_type == "telegram_bot",
    ))
    previous = await telegram.channel_credentials(db, channel) if credential else {}
    secret = previous.get("webhook_secret") or secrets.token_urlsafe(32)
    if not credential:
        credential = ChannelCredential(workspace_id=workspace_id, channel_account_id=channel.id, credential_type="telegram_bot")
        db.add(credential)
    credential.encrypted_payload = encrypt_payload({"token": token, "webhook_secret": secret})
    if await telegram.bot_request(token, "setWebhook", {
        "url": webhook, "secret_token": secret, "allowed_updates": ["message"],
    }) is not True:
        raise HTTPException(502, "O Telegram não confirmou o webhook.")
    channel.status = ChannelAccountStatus.active
    channel.enabled = True
    channel.external_account_id = identity
    return {"connected": True, "username": bot.get("username")}


@router.post("/public/telegram/{channel_id}")
async def telegram_webhook(
    channel_id: UUID, request: Request, db: DB,
    x_telegram_bot_api_secret_token: Annotated[str, Header(max_length=256)] = "",
):
    channel = await db.get(ChannelAccount, channel_id)
    if not channel or channel.channel_type != ChannelType.telegram or not channel.enabled or channel.status != ChannelAccountStatus.active:
        raise HTTPException(404, "Canal não encontrado.")
    credentials = await telegram.channel_credentials(db, channel)
    expected = credentials.get("webhook_secret")
    if not expected or not hmac.compare_digest(expected.encode(), x_telegram_bot_api_secret_token.encode()):
        raise HTTPException(403, "Webhook sem autorização.")
    buffer = bytearray()
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > 128_000:
            raise HTTPException(413, "Evento grande demais.")
        buffer.extend(chunk)
    try:
        data = json.loads(buffer)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "Evento inválido.") from None
    accepted = await telegram.ingest_message(db, channel, data.get("message"))
    if accepted:
        conversation, message = accepted
        await db.commit()
        if not conversation.is_private:
            workspace = str(channel.workspace_id)
            await manager.broadcast(workspace, {"type": "conversation.updated", "conversation_id": str(conversation.id)})
            await manager.broadcast(workspace, {"type": "message.new", "conversation_id": str(conversation.id), "message_id": str(message.id)})
    return {"ok": True}
