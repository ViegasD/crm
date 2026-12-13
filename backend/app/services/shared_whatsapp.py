"""Shared-number outbox and conversation projection for the CRM."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
import logging
import os
from time import time
from urllib.parse import urlsplit
from uuid import UUID, uuid5

from fastapi import HTTPException
from botocore.exceptions import BotoCoreError, ClientError
import httpx
from sqlalchemy import or_, select

from app.core.database import AsyncSessionLocal
from app.core.config import settings
from app.core.encryption import decrypt_payload
from app.core.minio import generate_presigned_url, get_minio_client
from app.models.channel import ChannelAccount, ChannelCredential
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation, Message, MessageIdentity
from app.models.enums import ChannelAccountStatus, ContactStatus, FlowExecStatus, MessageOrigin, MessageType, SenderType, WhatsAppProvider
from app.models.flow import Flow, FlowExecution


logger = logging.getLogger(__name__)
IDENTITY_NAMESPACE = UUID("e34b17f4-be14-492f-a786-24199f973a16")
DELIVERY_ORDER = {"queued": 0, "sent": 1, "failed": 1, "delivered": 2, "read": 3}
META_SIGNUP_MARKER = "crm:meta-embedded-signup"
MEDIA_TYPES = {
    "image/jpeg": (MessageType.image, "image", 5),
    "image/png": (MessageType.image, "image", 5),
    "audio/mpeg": (MessageType.audio, "audio", 16),
    "audio/ogg": (MessageType.audio, "audio", 16),
    "video/mp4": (MessageType.video, "video", 16),
    "application/pdf": (MessageType.file, "document", 25),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (MessageType.file, "document", 25),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": (MessageType.file, "document", 25),
}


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


async def prepare_upload(workspace_id, attachment, caption):
    key = attachment.get("key")
    if not isinstance(key, str):
        raise HTTPException(422, "Selecione um arquivo enviado por este CRM.")
    try:
        workspace, folder, upload_id, filename = key.split("/")
        if workspace != str(workspace_id) or folder != "uploads" or str(UUID(upload_id)) != upload_id or not filename:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Selecione um arquivo enviado por esta empresa.") from None
    try:
        bucket = settings.minio_bucket
        info = await asyncio.to_thread(get_minio_client().head_object, Bucket=bucket, Key=key)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code in {"404", "NoSuchKey", "NotFound"}:
            raise HTTPException(422, "O arquivo enviado não está disponível.") from error
        raise HTTPException(503, "Não foi possível verificar o arquivo.") from error
    except BotoCoreError as error:
        raise HTTPException(503, "Não foi possível verificar o arquivo.") from error
    mime = info.get("ContentType", "").split(";", 1)[0].strip().lower()
    if mime not in MEDIA_TYPES:
        raise HTTPException(415, "Este formato não pode ser enviado pelo WhatsApp.")
    message_type, kind, max_mb = MEDIA_TYPES[mime]
    size = info["ContentLength"]
    if not 0 < size <= max_mb * 1024 * 1024:
        raise HTTPException(413, f"Limite deste tipo de arquivo no CRM: {max_mb} MB.")
    if caption and (len(caption) > 1024 or kind == "audio"):
        raise HTTPException(422, "Use até 1.024 caracteres na legenda. Envie áudio sem legenda.")
    link = generate_presigned_url(bucket, key, expires=3600)
    url = urlsplit(link)
    if url.scheme != "https" or not url.hostname:
        raise HTTPException(503, "O armazenamento de arquivos do WhatsApp precisa de uma URL HTTPS acessível.")
    media = {"link": link}
    if caption:
        media["caption"] = caption
    if kind == "document":
        media["filename"] = filename
    return message_type, kind, media, {
        "key": key, "bucket": bucket, "name": filename, "mimeType": mime, "sizeBytes": size,
    }


def graph_message(message):
    marker = message.metadata_["shared_whatsapp"]
    if marker.get("webchat_continuity_id"):
        from app.services.webchat_continuity import outbox_content

        typed = outbox_content(marker)
    else:
        typed = marker.get("content") or {"type": "text", "text": {"body": message.content}}
    return {"messaging_product": "whatsapp", "to": marker["to"], **typed}


def inbound_peer(conversation):
    metadata = conversation.channel_meta or {}
    inbound = metadata.get("shared_whatsapp_inbound") or {}
    recipient, at = inbound.get("recipient"), inbound.get("at")
    if not metadata.get("is_group") and isinstance(recipient, str) and type(at) is int:
        return recipient, at + 86_400
    return None, None


async def queue_message(
    db, channel, conversation, actor, body, key=None, *, automation=None, sender_name=None, prepared_template=None,
):
    if not active(channel) or channel.workspace_id != conversation.workspace_id or not channel.waba_id or not channel.phone_number_id:
        raise HTTPException(409, "Canal compartilhado indisponível")
    contains_upload = bool(body.attachments)
    template_request = getattr(body, "template", None)
    template_identity = template_request.model_dump(exclude_none=True) if template_request else None
    if template_identity:
        for optional in ("url_suffixes", "named_parameters"):
            if not template_identity.get(optional):
                template_identity.pop(optional, None)
    if contains_upload or (template_request and template_request.media_key):
        from app.services import privacy_attachments

        keys = privacy_attachments.attachment_keys(body.attachments)
        if template_request and template_request.media_key:
            keys.append(template_request.media_key)
        await privacy_attachments.lock_keys(db, channel.workspace_id, keys)
    if contains_upload and (len(body.attachments) != 1 or automation is not None):
        raise HTTPException(422, "Envie um arquivo por mensagem.")
    if not contains_upload and not template_request and (
        body.type != MessageType.text or not isinstance(body.content, str) or not body.content.strip()
    ):
        raise HTTPException(422, "Escreva uma mensagem ou anexe um arquivo.")
    if len(body.content or "") > 4096:
        raise HTTPException(422, "A mensagem excede o limite de texto")
    contact = await db.get(Contact, conversation.contact_id)
    if not contact or contact.workspace_id != channel.workspace_id or contact.status == ContactStatus.blocked:
        raise HTTPException(409, "Contato indisponível para envio")
    if (conversation.channel_meta or {}).get("is_group"):
        raise HTTPException(422, "Este canal oficial está configurado para conversas individuais.")
    if key:
        key = uuid5(IDENTITY_NAMESPACE, f"{channel.workspace_id}:{conversation.id}:{actor}:{key}")
        existing = await db.get(Message, key)
        if existing:
            existing_files = [item.get("key") for item in existing.attachments]
            saved_template = existing.metadata_.get("shared_whatsapp", {}).get("template_request")
            requested_files = [template_request.media_key] if template_request and template_request.media_key else [
                item.get("key") for item in body.attachments
            ]
            if (saved_template != template_identity
                    or (not template_request and existing.content != body.content)
                    or existing_files != requested_files):
                raise HTTPException(409, "Identificador já usado para outra mensagem")
            return existing
    phones = select(ContactPhone.phone).where(
        ContactPhone.workspace_id == channel.workspace_id,
        ContactPhone.contact_id == conversation.contact_id,
    )
    now = datetime.now(timezone.utc)
    recipient, inbound_until = inbound_peer(conversation)
    if automation is not None:
        phones = phones.where(ContactPhone.phone == automation["recipient"])
    elif recipient:
        phones = phones.where(ContactPhone.phone == recipient)
    if automation is None and not template_request and (not inbound_until or inbound_until <= int(now.timestamp())):
        raise HTTPException(409, "A janela de atendimento do WhatsApp está fechada. Use um modelo aprovado.")
    destinations = set((await db.scalars(phones.distinct().limit(2))).all())
    if not destinations:
        raise HTTPException(409, "O contato não tem um número de WhatsApp")
    if len(destinations) != 1:
        raise HTTPException(409, "Não foi possível identificar o número desta conversa.")
    to = destinations.pop()
    queued = {"state": "queued", "to": to, "next_attempt": int(now.timestamp())}
    if automation is None and not template_request:
        queued["reply_window_until"] = inbound_until
    message_type = MessageType.text
    content = body.content
    attachments = []
    if contains_upload:
        message_type, kind, media, attachment = await prepare_upload(channel.workspace_id, body.attachments[0], body.content)
        # Preserve the exact first payload for the router's durable idempotency key.
        queued.update(content={"type": kind, kind: media}, media_until=int(now.timestamp()) + 3300)
        attachments.append(attachment)
    if template_request:
        from app.services.whatsapp_templates import prepare_template

        typed, content, attachment = prepared_template or await prepare_template(
            db, channel, template_request, utility_only=bool(automation and automation.get("invoice_notice_id")),
        )
        queued.update(content=typed, template_request=template_identity)
        if attachment:
            attachments.append(attachment)
            queued["media_until"] = int(now.timestamp()) + 3300
    if automation is not None:
        if automation["window_until"] <= int(now.timestamp()):
            raise HTTPException(409, "A janela da mensagem recebida terminou.")
        queued.update(automated=True, window_until=automation["window_until"])
        for label in ("execution_id", "invoice_notice_id", "csat_survey_id", "campaign_id"):
            if label in automation:
                queued[label] = automation[label]
        if "campaign_id" in automation:
            queued["next_attempt"] = max(queued["next_attempt"], automation["not_before"])
        if automation.get("context_observations"):
            queued["context_observations"] = automation["context_observations"]
        if automation.get("payment_context"):
            queued["payment_context"] = automation["payment_context"]
    msg = Message(
        workspace_id=channel.workspace_id, conversation_id=conversation.id,
        sender_type=SenderType.bot if automation is not None else SenderType.agent,
        sender_id=actor, origin=(
            MessageOrigin.campaign if automation and automation.get("campaign_id")
            else MessageOrigin.bot if automation is not None else MessageOrigin.crm_agent
        ),
        type=message_type, content=content, attachments=attachments, is_read=True,
        metadata_={"shared_whatsapp": queued, "delivery_status": "queued"},
    )
    if sender_name:
        msg.metadata_["sender_name"] = sender_name
    if key:
        msg.id = key
    db.add(msg)
    if automation is None and not conversation.first_replied_at:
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
        if not msg or not msg.metadata_.get("shared_whatsapp") or graph_message(msg) != graph_payload:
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
        msg.metadata_ = {
            **msg.metadata_,
            "shared_whatsapp": {
                **msg.metadata_["shared_whatsapp"], "state": "confirmed", "to": recipient, "confirmed_at": int(time()),
            },
        }
    db.add(MessageIdentity(
        workspace_id=channel.workspace_id, message_id=msg.id, channel_account_id=channel.id,
        provider=WhatsAppProvider.meta_cloud, external_message_id=provider_id, wamid=provider_id,
        idempotency_key=identity, direction="outbound",
    ))
    await db.flush()
    if origin == "crm":
        from app.services.csat_service import record_delivery

        await record_delivery(db, msg, "sent")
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
        marker = msg.metadata_.get("shared_whatsapp") or {}
        if marker.get("csat_survey_id"):
            from app.services.csat_service import record_delivery

            await record_delivery(db, msg, status)
        if status == "failed" and marker.get("execution_id"):
            from app.services.flow_executor import record_automatic_delivery_failure

            await record_automatic_delivery_failure(db, msg, UUID(marker["execution_id"]))
    return msg


def broker_config():
    base = os.getenv("WHATSAPP_ROUTER_URL", "").rstrip("/")
    token = os.getenv("WHATSAPP_ROUTER_TOKEN", "")
    try:
        url = urlsplit(base)
    except ValueError:
        return None
    private_http = url.scheme == "http" and url.hostname in {"whatsapp-router", "127.0.0.1", "localhost"}
    if not token or not url.hostname or url.username or url.password or url.query or url.fragment or (
        url.scheme != "https" and not private_http
    ):
        return None
    return base, token


async def check_automation(message, channel, marker):
    try:
        execution_id = UUID(marker["execution_id"])
    except (KeyError, ValueError, TypeError):
        return None, False
    matches_context = True
    async with AsyncSessionLocal() as db:
        row = (await db.execute(
            select(FlowExecution, Flow.version, Conversation)
            .join(Flow, Flow.id == FlowExecution.flow_id)
            .join(Conversation, Conversation.id == FlowExecution.conversation_id)
            .where(
                FlowExecution.id == execution_id, FlowExecution.workspace_id == channel.workspace_id,
                FlowExecution.status.in_((FlowExecStatus.waiting_input, FlowExecStatus.completed)),
                Flow.workspace_id == channel.workspace_id, Flow.channel_account_id == channel.id,
                Flow.active.is_(True), Conversation.workspace_id == channel.workspace_id,
                Conversation.id == message.conversation_id, Conversation.channel_account_id == channel.id,
                Conversation.first_replied_at.is_(None), Conversation.is_private.is_(False),
            ),
        )).one_or_none()
        if row and (previous := marker.get("context_observations")):
            from app.services.service_operations import flow_observations

            matches_context = await flow_observations(db, row[2], set(previous)) == previous
    if row is None:
        return None, False
    execution, version, conversation = row
    if version != execution.variables.get("flow_version"):
        return None, False
    if conversation.assignee_id and str(conversation.assignee_id) != execution.variables.get("handoff_assignee_id"):
        return None, False
    return execution_id, matches_context


async def send_pending_once(client, now=None):
    from app.services.csat_service import can_dispatch as can_send_survey, record_delivery as record_survey_delivery
    from app.services import webchat_continuity

    ids = enrolled_ids()
    config = broker_config()
    if not config:
        return
    base, token = config
    clock = now
    now = int(time()) if clock is None else clock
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
            Contact.workspace_id == Message.workspace_id,
        ).order_by(Message.created_at, Message.id).limit(10))).all()
        pending = [(msg, channel, status, await signup_token(db, channel) if managed_signup(channel) else None)
                   for msg, channel, status in pending]
    for msg, channel, contact_status, provider_token in pending:
        current = msg.metadata_["shared_whatsapp"]
        automated = current.get("automated") is True
        invoice_notice = automated and "invoice_notice_id" in current
        survey_notice = automated and "csat_survey_id" in current
        webchat_invite = automated and bool(current.get(webchat_continuity.OUTBOX_MARKER))
        campaign_notice = automated and bool(current.get("campaign_id"))
        flow_notice = automated and not (invoice_notice or survey_notice or webchat_invite or campaign_notice)
        execution_id, flow_ready = await check_automation(msg, channel, current) if flow_notice else (None, False)
        cancelled = flow_notice and not flow_ready
        now = int(time()) if clock is None else clock
        if survey_notice:
            cancelled = not await can_send_survey(msg, channel, current, datetime.fromtimestamp(now, timezone.utc))
        expired = now - int(msg.created_at.timestamp()) >= 86400 * 7
        media_expired = "media_until" in current and now >= current["media_until"]
        window_until = current.get("window_until", 0) if automated else current.get("reply_window_until")
        window_closed = window_until is not None and now >= window_until
        blocked = contact_status == ContactStatus.blocked
        missing_token = managed_signup(channel) and not provider_token
        status = 410 if expired or window_closed or media_expired else 409 if blocked or missing_token or cancelled else 503
        result = None
        graph = None
        if not expired and not window_closed and not media_expired and not blocked and not missing_token and not cancelled:
            try:
                guard = nullcontext()
                if invoice_notice:
                    from app.services.invoice_cadence import authorize_send

                    guard = authorize_send(msg, channel, current, datetime.fromtimestamp(now, timezone.utc))
                elif webchat_invite:
                    guard = webchat_continuity.authorize_send(msg, channel, current, datetime.fromtimestamp(now, timezone.utc))
                elif campaign_notice:
                    from app.services.campaigns import authorize_campaign_send

                    guard = authorize_campaign_send(msg, channel, current)
                elif flow_notice and "payment_context" in current:
                    from app.services.billing_flow import authorize_send as authorize_payment_status

                    guard = authorize_payment_status(msg, channel, current)
                async with guard as refusal:
                    if refusal:
                        status = refusal
                    elif window_until is not None and (int(time()) if clock is None else clock) >= window_until:
                        status = 410
                    else:
                        graph = graph_message(msg)
                        response = await client.post(base + "/internal/v1/send", json={
                            "workspace_id": str(channel.workspace_id), "connection_id": str(channel.id),
                            "request_id": str(msg.id), "automated": automated, "payload": graph,
                            **({"origin_only": True} if webchat_invite or (flow_notice and "payment_context" in current) else {}),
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
                if terminal and window_until and now >= window_until:
                    reason = ("O prazo de envio da campanha expirou." if campaign_notice
                              else "A janela de atendimento expirou durante a espera.")
                    latest.metadata_ = {**latest.metadata_, "delivery_status_error": reason}
                elif terminal and flow_notice and "payment_context" in marker and status == 409:
                    latest.metadata_ = {**latest.metadata_,
                                        "delivery_status_error": "O status ou a autorização da cobrança precisa ser revisto."}
                elif terminal and campaign_notice and status in (403, 409):
                    latest.metadata_ = {**latest.metadata_, "delivery_status_error": "Campanha, autorização ou canal indisponível."}
                if terminal and execution_id is not None:
                    from app.services.flow_executor import record_automatic_delivery_failure

                    await record_automatic_delivery_failure(db, latest, execution_id)
                if terminal and survey_notice:
                    await record_survey_delivery(db, latest, delivery_status)
                if terminal and webchat_invite:
                    await webchat_continuity.revoke_invitation(db, channel.workspace_id, msg.id)
            thread = await db.get(Conversation, msg.conversation_id)
            publish = bool(thread and not thread.is_private)
            await db.commit()
        if publish:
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
