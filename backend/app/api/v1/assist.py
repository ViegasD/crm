"""Approval, draft assistance and usage for the CRM inbox."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_roles, require_workspace_member
from app.models.assist import AssistRun, AssistSettings, KnowledgeEntry
from app.models.contact import Contact
from app.models.conversation import Message
from app.models.enums import MessageType, SenderType
from app.models.privacy import PrivacySubject
from app.models.workspace import User
from app.services import assist, assist_usage
from app.services.conversation_service import get_visible_conversation_or_404


router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["assist"])
Member = Annotated[User, Depends(require_workspace_member)]
Manager = Annotated[User, Depends(require_roles("admin", "supervisor"))]
DB = Annotated[AsyncSession, Depends(get_db)]


class AssistPolicy(BaseModel):
    enabled: bool
    model: str


class Article(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    approved: bool = False


class Draft(BaseModel):
    kind: Literal["reply", "summary"]


class Feedback(BaseModel):
    feedback: Literal["used", "dismissed"]


def policy_payload(policy):
    choices = assist.models()
    model = assist.effective_model(policy.model) if policy else (choices[0] if choices else "")
    return {
        "enabled": bool(policy and policy.enabled), "model": model,
        "models": choices, "available": bool(policy and policy.enabled and model in choices),
    }


@router.get("/assist")
async def get_settings(workspace_id: UUID, db: DB, member: Member):
    return policy_payload(await db.get(AssistSettings, workspace_id))


@router.put("/assist")
async def save_settings(workspace_id: UUID, body: AssistPolicy, db: DB, manager: Manager):
    model = assist.effective_model(body.model)
    if body.enabled and model not in assist.models():
        raise HTTPException(422, "Selecione um dos modelos configurados no servidor.")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                     {"scope": f"assist-policy:{workspace_id}"})
    row = await db.get(AssistSettings, workspace_id)
    if row is None:
        row = AssistSettings(workspace_id=workspace_id)
        db.add(row)
    row.enabled, row.model = body.enabled, model if body.enabled else ""
    await db.flush()
    return policy_payload(row)


def article_payload(row):
    return {"id": row.id, "title": row.title, "content": row.content, "approved": row.approved, "updated_at": row.updated_at}


@router.get("/assist/knowledge")
async def list_knowledge(workspace_id: UUID, db: DB, manager: Manager):
    rows = await db.scalars(select(KnowledgeEntry).where(
        KnowledgeEntry.workspace_id == workspace_id,
    ).order_by(KnowledgeEntry.updated_at.desc()).limit(250))
    return [article_payload(row) for row in rows]


@router.post("/assist/knowledge", status_code=201)
async def add_knowledge(workspace_id: UUID, body: Article, db: DB, manager: Manager):
    row = KnowledgeEntry(workspace_id=workspace_id, **body.model_dump(), approved_by=manager.id if body.approved else None)
    db.add(row)
    await db.flush()
    return article_payload(row)


@router.put("/assist/knowledge/{entry_id}")
async def update_knowledge(workspace_id: UUID, entry_id: UUID, body: Article, db: DB, manager: Manager):
    row = await db.scalar(select(KnowledgeEntry).where(
        KnowledgeEntry.workspace_id == workspace_id, KnowledgeEntry.id == entry_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Artigo não encontrado.")
    for key, value in body.model_dump().items():
        setattr(row, key, value)
    row.approved_by = manager.id if body.approved else None
    await db.flush()
    await db.refresh(row)
    return article_payload(row)


@router.get("/assist/usage")
async def get_usage(workspace_id: UUID, db: DB, manager: Manager,
                    days: Annotated[int, Query(ge=1, le=90)] = 30):
    return await assist_usage.rollup(db, workspace_id, datetime.now(timezone.utc) - timedelta(days=days))


@router.post("/conversations/{conversation_id}/assist/draft")
async def generate_draft(workspace_id: UUID, conversation_id: UUID, body: Draft, db: DB, member: Member):
    conversation = await get_visible_conversation_or_404(db, workspace_id, conversation_id, member.id)
    if (conversation.channel_meta or {}).get("is_group"):
        raise HTTPException(409, "O assistente está disponível para conversas individuais.")
    policy = await db.get(AssistSettings, workspace_id)
    selected_policy = policy_payload(policy)
    if not selected_policy["available"]:
        raise HTTPException(409, "O assistente precisa ser habilitado nas configurações da empresa.")
    contact = await db.get(Contact, conversation.contact_id)
    if not contact or contact.workspace_id != workspace_id:
        raise HTTPException(409, "Não foi possível confirmar o contato da conversa.")
    privacy = await db.get(PrivacySubject, (workspace_id, contact.id))
    if privacy and (privacy.consent == "withdrawn" or privacy.anonymized_at):
        raise HTTPException(409, "O uso do assistente está suspenso para este contato.")
    messages = (await db.scalars(select(Message).where(
        Message.workspace_id == workspace_id, Message.conversation_id == conversation_id,
        Message.type == MessageType.text, Message.sender_type.in_((SenderType.agent, SenderType.contact)),
        Message.content.is_not(None),
    ).order_by(Message.created_at.desc(), Message.id.desc()).limit(12))).all()
    context = [{
        "role": "contact" if item.sender_type == SenderType.contact else "staff",
        "text": assist.redact(item.content[:850], (contact.name, member.name)),
    } for item in reversed(messages)]
    if not any(item["role"] == "contact" for item in context):
        raise HTTPException(422, "A conversa ainda não tem uma mensagem de texto do contato.")
    knowledge = (await db.scalars(select(KnowledgeEntry).where(
        KnowledgeEntry.workspace_id == workspace_id, KnowledgeEntry.approved.is_(True),
    ).order_by(KnowledgeEntry.updated_at.desc()).limit(250))).all()
    search = assist.terms(" ".join(row["text"] for row in context[-5:]))
    matches = sorted(((len(search & assist.terms(f"{article.title} {article.content}")), article) for article in knowledge),
                     key=lambda match: match[0], reverse=True)
    selected = [article for score, article in matches[:4] if score]
    sources = {str(row.id): row.title for row in selected}
    articles = [{"id": str(row.id), "title": assist.redact(row.title),
                 "text": assist.redact(row.content[:1800])} for row in selected]
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                     {"scope": f"assist-run:{workspace_id}"})
    recent = await db.scalar(select(func.count()).select_from(AssistRun).where(
        AssistRun.workspace_id == workspace_id, AssistRun.created_at > datetime.now(timezone.utc) - timedelta(minutes=1),
    ))
    if recent >= 12:
        raise HTTPException(429, "Há muitos pedidos recentes. Aguarde um minuto para gerar outro rascunho.")
    run = AssistRun(workspace_id=workspace_id, conversation_id=conversation_id, actor_id=member.id,
                    model=selected_policy["model"], kind=body.kind)
    db.add(run)
    await db.flush()
    await db.commit()
    try:
        result, references, usage = await assist.generate(run.model, body.kind, context, articles)
    except HTTPException:
        run.status = "failed"
        await db.commit()
        raise
    run.status = "completed"
    for field, value in assist_usage.measured_fields(run.model, run.kind, usage).items():
        setattr(run, field, value)
    await db.flush()
    ids = list(dict.fromkeys(ref for ref in references if isinstance(ref, str) and ref in sources))
    return {"id": run.id, "text": assist.redact(result, (contact.name, member.name)),
            "sources": [{"id": ref, "title": sources[ref]} for ref in ids], "model": run.model}


@router.post("/conversations/{conversation_id}/assist/{run_id}/feedback", status_code=204)
async def record_feedback(workspace_id: UUID, conversation_id: UUID, run_id: UUID, body: Feedback, db: DB, member: Member):
    await get_visible_conversation_or_404(db, workspace_id, conversation_id, member.id)
    run = await db.scalar(select(AssistRun).where(
        AssistRun.workspace_id == workspace_id, AssistRun.conversation_id == conversation_id,
        AssistRun.actor_id == member.id, AssistRun.id == run_id, AssistRun.status == "completed",
    ).with_for_update())
    if not run:
        raise HTTPException(404, "Rascunho não encontrado.")
    run.feedback = body.feedback
