"""Authorize a CRM workspace to connect a phone through Embedded Signup."""

import json
import os
import re
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
import httpx
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.config import Settings, settings
from app.core.dependencies import require_roles
from app.core.encryption import encrypt_payload
from app.core.redis import get_redis
from app.models.channel import ChannelAccount, ChannelCredential
from app.models.enums import ChannelAccountStatus, ChannelType, WhatsAppOpMode, WhatsAppProvider
from app.models.workspace import User
from app.schemas.channel import ChannelAccountOut
from app.services.shared_whatsapp import META_SIGNUP_MARKER, active, broker_config, managed_signup


router = APIRouter(prefix="/workspaces/{workspace_id}/channels/whatsapp-signup", tags=["channels"])
Manager = Annotated[User, Depends(require_roles("owner", "admin"))]
GRAPH_VERSION = "v26.0"
PREFIX = "whatsapp-signup:crm:"


class SignupResult(BaseModel):
    state: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")
    code: SecretStr
    waba_id: str = Field(pattern=r"^[0-9]{1,32}$")
    phone_number_id: str | None = Field(default=None, pattern=r"^[0-9]{1,32}$")


def configuration():
    if os.getenv("CRM_META_SIGNUP_ENABLED") != "1":
        raise HTTPException(404, "Cadastro do WhatsApp indisponível")
    app_id = os.getenv("WHATSAPP_ROUTER_META_APP_ID", "")
    config_id = os.getenv("CRM_META_SIGNUP_CONFIG_ID", "")
    secret = os.getenv("CRM_META_SIGNUP_APP_SECRET", "")
    default_key = Settings.model_fields["credential_encryption_key"].default
    if not (re.fullmatch(r"[0-9]{1,32}", app_id) and re.fullmatch(r"[0-9]{1,32}", config_id)
            and secret and settings.credential_encryption_key != default_key and broker_config()):
        raise HTTPException(503, "Cadastro do WhatsApp indisponível")
    return app_id, config_id, secret


def owner(workspace_id, user):
    return json.dumps([str(workspace_id), str(user.id)], separators=(",", ":"))


@router.post("/start")
async def start_signup(workspace_id: UUID, user: Manager):
    app_id, config_id, _ = configuration()
    state = secrets.token_urlsafe(32)
    redis = await get_redis()
    await redis.set(PREFIX + state, owner(workspace_id, user), ex=600, nx=True)
    return {"app_id": app_id, "config_id": config_id, "graph_version": GRAPH_VERSION, "state": state}


@router.get("/availability")
async def signup_availability(workspace_id: UUID, user: Manager):
    configuration()
    return {"available": True}


async def verify_meta(app_id, secret, body, *, transport=None):
    token = body.code.get_secret_value()
    if not token or len(token) > 4096:
        raise HTTPException(422, "Código de autorização inválido")
    try:
        async with (transport or httpx.AsyncHTTPTransport(trust_env=False)) as client:
            async def get(path, *, params=None, headers=None):
                # The Graph token endpoints carry secrets in their query string.
                # Use the transport so httpx does not write the request URL to its access logger.
                request = httpx.Request(
                    "GET", f"https://graph.facebook.com/{GRAPH_VERSION}/{path}",
                    params=params, headers=headers, extensions={"timeout": httpx.Timeout(12).as_dict()},
                )
                response = await client.handle_async_request(request)
                response.request = request
                try:
                    await response.aread()
                    response.raise_for_status()
                    return response.json()
                finally:
                    await response.aclose()

            exchanged = await get("oauth/access_token", params={
                "client_id": app_id, "client_secret": secret, "code": token,
            })
            provider_token = exchanged.get("access_token")
            if not isinstance(provider_token, str) or not provider_token:
                raise ValueError
            audit = await get("debug_token", params={"input_token": provider_token}, headers={
                "Authorization": f"Bearer {app_id}|{secret}",
            })
            debug = audit["data"]
            scopes = set(debug.get("scopes") or ())
            scopes.update(item.get("scope") for item in debug.get("granular_scopes") or [] if isinstance(item, dict))
            if debug.get("is_valid") is not True or str(debug.get("app_id")) != app_id or not {
                "whatsapp_business_messaging", "whatsapp_business_management",
            }.issubset(scopes):
                raise HTTPException(403, "Permissões do WhatsApp não confirmadas")
            result = await get(f"{body.waba_id}/phone_numbers", params={
                "fields": "id,display_phone_number,verified_name,is_on_biz_app,platform_type,status", "limit": 100,
            }, headers={"Authorization": f"Bearer {provider_token}"})
            options = result["data"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(502, "A Meta não confirmou a autorização") from None
    phone = None
    if isinstance(options, list):
        if body.phone_number_id:
            phone = next((item for item in options if isinstance(item, dict) and item.get("id") == body.phone_number_id), None)
        elif not (result.get("paging") or {}).get("next"):
            candidates = [item for item in options if isinstance(item, dict) and item.get("is_on_biz_app") is True
                          and item.get("platform_type") == "CLOUD_API"]
            if len(candidates) == 1:
                phone = candidates[0]
        if not body.phone_number_id and not phone:
            raise HTTPException(409, "A Meta não identificou um único número. Selecione o número na Meta e tente novamente.")
    if not phone:
        raise HTTPException(403, "Número não confirmado para esta conta do WhatsApp")
    return phone, provider_token


async def provision_number(account, app_id, token, *, transport=None):
    config = broker_config()
    if not config:
        raise HTTPException(503, "Conexão com o roteador indisponível")
    base, service_token = config
    try:
        async with httpx.AsyncClient(timeout=55, trust_env=False, follow_redirects=False, transport=transport) as client:
            response = await client.post(base + "/internal/v1/crm-bindings", headers={
                "Authorization": f"Bearer {service_token}",
            }, json={
                "workspace_id": str(account.workspace_id), "connection_id": str(account.id),
                "app_id": app_id, "waba_id": account.waba_id, "phone_number_id": account.phone_number_id,
                "access_token": token,
            })
        if response.status_code == 409:
            raise HTTPException(409, "Este número já está vinculado. Revise a integração existente antes de conectar.")
        response.raise_for_status()
        if response.json() != {"active": True}:
            raise ValueError
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "A ativação do webhook não foi confirmada. Tente conectar novamente.") from None


@router.post("/complete", response_model=ChannelAccountOut)
async def complete_signup(
    workspace_id: UUID, body: SignupResult, user: Manager, db: AsyncSession = Depends(get_db),
):
    app_id, _, secret = configuration()
    redis = await get_redis()
    # Consume the state for its owner only, even when two requests arrive together.
    consumed = await redis.eval(
        "if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0",
        1, PREFIX + body.state, owner(workspace_id, user),
    )
    if not consumed:
        raise HTTPException(403, "Autorização expirada. Inicie a conexão novamente.")
    phone, token = await verify_meta(app_id, secret, body)
    phone_id = phone.get("id", "")
    if not isinstance(phone_id, str) or not re.fullmatch(r"[0-9]{1,32}", phone_id):
        raise HTTPException(403, "A Meta não confirmou o número selecionado.")
    coexistence = phone.get("is_on_biz_app") is True
    if phone.get("platform_type") != "CLOUD_API" or (not coexistence and phone.get("status") != "CONNECTED"):
        raise HTTPException(409, "Conecte pelo WhatsApp Business ou conclua o registro do número na Meta antes de continuar.")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:phone, 0))"),
                     {"phone": f"crm-meta-signup:{phone_id}"})
    duplicates = (await db.scalars(select(ChannelAccount).where(
        ChannelAccount.provider == WhatsAppProvider.meta_cloud,
        ChannelAccount.phone_number_id == phone_id,
    ).with_for_update())).all()
    if any(item.workspace_id != workspace_id or item.waba_id != body.waba_id for item in duplicates) or len(duplicates) > 1:
        raise HTTPException(409, "Número já vinculado a outro canal")
    if duplicates:
        account = duplicates[0]
        if active(account) and not managed_signup(account):
            raise HTTPException(409, "Já existe um canal ativo para este número")
    else:
        account = ChannelAccount(
            workspace_id=workspace_id, channel_type=ChannelType.whatsapp, provider=WhatsAppProvider.meta_cloud,
            display_name=str(phone.get("verified_name") or "WhatsApp Business")[:255],
            phone_number=str(phone.get("display_phone_number") or "")[:30],
            phone_number_id=phone_id, waba_id=body.waba_id,
            is_official=True, status=ChannelAccountStatus.paused, enabled=False,
            external_account_id=META_SIGNUP_MARKER,
        )
        db.add(account)
        await db.flush()
    # Persist the stable channel ID before the remote operation. A retry after a
    # timeout uses the same binding even if Meta already verified its callback.
    account_id = account.id
    await db.commit()
    account = await db.get(ChannelAccount, account_id, with_for_update=True, populate_existing=True)
    if not account or (active(account) and not managed_signup(account)):
        raise HTTPException(409, "O canal mudou durante a conexão. Atualize a página e tente novamente.")
    await provision_number(account, app_id, token)
    credential = await db.scalar(select(ChannelCredential).where(
        ChannelCredential.channel_account_id == account.id, ChannelCredential.workspace_id == workspace_id,
        ChannelCredential.credential_type == "meta_cloud",
    ))
    if credential is None:
        credential = ChannelCredential(channel_account_id=account.id, workspace_id=workspace_id, credential_type="meta_cloud")
        db.add(credential)
    credential.encrypted_payload = encrypt_payload({"access_token": token, "app_secret": secret, "app_id": app_id})
    account.operation_mode = WhatsAppOpMode.business_app_coexistence if coexistence else WhatsAppOpMode.official_api_only
    account.supports_coexistence = coexistence
    account.supports_echo_webhooks = coexistence
    account.external_account_id = META_SIGNUP_MARKER
    account.status = ChannelAccountStatus.active
    account.enabled = True
    await db.flush()
    return account
