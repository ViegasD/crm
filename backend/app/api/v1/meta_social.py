"""Authenticated Meta callbacks, verified bindings and human-reviewed public replies."""

import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, SecretStr, StringConstraints
from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_workspace_member, require_roles, require_workspace_member
from app.core.encryption import decrypt_payload, encrypt_payload
from app.models.audit import SecurityAuditLog
from app.models.channel import ChannelAccount
from app.models.conversation import Conversation, Message
from app.models.enums import ChannelAccountStatus, ConversationStatus, MessageOrigin, MessageType, SenderType, WorkspaceRole
from app.models.meta_social import MetaPublicReply, MetaSocialBinding
from app.models.workspace import User
from app.services import meta_social
from app.services.conversation_service import get_visible_conversation_or_404
from app.services.timeline_service import log_message_event
from app.websocket.manager import manager


router = APIRouter(tags=["meta-social"])
DB = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[User, Depends(require_roles("admin"))]
Member = Annotated[User, Depends(require_workspace_member)]
Membership = Annotated[tuple, Depends(get_workspace_member)]
BINDING = "/workspaces/{workspace_id}/channels/{channel_id}/meta-social"
WEBHOOK = "/public/meta-social/{app_alias}"
REPLIES = "/workspaces/{workspace_id}/conversations/{conversation_id}/public-replies"
PENDING_REPLY = ("publishing", "unknown")
APPROVED = "social.public_reply_approved"
RECONCILIATION_REQUIRED = "Confira a resposta na publicação original e informe o ID exato da Meta."


class Connect(BaseModel):
    object_type: Literal["instagram", "page"]
    app_alias: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    account_id: str = Field(pattern=r"^[0-9]{1,64}$")
    token: SecretStr


class Reply(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Review(BaseModel):
    confirmed_publication: Literal[True]


class ReconcileReply(Review):
    provider_reply_id: Annotated[str, StringConstraints(
        strip_whitespace=True, pattern=r"^[0-9]{1,64}(?:_[0-9]{1,64})?$",
    )]


def security_event(db, workspace_id, actor, action, target_id, *, details=None):
    db.add(SecurityAuditLog(workspace_id=workspace_id, user_id=actor, action=action,
                            target_type="meta_social", target_id=target_id, new_value=details,
                            created_at=datetime.now(timezone.utc)))


@router.post(BINDING)
async def connect(workspace_id: UUID, channel_id: UUID, body: Connect, db: DB, actor: Admin):
    try:
        key = base64.b64decode(settings.credential_encryption_key, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32 or key == bytes(32) or not meta_social.configuration(body.app_alias):
        raise HTTPException(503, "O aplicativo Meta e a criptografia precisam ser configurados.")
    token = body.token.get_secret_value().strip()
    if not 16 <= len(token) <= 2048 or not token.isascii() or any(char.isspace() for char in token):
        raise HTTPException(422, "Informe um token de acesso válido.")
    channel = await db.scalar(select(ChannelAccount).where(
        ChannelAccount.id == channel_id, ChannelAccount.workspace_id == workspace_id,
        ChannelAccount.channel_type == meta_social.CHANNEL_TYPES[body.object_type],
    ).with_for_update())
    if not channel:
        raise HTTPException(404, "Canal social não encontrado.")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"meta-social:{body.object_type}:{body.account_id}"})
    duplicate = await db.scalar(select(MetaSocialBinding.channel_account_id).where(
        MetaSocialBinding.object_type == body.object_type, MetaSocialBinding.provider_id == body.account_id,
        MetaSocialBinding.channel_account_id != channel_id,
    ))
    binding = await db.get(MetaSocialBinding, channel_id)
    if duplicate or (binding and binding.provider_id != body.account_id):
        raise HTTPException(409, "A conta social já está vinculada. Use a mesma conta ao reconectar.")
    fields = "user_id,username" if body.object_type == "instagram" else "id,name,category"
    me = await meta_social.graph(body.object_type, token, "GET", "me", params={"fields": fields})
    actual_id = str(me.get("user_id") or me.get("id")) if body.object_type == "instagram" else str(me.get("id"))
    if actual_id != body.account_id or (body.object_type == "page" and not me.get("category")):
        raise HTTPException(409, "O token não corresponde à conta social informada.")
    fields = ["messages", "comments" if body.object_type == "instagram" else "feed"]
    subscription = await meta_social.graph(
        body.object_type, token, "POST", f"{body.account_id}/subscribed_apps",
        params={"subscribed_fields": ",".join(fields)},
    )
    if subscription.get("success") is not True:
        raise HTTPException(502, "A Meta não confirmou a inscrição das mensagens.")
    if binding is None:
        binding = MetaSocialBinding(channel_account_id=channel.id, workspace_id=workspace_id)
        db.add(binding)
    binding.app_alias, binding.object_type, binding.provider_id = body.app_alias, body.object_type, body.account_id
    binding.encrypted_token = encrypt_payload({"access_token": token})
    channel.external_account_id = body.account_id
    channel.is_official = True
    channel.enabled, channel.status = True, ChannelAccountStatus.active
    security_event(db, workspace_id, actor.id, "social.channel_connected", channel.id)
    return {"connected": True}


@router.get(WEBHOOK)
async def challenge(app_alias: str, mode: Annotated[str, Query(alias="hub.mode", max_length=30)] = "",
                    token: Annotated[str, Query(alias="hub.verify_token", max_length=256)] = "",
                    challenge_text: Annotated[str, Query(alias="hub.challenge", max_length=256)] = ""):
    app = meta_social.configuration(app_alias)
    if not app or mode != "subscribe" or not challenge_text or not hmac.compare_digest(app["verify_token"].encode(), token.encode()):
        raise HTTPException(403, "Verificação não autorizada.")
    return PlainTextResponse(challenge_text)


@router.post(WEBHOOK)
async def receive(app_alias: str, request: Request, db: DB,
                  x_hub_signature_256: Annotated[str, Header(max_length=96)] = ""):
    app = meta_social.configuration(app_alias)
    if not app:
        raise HTTPException(404, "Aplicativo indisponível.")
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > 384_000:
            raise HTTPException(413, "Evento muito grande.")
        raw.extend(block)
    expected = "sha256=" + hmac.new(app["app_secret"].encode(), raw, sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), x_hub_signature_256.encode()):
        raise HTTPException(403, "Assinatura inválida.")
    try:
        payload = json.loads(raw)
        kind = payload["object"]
        if kind not in meta_social.CHANNEL_TYPES or not isinstance(payload["entry"], list):
            raise ValueError
    except (TypeError, ValueError, KeyError, RecursionError):
        raise HTTPException(400, "Evento inválido.") from None
    events = []
    deliveries = []
    for entry in meta_social.records(payload["entry"]):
        account_id = entry.get("id")
        if not meta_social.external_id(account_id):
            continue
        deliveries.extend((account_id, event) for event in meta_social.parse_events(kind, account_id, entry))
    # Inbound transactions can touch several contacts. Use a stable lock order.
    for account_id, event in sorted(deliveries, key=lambda row: (row[0], row[1].kind, row[1].source_id)):
        row = (await db.execute(select(MetaSocialBinding, ChannelAccount).join(ChannelAccount, and_(
            ChannelAccount.id == MetaSocialBinding.channel_account_id,
            ChannelAccount.workspace_id == MetaSocialBinding.workspace_id,
        )).where(
            MetaSocialBinding.app_alias == app_alias, MetaSocialBinding.object_type == kind,
            MetaSocialBinding.provider_id == account_id, ChannelAccount.channel_type == meta_social.CHANNEL_TYPES[kind],
            ChannelAccount.enabled.is_(True), ChannelAccount.status == ChannelAccountStatus.active,
        ))).one_or_none()
        if row and (event_result := await meta_social.ingest(db, *row, event)):
            events.append(event_result)
    await db.commit()
    for conversation, message in events:
        if conversation.is_private:
            continue
        workspace = str(conversation.workspace_id)
        await manager.broadcast(workspace, {"type": "conversation.updated", "conversation_id": str(conversation.id)})
        await manager.broadcast(workspace, {"type": "message.new", "conversation_id": str(conversation.id), "message_id": str(message.id)})
    return {"accepted": len(events)}


def reply_out(row, actor, *, can_review=False, publish_blocked=False):
    return {"id": row.id, "content": row.content, "status": row.status, "created_at": row.created_at,
            "can_publish": row.status == "draft" and row.author_id == actor.id,
            "can_reconcile": row.status in PENDING_REPLY and (row.author_id == actor.id or can_review),
            "publish_blocked": publish_blocked}


def operator_can_review(membership):
    return membership.role in (WorkspaceRole.admin, WorkspaceRole.supervisor)


async def target(db, workspace, conversation, actor):
    thread = await get_visible_conversation_or_404(db, workspace, conversation, actor)
    binding, comment = await meta_social.conversation_target(db, thread, "public")
    return thread, binding, comment


def source_replies(thread, comment):
    return select(MetaPublicReply.id).join(
        Conversation, Conversation.id == MetaPublicReply.conversation_id,
    ).where(
        MetaPublicReply.workspace_id == thread.workspace_id, Conversation.workspace_id == thread.workspace_id,
        Conversation.channel_account_id == thread.channel_account_id,
        Conversation.channel_meta["meta_social_mode"].astext == "public",
        Conversation.channel_meta["meta_social_source_id"].astext == comment,
    )


async def source_locked_reply(db, thread, comment, reply_id):
    # Serialize publication and reconciliation for this account's source comment, including reopened threads.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"meta-public-reply:{thread.workspace_id}:{thread.channel_account_id}:{comment}"})
    return await db.scalar(select(MetaPublicReply).where(
        MetaPublicReply.workspace_id == thread.workspace_id,
        MetaPublicReply.conversation_id == thread.id, MetaPublicReply.id == reply_id,
    ).with_for_update().execution_options(populate_existing=True))


async def reply_id_is_recorded(db, thread, comment, row, external_id):
    return await db.scalar(source_replies(thread, comment).where(
        MetaPublicReply.provider_reply_id == external_id, MetaPublicReply.id != row.id,
    ).limit(1)) is not None


def source_identity(binding, comment):
    return {"channel_id": str(binding.channel_account_id), "object_type": binding.object_type,
            "account_id": binding.provider_id, "comment_id": comment}


@router.get(REPLIES)
async def replies(workspace_id: UUID, conversation_id: UUID, db: DB, member: Membership):
    actor, membership = member
    thread, _, comment = await target(db, workspace_id, conversation_id, actor.id)
    blocked = await db.scalar(source_replies(thread, comment).where(MetaPublicReply.status.in_(PENDING_REPLY)).limit(1))
    rows = await db.scalars(select(MetaPublicReply).where(
        MetaPublicReply.workspace_id == workspace_id, MetaPublicReply.conversation_id == conversation_id,
    ).order_by(MetaPublicReply.status.in_(PENDING_REPLY).desc(), MetaPublicReply.created_at.desc()).limit(50))
    return [reply_out(row, actor, can_review=operator_can_review(membership), publish_blocked=blocked is not None)
            for row in rows]


@router.post(REPLIES, status_code=201)
async def draft_reply(workspace_id: UUID, conversation_id: UUID, body: Reply, db: DB, actor: Member):
    thread, binding, _ = await target(db, workspace_id, conversation_id, actor.id)
    if thread.status == ConversationStatus.resolved:
        raise HTTPException(409, "Reabra a conversa para responder ao comentário.")
    if binding.object_type == "instagram" and len(body.content) > 1000:
        raise HTTPException(422, "Use até 1.000 caracteres na resposta pública do Instagram.")
    row = MetaPublicReply(workspace_id=workspace_id, conversation_id=conversation_id, author_id=actor.id, content=body.content)
    db.add(row)
    await db.flush()
    return reply_out(row, actor)


@router.delete(REPLIES + "/{reply_id}", status_code=204)
async def discard_reply(workspace_id: UUID, conversation_id: UUID, reply_id: UUID, db: DB, actor: Member):
    await target(db, workspace_id, conversation_id, actor.id)
    row = await db.scalar(select(MetaPublicReply).where(
        MetaPublicReply.workspace_id == workspace_id, MetaPublicReply.conversation_id == conversation_id,
        MetaPublicReply.id == reply_id, MetaPublicReply.author_id == actor.id,
    ).with_for_update())
    if not row:
        raise HTTPException(404, "Rascunho não encontrado.")
    if row.status != "draft":
        raise HTTPException(409, "O rascunho saiu da revisão.")
    await db.delete(row)


@router.post(REPLIES + "/{reply_id}/publish")
async def publish_reply(workspace_id: UUID, conversation_id: UUID, reply_id: UUID, body: Review, db: DB, actor: Member):
    thread, binding, comment = await target(db, workspace_id, conversation_id, actor.id)
    row = await source_locked_reply(db, thread, comment, reply_id)
    if not row or row.author_id != actor.id:
        raise HTTPException(404, "Rascunho não encontrado.")
    if row.status != "draft":
        return reply_out(row, actor)
    if thread.status == ConversationStatus.resolved:
        raise HTTPException(409, "Reabra a conversa para responder ao comentário.")
    if await db.scalar(source_replies(thread, comment).where(MetaPublicReply.status.in_(PENDING_REPLY)).limit(1)):
        raise HTTPException(409, "Verifique a publicação pendente deste comentário antes de publicar outra resposta.")
    token = decrypt_payload(binding.encrypted_token)["access_token"]
    row.status, row.reviewer_id = "publishing", actor.id
    security_event(db, workspace_id, actor.id, APPROVED, row.id, details=source_identity(binding, comment))
    # A durable reservation prevents any retry from making a second POST after an interrupted response.
    await db.commit()
    row = await source_locked_reply(db, thread, comment, reply_id)
    if not row:
        raise HTTPException(404, "Rascunho não encontrado.")
    if row.status != "publishing":
        return reply_out(row, actor)
    try:
        edge = "replies" if binding.object_type == "instagram" else "comments"
        result = await meta_social.graph(binding.object_type, token, "POST", f"{comment}/{edge}", payload={"message": row.content})
        external_id = result.get("id")
        if (not meta_social.external_id(external_id) or external_id == comment
                or await reply_id_is_recorded(db, thread, comment, row, external_id)):
            raise HTTPException(502)
    except HTTPException:
        # The Graph adapter collapses provider 4xx into one response, including transient errors.
        row.status = "unknown"
        await db.commit()
        return reply_out(row, actor)
    await record_publication(db, thread, row, external_id, actor, datetime.now(timezone.utc))
    return reply_out(row, actor)


async def verified_reply_time(binding, comment, external_id, content, approved_at):
    instagram = binding.object_type == "instagram"
    fields = ("id,parent_id,user,text,timestamp,hidden" if instagram
              else "id,parent,from,message,created_time,is_private,is_hidden")
    try:
        token = decrypt_payload(binding.encrypted_token)["access_token"]
        result = await meta_social.graph(binding.object_type, token, "GET", external_id, params={"fields": fields})
    except HTTPException as error:
        if error.status_code >= 500:
            raise HTTPException(503, "A Meta está indisponível para verificação. Tente verificar novamente.") from None
        raise HTTPException(409, RECONCILIATION_REQUIRED) from None
    parent = result.get("parent_id") if instagram else meta_social.value_at(result, "parent", "id")
    # Instagram's from.id is scoped to messaging and can differ from the IG User ID on the binding.
    if instagram:
        user = result.get("user")
        author_id = user if isinstance(user, str) else meta_social.value_at(result, "user", "id")
    else:
        author_id = meta_social.value_at(result, "from", "id")
    raw_time = result.get("timestamp" if instagram else "created_time")
    try:
        published_at = datetime.fromisoformat(raw_time)
    except (TypeError, ValueError):
        published_at = None
    if (result.get("id") != external_id or external_id == comment or parent != comment
            or author_id != binding.provider_id or result.get("text" if instagram else "message") != content
            or result.get("hidden" if instagram else "is_hidden", False) is not False
            or (not instagram and result.get("is_private") is not False)
            or published_at is None or published_at.utcoffset() is None
            or published_at < approved_at.replace(microsecond=0)
            or published_at > datetime.now(timezone.utc) + timedelta(minutes=1)):
        raise HTTPException(409, RECONCILIATION_REQUIRED)
    return published_at


@router.post(REPLIES + "/{reply_id}/reconcile")
async def reconcile_reply(workspace_id: UUID, conversation_id: UUID, reply_id: UUID, body: ReconcileReply,
                          db: DB, member: Membership):
    actor, membership = member
    can_review = operator_can_review(membership)
    thread, binding, comment = await target(db, workspace_id, conversation_id, actor.id)
    row = await source_locked_reply(db, thread, comment, reply_id)
    if not row or (row.author_id != actor.id and not can_review):
        raise HTTPException(404, "Resposta pública não encontrada.")
    external_id = body.provider_reply_id
    if row.status == "published" and row.provider_reply_id == external_id:
        return reply_out(row, actor, can_review=can_review)
    if row.status not in PENDING_REPLY or (row.provider_reply_id is not None and row.provider_reply_id != external_id):
        raise HTTPException(409, "Esta resposta não está pendente de verificação com esse ID.")
    approval = await db.scalar(select(SecurityAuditLog).where(
        SecurityAuditLog.workspace_id == workspace_id, SecurityAuditLog.target_id == row.id,
        SecurityAuditLog.target_type == "meta_social", SecurityAuditLog.action == APPROVED,
    ).order_by(SecurityAuditLog.created_at.desc()).limit(1))
    if not approval or (approval.new_value is not None and approval.new_value != source_identity(binding, comment)):
        raise HTTPException(409, RECONCILIATION_REQUIRED)
    if row.status == "publishing" and datetime.now(timezone.utc) - approval.created_at < timedelta(minutes=1):
        raise HTTPException(409, "A publicação ainda está em processamento. Aguarde um minuto e verifique novamente.")
    if await reply_id_is_recorded(db, thread, comment, row, external_id):
        raise HTTPException(409, "Esta resposta da Meta já foi registrada.")
    published_at = await verified_reply_time(binding, comment, external_id, row.content, approval.created_at)
    sender = await db.get(User, row.reviewer_id) if row.reviewer_id else None
    security_event(db, workspace_id, actor.id, "social.public_reply_reconciled", row.id,
                   details={**source_identity(binding, comment), "provider_reply_id": external_id})
    await record_publication(db, thread, row, external_id, sender, published_at)
    return reply_out(row, actor, can_review=can_review)


async def record_publication(db, thread, row, external_id, sender, published_at):
    workspace_id = thread.workspace_id
    sender_id = sender.id if sender else row.reviewer_id
    row.status, row.provider_reply_id = "published", external_id
    message = Message(workspace_id=workspace_id, conversation_id=thread.id, sender_type=SenderType.agent,
                      sender_id=sender_id or row.id, origin=MessageOrigin.crm_agent, type=MessageType.text,
                      content=row.content, created_at=published_at,
                      metadata_={"public_reply_id": external_id, "delivery_status": "sent",
                                 "sender_name": sender.name if sender else None})
    db.add(message)
    thread.first_replied_at = min(thread.first_replied_at or published_at, published_at)
    await db.flush()
    await log_message_event(db, workspace_id=workspace_id, conversation_id=thread.id, direction="outbound",
                            message_id=message.id, actor_id=sender_id, actor_type="agent")
    await db.commit()
    if not thread.is_private:
        await manager.broadcast(str(workspace_id), {"type": "message.new", "conversation_id": str(thread.id), "message_id": str(message.id)})
