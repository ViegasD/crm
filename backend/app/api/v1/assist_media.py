"""Authorize media analysis and reserve usage against the existing Assist ledger."""

from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_workspace_member
from app.models.assist import AssistRun, AssistSettings
from app.models.conversation import Message
from app.models.enums import MessageOrigin, MessageType, SenderType
from app.models.privacy import PrivacySubject
from app.models.workspace import User, UserWorkspaceMembership
from app.services import assist_media, assist_usage
from app.services.conversation_service import get_visible_conversation_or_404


router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["assist"])
ATTACHMENT = "/conversations/{conversation_id}/messages/{message_id}/attachments/{attachment_index}/assist"
DB = Annotated[AsyncSession, Depends(get_db)]
Member = Annotated[User, Depends(require_workspace_member)]
AttachmentIndex = Annotated[int, Path(ge=0, le=49)]


class MediaConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_unredacted_upload: StrictBool


class MediaAvailability(BaseModel):
    kind: assist_media.MediaKind
    available: bool
    max_bytes: int


class MediaAnalysis(BaseModel):
    id: UUID
    kind: assist_media.MediaKind
    model: str
    text: str


async def _attachment(db, workspace_id, conversation_id, message_id, index, actor_id):
    conversation = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor_id)
    if (conversation.channel_meta or {}).get("is_group"):
        raise HTTPException(409, "A análise está disponível para conversas individuais.")
    subject = await db.get(PrivacySubject, (workspace_id, conversation.contact_id), populate_existing=True)
    if subject and (subject.consent == "withdrawn" or subject.anonymized_at is not None):
        raise HTTPException(409, "A política de privacidade deste contato impede a análise de mídia.")
    message = await db.scalar(select(Message).where(
        Message.workspace_id == workspace_id, Message.conversation_id == conversation_id, Message.id == message_id,
        Message.sender_type == SenderType.contact, Message.origin == MessageOrigin.customer,
        Message.type != MessageType.internal_note,
    ).execution_options(populate_existing=True))
    attachments = message.attachments if message else None
    if not isinstance(attachments, list) or index >= len(attachments) or not isinstance(attachments[index], dict):
        raise HTTPException(404, "Anexo não encontrado nesta conversa.")
    return assist_media.stored_media(workspace_id, message_id, index, attachments[index])


async def _policy_model(db, workspace_id, media):
    policy = await db.get(AssistSettings, workspace_id, populate_existing=True)
    return assist_media.enabled_model(workspace_id, policy, media.format)


async def _reserve(db, workspace_id, conversation_id, actor_id, media):
    # The shared lock prevents media and text drafts from exceeding the common minute quota.
    for scope in ("assist-policy", "assist-run"):
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                         {"scope": f"{scope}:{workspace_id}"})
    model = await _policy_model(db, workspace_id, media)
    if model is None:
        raise HTTPException(409, "O espaço de trabalho não autorizou o envio deste tipo de mídia à OpenAI.")
    now = datetime.now(timezone.utc)
    minute = AssistRun.created_at > now - timedelta(minutes=1)
    media_run = AssistRun.kind.in_(assist_media.MEDIA_KINDS)
    window = select(
        func.count().filter(minute),
        func.count().filter(minute, media_run),
        func.count().filter(media_run),
    ).select_from(AssistRun).where(
        AssistRun.workspace_id == workspace_id, AssistRun.created_at > now - timedelta(days=1),
    )
    recent, media_recent, media_daily = (await db.execute(window)).one()
    if media_daily >= assist_media.DAILY_MEDIA_LIMIT:
        raise HTTPException(429, "O limite de análises de mídia das últimas 24 horas foi atingido.")
    if recent >= 12 or media_recent >= assist_media.MINUTE_MEDIA_LIMIT:
        raise HTTPException(429, "Aguarde um minuto para solicitar outra análise.", headers={"Retry-After": "60"})
    run = AssistRun(workspace_id=workspace_id, conversation_id=conversation_id, actor_id=actor_id,
                    model=model, kind=media.format.kind)
    db.add(run)
    await db.flush()
    run_id = run.id
    await db.commit()
    return run_id, model


async def _check_current_access(db, workspace_id, conversation_id, message_id, index, actor_id, media, model):
    db.expire_all()
    membership = await db.scalar(select(UserWorkspaceMembership.id).where(
        UserWorkspaceMembership.workspace_id == workspace_id, UserWorkspaceMembership.user_id == actor_id,
    ))
    if membership is None:
        raise HTTPException(403, "Acesso ao espaço de trabalho indisponível.")
    if await _attachment(db, workspace_id, conversation_id, message_id, index, actor_id) != media:
        raise HTTPException(409, "O anexo mudou. Solicite outra revisão.")
    if await _policy_model(db, workspace_id, media) != model:
        raise HTTPException(409, "A autorização para analisar esta mídia mudou.")


async def _finish(db, run_id, status, model, kind, usage=None):
    values = {"status": status, **assist_usage.measured_fields(model, kind, usage)}
    await db.execute(update(AssistRun).where(AssistRun.id == run_id).values(**values))
    await db.commit()


@router.get(ATTACHMENT, response_model=MediaAvailability)
async def get_availability(
    workspace_id: UUID, conversation_id: UUID, message_id: UUID, attachment_index: AttachmentIndex,
    response: Response, db: DB, member: Member,
):
    media = await _attachment(db, workspace_id, conversation_id, message_id, attachment_index, member.id)
    response.headers["Cache-Control"] = "no-store"
    return MediaAvailability(
        kind=media.format.kind, available=bool(await _policy_model(db, workspace_id, media)),
        max_bytes=media.format.max_bytes,
    )


@router.post(ATTACHMENT, response_model=MediaAnalysis)
async def analyze_attachment(
    workspace_id: UUID, conversation_id: UUID, message_id: UUID, attachment_index: AttachmentIndex,
    body: MediaConfirmation, response: Response, db: DB, member: Member,
):
    actor_id = member.id
    media = await _attachment(db, workspace_id, conversation_id, message_id, attachment_index, actor_id)
    if not body.confirm_unredacted_upload:
        raise HTTPException(422, "Confirme o envio do anexo original à OpenAI.")
    run_id, model = await _reserve(db, workspace_id, conversation_id, actor_id, media)
    try:
        data = await assist_media.read_object(media)
        await _check_current_access(db, workspace_id, conversation_id, message_id, attachment_index, actor_id, media, model)
        # Release the connection during the provider call.
        await db.commit()
        analysis, usage = await assist_media.analyze(model, media.format, data)
    except HTTPException:
        await _finish(db, run_id, "failed", model, media.format.kind)
        raise
    await _finish(db, run_id, "completed", model, media.format.kind, usage)
    await _check_current_access(db, workspace_id, conversation_id, message_id, attachment_index, actor_id, media, model)
    response.headers["Cache-Control"] = "no-store"
    return MediaAnalysis(id=run_id, kind=media.format.kind, model=model, text=analysis)
