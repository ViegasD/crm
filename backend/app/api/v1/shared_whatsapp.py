"""Internal ingress from the shared WhatsApp router."""

import hmac
import os
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.whatsapp.meta_cloud import MetaCloudAdapter
from app.core.database import get_db
from app.core.encryption import decrypt_payload
from app.models.channel import ChannelAccount, ChannelCredential
from app.models.conversation import Conversation
from app.models.enums import ChannelAccountStatus
from app.services.message_service import persist_normalized_event
from app.services.shared_whatsapp import active, apply_status, enrolled, managed_signup, mirror_outbound
from app.websocket.manager import manager


router = APIRouter(prefix="/internal/whatsapp-shared", include_in_schema=False)


class ChannelBinding(BaseModel):
    workspace_id: UUID
    connection_id: UUID
    app_id: str
    waba_id: str
    phone_number_id: str


class Delivery(ChannelBinding):
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    kind: str
    automation_allowed: bool = False
    payload: dict


async def scoped_channel(db, body, authorization, *, require_active=True):
    secret = os.getenv("WHATSAPP_ROUTER_INBOUND_TOKEN", "")
    app_id = os.getenv("WHATSAPP_ROUTER_META_APP_ID", "")
    if not secret or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(401, "Service authentication failed")
    if not app_id or body.app_id != app_id:
        raise HTTPException(403, "Unexpected Meta app")
    channel = await db.get(ChannelAccount, body.connection_id, with_for_update=True)
    if (
        not channel or not enrolled(channel) or channel.status == ChannelAccountStatus.disconnected
        or (channel.workspace_id, channel.waba_id, channel.phone_number_id) != (
            body.workspace_id, body.waba_id, body.phone_number_id,
        )
    ):
        raise HTTPException(403, "Channel scope mismatch")
    if require_active and not active(channel):
        raise HTTPException(503, "Channel is temporarily paused")
    return channel


@router.post("/activate")
async def activate_binding(
    body: ChannelBinding, db: AsyncSession = Depends(get_db), authorization: str = Header(default=""),
):
    channel = await scoped_channel(db, body, authorization, require_active=False)
    if managed_signup(channel):
        raise HTTPException(409, "Complete activation through Embedded Signup")
    if active(channel):
        return {"active": True}
    credential = await db.scalar(select(ChannelCredential).where(
        ChannelCredential.channel_account_id == channel.id, ChannelCredential.workspace_id == channel.workspace_id,
        ChannelCredential.credential_type == "meta_cloud",
    ))
    try:
        verified = decrypt_payload(credential.encrypted_payload) if credential else {}
    except (ValueError, TypeError):
        raise HTTPException(409, "Channel authorization is unreadable") from None
    if not verified.get("access_token") or verified.get("app_id") != body.app_id:
        raise HTTPException(409, "Complete Meta authorization before activating the channel")
    channel.enabled = True
    channel.status = ChannelAccountStatus.active
    await db.commit()
    return {"active": True}


@router.post("/deliveries")
async def receive_delivery(
    body: Delivery, db: AsyncSession = Depends(get_db), authorization: str = Header(default=""),
):
    channel = await scoped_channel(db, body, authorization)
    changed = {}
    payload = body.payload
    if body.kind == "outbound":
        graph = payload.get("graph_payload")
        origin = payload.get("origin_product")
        if not isinstance(graph, dict) or origin not in ["guto", "crm"]:
            raise HTTPException(422, "Invalid outbound observation")
        message = await mirror_outbound(db, channel, payload.get("message_id"), graph, origin, payload.get("request_id"))
        changed[message.id] = message
    elif body.kind == "webhook":
        try:
            entry, = payload["entry"]
            change, = entry["changes"]
            value = change["value"]
            if payload["object"] != "whatsapp_business_account" or entry["id"] != body.waba_id or (
                value["metadata"]["phone_number_id"] != body.phone_number_id
            ):
                raise ValueError
            field = change["field"]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise HTTPException(422, "Invalid scoped webhook") from None
        if field == "messages":
            normalized = MetaCloudAdapter("", body.phone_number_id, "")
            for event in normalized.parse_webhook({}, {
                **payload, "entry": [{**entry, "changes": [{**change, "value": {**value, "statuses": []}}]}],
            }):
                if not event.external_message_id or not event.contact_phone:
                    continue
                event.workspace_id = str(body.workspace_id)
                event.channel_account_id = str(body.connection_id)
                message = await persist_normalized_event(
                    db, channel, event, automation_allowed=body.automation_allowed,
                )
                if message:
                    changed[message.id] = message
            for status in value.get("statuses") or []:
                if isinstance(status, dict):
                    message = await apply_status(db, channel, status)
                    if message:
                        changed[message.id] = message
        elif field == "smb_message_echoes":
            echoes = value.get("message_echoes") or value.get("messages") or [value.get("message_echo")]
            for echo in echoes:
                if not isinstance(echo, dict) or not echo.get("id") or not (echo.get("to") or echo.get("recipient_id")):
                    continue
                graph = {**echo, "to": echo.get("to") or echo.get("recipient_id")}
                message = await mirror_outbound(db, channel, echo["id"], graph, "phone")
                changed[message.id] = message
        else:
            raise HTTPException(422, "Unsupported webhook field")
    else:
        raise HTTPException(422, "Unsupported delivery kind")
    await db.commit()
    for msg in changed.values():
        thread = await db.get(Conversation, msg.conversation_id)
        if not thread or thread.is_private:
            continue
        await manager.broadcast(str(body.workspace_id), {
            "type": "message.new", "conversation_id": str(msg.conversation_id), "message_id": str(msg.id),
        })
    return {"accepted": True}
