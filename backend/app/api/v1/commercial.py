"""Sales Kanban and internal demands linked to authorized conversations."""

from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import AwareDatetime
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.channel import ChannelAccount
from app.models.commercial import Demand, GroupTask, Lead, LeadStage
from app.models.contact import Contact
from app.models.conversation import Conversation, ConversationEvent, ConversationParticipant
from app.models.enums import ConvEventType
from app.models.workspace import User, UserWorkspaceMembership
from app.schemas.commercial import (
    ConversationDemandOut,
    DemandCreate,
    DemandOut,
    DemandStatus,
    DemandUpdate,
    GroupTaskCreate,
    GroupTaskOut,
    GroupTaskUpdate,
    KeyedDemandCreate,
    LeadBoardColumn,
    LeadConversionOut,
    LeadCreate,
    LeadHistoryOut,
    LeadOut,
    LeadOutcome,
    LeadStageCreate,
    LeadStageOut,
    LeadStageUpdate,
    LeadUpdate,
)
from app.services.conversation_service import get_visible_conversation_or_404
from app.services.group_tasks import group_message_participant, group_tasks_available


class _CommercialRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                fields = list(dict.fromkeys(".".join(map(str, error["loc"])) for error in exc.errors()))
                raise HTTPException(422, {"mensagem": "Dados inválidos.", "campos": fields}) from exc
            except StarletteHTTPException as exc:
                if exc.detail in ("Not authenticated", "Invalid or expired token"):
                    raise HTTPException(exc.status_code, "Autenticação inválida ou expirada.", headers=exc.headers) from exc
                raise

        return handle


router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["commercial"], route_class=_CommercialRoute)
DB = Annotated[AsyncSession, Depends(get_db)]


async def _member(
    workspace_id: UUID, db: DB, user: Annotated[User, Depends(get_current_user)],
) -> UserWorkspaceMembership:
    membership = await db.scalar(select(UserWorkspaceMembership).where(
        UserWorkspaceMembership.workspace_id == workspace_id,
        UserWorkspaceMembership.user_id == user.id,
    ))
    if membership is None:
        raise HTTPException(403, "Você não tem acesso a este espaço de trabalho.")
    return membership


Member = Annotated[UserWorkspaceMembership, Depends(_member)]


def _stage_manager(member: Member):
    if member.role not in {"admin", "supervisor"}:
        raise HTTPException(403, "A configuração das etapas exige perfil de administrador ou supervisor.")


StageManager = Annotated[None, Depends(_stage_manager)]


def _can_view_conversation(user_id: UUID):
    participating = select(ConversationParticipant.id).where(
        ConversationParticipant.workspace_id == Conversation.workspace_id,
        ConversationParticipant.conversation_id == Conversation.id,
        ConversationParticipant.user_id == user_id,
    ).correlate(Conversation).exists()
    return or_(Conversation.is_private.is_(False), Conversation.assignee_id == user_id, participating)


def _verified_contact(statement):
    return statement.join(Contact, and_(
        Contact.id == Conversation.contact_id,
        Contact.workspace_id == Conversation.workspace_id,
    ))


async def _commercial_conversation(db, workspace_id, conversation_id, user_id, *, lock=False):
    statement = _verified_contact(select(Conversation, Contact)).where(
        Conversation.workspace_id == workspace_id,
        Conversation.id == conversation_id,
        _can_view_conversation(user_id),
    )
    if lock:
        statement = statement.with_for_update(of=Conversation)
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        raise HTTPException(404, "Conversa não encontrada.")
    return row


def _scoped_records(statement, model, workspace_id, user_id):
    statement = statement.select_from(model).join(Conversation, and_(
        Conversation.id == model.conversation_id,
        Conversation.workspace_id == model.workspace_id,
    ))
    return _verified_contact(statement).where(
        model.workspace_id == workspace_id, _can_view_conversation(user_id),
    )


def _records(model, workspace_id, user_id):
    return _scoped_records(select(model, Conversation, Contact), model, workspace_id, user_id)


async def _find_record(db, model, workspace_id, user_id, condition, *, for_update=False):
    statement = _records(model, workspace_id, user_id).where(condition)
    if for_update:
        statement = statement.with_for_update(of=(Conversation, model))
    return (await db.execute(statement)).one_or_none()


def _require_record(row, model):
    if row is None:
        detail = "Lead não encontrado." if model is Lead else "Demanda não encontrada."
        raise HTTPException(404, detail)
    return row


def _record_out(schema, record, contact):
    return schema.model_validate({**vars(record), "contact_id": contact.id, "contact_name": contact.name})


async def _validate_owner(db, conversation, owner_id):
    if owner_id is None:
        return
    membership = await db.scalar(select(UserWorkspaceMembership.id).where(
        UserWorkspaceMembership.workspace_id == conversation.workspace_id,
        UserWorkspaceMembership.user_id == owner_id,
    ).with_for_update(read=True, key_share=True))
    if membership is None:
        raise HTTPException(422, "O responsável deve pertencer a este espaço de trabalho.")
    if conversation.is_private:
        can_view = await db.scalar(select(Conversation.id).where(
            Conversation.id == conversation.id, _can_view_conversation(owner_id),
        ))
        if can_view is None:
            raise HTTPException(422, "O responsável deve ter acesso à conversa privada.")


async def _available_stage(db, workspace_id, stage_id):
    statement = select(LeadStage.id).where(
        LeadStage.workspace_id == workspace_id, LeadStage.active.is_(True),
    ).with_for_update(read=True)
    if stage_id is None:
        statement = statement.order_by(LeadStage.position, LeadStage.name, LeadStage.id).limit(1)
    else:
        statement = statement.where(LeadStage.id == stage_id)
    active_stage_id = await db.scalar(statement)
    if active_stage_id is None:
        if stage_id is None:
            raise HTTPException(409, "Configure uma etapa comercial ativa antes de criar o lead.")
        raise HTTPException(422, "Selecione uma etapa comercial ativa deste espaço de trabalho.")
    return active_stage_id


def _reject_nulls(values, *fields):
    if any(field in values and values[field] is None for field in fields):
        raise HTTPException(422, "Os campos obrigatórios não podem ser nulos.")


async def _save_record(db, record, values):
    for field, value in values.items():
        setattr(record, field, value)
    await db.flush()
    await db.refresh(record)


async def _save_stage(db, stage, values):
    try:
        await _save_record(db, stage, values)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(409, "Já existe uma etapa com esse nome neste espaço de trabalho.") from exc


async def _lead_state(db, lead):
    name = await db.scalar(select(LeadStage.name).where(
        LeadStage.workspace_id == lead.workspace_id, LeadStage.id == lead.stage_id,
    ))
    return {"stage_id": str(lead.stage_id), "stage_name": name or "Etapa sem nome", "outcome": lead.outcome}


def _record_lead_transition(db, lead, actor_id, previous, current):
    db.add(ConversationEvent(
        workspace_id=lead.workspace_id, conversation_id=lead.conversation_id,
        type=ConvEventType.lead_state_changed, actor_id=actor_id, actor_type="agent",
        payload={"lead_id": str(lead.id), "previous": previous, "current": current},
    ))


def _verified_attribution(conversation):
    referral = (conversation.channel_meta or {}).get("meta_referral")
    if not isinstance(referral, dict):
        return None
    kind, source_id = referral.get("source"), referral.get("source_id")
    if kind not in ("ad", "post") or not isinstance(source_id, str) or not source_id.isascii() or not source_id.isdecimal() or len(source_id) > 64:
        return None
    return {"kind": kind, "source_id": source_id}


@router.get("/lead-stages", response_model=list[LeadStageOut])
async def list_lead_stages(workspace_id: UUID, db: DB, member: Member, active: bool | None = None):
    statement = select(LeadStage).where(LeadStage.workspace_id == workspace_id)
    if active is not None:
        statement = statement.where(LeadStage.active.is_(active))
    return (await db.scalars(statement.order_by(LeadStage.position, LeadStage.name, LeadStage.id))).all()


@router.post("/lead-stages", response_model=LeadStageOut, status_code=201)
async def create_lead_stage(workspace_id: UUID, body: LeadStageCreate, db: DB, manager: StageManager):
    stage = LeadStage(workspace_id=workspace_id, **body.model_dump())
    db.add(stage)
    await _save_stage(db, stage, {})
    return stage


@router.patch("/lead-stages/{stage_id}", response_model=LeadStageOut)
async def update_lead_stage(workspace_id: UUID, stage_id: UUID, body: LeadStageUpdate, db: DB, manager: StageManager):
    stage = await db.scalar(select(LeadStage).where(
        LeadStage.workspace_id == workspace_id, LeadStage.id == stage_id,
    ).with_for_update())
    if stage is None:
        raise HTTPException(404, "Etapa comercial não encontrada.")
    values = body.model_dump(exclude_unset=True)
    _reject_nulls(values, "name", "position", "active")
    await _save_stage(db, stage, values)
    return stage


LeadSearch = Annotated[str | None, Query(max_length=100)]
LEAD_ORDER = (Lead.updated_at.desc(), Lead.id)


def _filter_leads(statement, outcome, query):
    if outcome is not None:
        statement = statement.where(Lead.outcome == outcome)
    if query and (name := query.strip()):
        statement = statement.where(Contact.name.icontains(name, autoescape=True))
    return statement


@router.get("/leads", response_model=list[LeadOut])
async def list_leads(
    workspace_id: UUID,
    db: DB,
    member: Member,
    stage_id: UUID | None = None,
    outcome: LeadOutcome | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: LeadSearch = None,
    cursor_updated_at: AwareDatetime | None = None,
    cursor_id: UUID | None = None,
):
    statement = _filter_leads(_records(Lead, workspace_id, member.user_id), outcome, q)
    if stage_id is not None:
        statement = statement.where(Lead.stage_id == stage_id)
    if (cursor_updated_at is None) != (cursor_id is None) or (cursor_id is not None and offset):
        raise HTTPException(422, "Informe a data e o ID do cursor sem deslocamento.")
    if cursor_id is not None:
        statement = statement.where(or_(
            Lead.updated_at < cursor_updated_at,
            and_(Lead.updated_at == cursor_updated_at, Lead.id > cursor_id),
        ))
    rows = await db.execute(statement.order_by(*LEAD_ORDER).limit(limit).offset(offset))
    return [_record_out(LeadOut, lead, contact) for lead, _, contact in rows]


@router.get("/leads/board", response_model=list[LeadBoardColumn])
async def lead_board(
    workspace_id: UUID,
    db: DB,
    member: Member,
    outcome: LeadOutcome | None = None,
    q: LeadSearch = None,
    limit: int = Query(20, ge=1, le=50),
):
    """Compute totals and the first cards of each stage in one database snapshot."""
    window = {"partition_by": Lead.stage_id}
    statement = select(
        Lead.id.label("lead_id"), Lead.stage_id,
        Contact.id.label("contact_id"), Contact.name.label("contact_name"),
        func.count().over(**window).label("lead_count"),
        func.sum(Lead.interest_value_cents).over(**window).label("total_cents"),
        func.row_number().over(**window, order_by=LEAD_ORDER).label("position"),
    )
    ranked = _filter_leads(_scoped_records(statement, Lead, workspace_id, member.user_id), outcome, q).subquery()
    rows = await db.execute(
        select(Lead, ranked).join(ranked, ranked.c.lead_id == Lead.id)
        .where(ranked.c.position <= limit).order_by(ranked.c.stage_id, ranked.c.position)
    )
    columns: dict[UUID, LeadBoardColumn] = {}
    for lead, _, stage_id, contact_id, contact_name, count, total, _ in rows:
        if stage_id not in columns:
            columns[stage_id] = LeadBoardColumn(stage_id=stage_id, count=count, total_cents=str(int(total or 0)))
        columns[stage_id].leads.append(LeadOut.model_validate({
            **vars(lead), "contact_id": contact_id, "contact_name": contact_name,
        }))
    return list(columns.values())


@router.get("/leads/conversion", response_model=LeadConversionOut)
async def lead_conversion(
    workspace_id: UUID,
    db: DB,
    member: Member,
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
):
    """Count visible current outcomes, with an inclusive start and exclusive end."""
    if start is not None and end is not None and start >= end:
        raise HTTPException(422, "O início do período deve ser anterior ao fim.")
    won_count = func.count().filter(Lead.outcome == "won")
    lost_count = func.count().filter(Lead.outcome == "lost")
    statement = _scoped_records(select(won_count, lost_count), Lead, workspace_id, member.user_id).where(Lead.outcome_at.is_not(None))
    if start is not None:
        statement = statement.where(Lead.outcome_at >= start)
    if end is not None:
        statement = statement.where(Lead.outcome_at < end)
    won, lost = (await db.execute(statement)).one()
    closed = won + lost
    stage_id = Lead.outcome_context["stage_id"].as_string()
    stage_name = func.max(Lead.outcome_context["stage_name"].as_string())
    stage_rows = (await db.execute(statement.with_only_columns(
        stage_id, stage_name, won_count, lost_count, maintain_column_froms=True,
    ).group_by(stage_id).order_by(func.count().desc(), stage_id).limit(30))).all()
    source_id = Lead.outcome_context["attribution"]["source_id"].as_string()
    source_kind = Lead.outcome_context["attribution"]["kind"].as_string()
    source_rows = (await db.execute(statement.with_only_columns(
        source_id, source_kind, won_count, lost_count, maintain_column_froms=True,
    ).where(source_id.is_not(None)).group_by(source_kind, source_id).order_by(func.count().desc(), source_kind, source_id).limit(30))).all()
    labels = {"ad": "Anúncio", "post": "Publicação"}
    return LeadConversionOut(
        won=won, lost=lost, closed=closed, conversion_rate=won / closed if closed else None,
        by_stage=[{"id": uid, "label": name or "Etapa de fechamento desconhecida", "won": a, "lost": b}
                  for uid, name, a, b in stage_rows],
        by_attribution=[{"id": f"{kind}:{uid}", "label": f"{labels.get(kind, 'Origem Meta')} {uid}", "won": a, "lost": b}
                        for uid, kind, a, b in source_rows],
    )


@router.get("/leads/{lead_id}", response_model=LeadOut)
async def get_lead(workspace_id: UUID, lead_id: UUID, db: DB, member: Member):
    row = await _find_record(db, Lead, workspace_id, member.user_id, Lead.id == lead_id)
    lead, _, contact = _require_record(row, Lead)
    return _record_out(LeadOut, lead, contact)


@router.get("/leads/{lead_id}/history", response_model=list[LeadHistoryOut])
async def lead_history(workspace_id: UUID, lead_id: UUID, db: DB, member: Member,
                       offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    row = await _find_record(db, Lead, workspace_id, member.user_id, Lead.id == lead_id)
    lead, _, _ = _require_record(row, Lead)
    events = ConversationEvent
    rows = await db.execute(select(events, User.name).outerjoin(User, User.id == events.actor_id).where(
        events.workspace_id == workspace_id, events.conversation_id == lead.conversation_id,
        events.type == ConvEventType.lead_state_changed, events.payload["lead_id"].as_string() == str(lead_id),
    ).order_by(events.created_at.desc(), events.id.desc()).offset(offset).limit(limit))
    return [{"id": event.id, "created_at": event.created_at, "actor_name": name,
             "previous": event.payload.get("previous"), "current": event.payload["current"]}
            for event, name in rows]


@router.get("/conversations/{conversation_id}/lead", response_model=LeadOut)
async def get_conversation_lead(workspace_id: UUID, conversation_id: UUID, db: DB, member: Member):
    row = await _find_record(db, Lead, workspace_id, member.user_id, Lead.conversation_id == conversation_id)
    lead, _, contact = _require_record(row, Lead)
    return _record_out(LeadOut, lead, contact)


@router.post("/conversations/{conversation_id}/lead", response_model=LeadOut, status_code=201,
             responses={200: {"model": LeadOut, "description": "Lead existente"}})
async def create_lead(workspace_id: UUID, conversation_id: UUID, body: LeadCreate, response: Response, db: DB, member: Member):
    user_id = member.user_id
    conversation, contact = await _commercial_conversation(db, workspace_id, conversation_id, user_id, lock=True)
    existing = await db.scalar(select(Lead).where(Lead.workspace_id == workspace_id, Lead.conversation_id == conversation_id))
    if existing is not None:
        response.status_code = 200
        return _record_out(LeadOut, existing, contact)
    values = body.model_dump()
    values["stage_id"] = await _available_stage(db, workspace_id, body.stage_id)
    referral = (conversation.channel_meta or {}).get("meta_referral")
    if "source" not in body.model_fields_set and isinstance(referral, dict):
        source_types = {"ad": "Anúncio do WhatsApp", "post": "Publicação da Meta"}
        source = source_types.get(referral.get("source"))
        if source:
            values["source"] = source
    await _validate_owner(db, conversation, body.owner_id)
    lead = Lead(workspace_id=workspace_id, conversation_id=conversation.id, created_by_id=user_id, **values)
    db.add(lead)
    await _save_record(db, lead, {})
    _record_lead_transition(db, lead, user_id, None, await _lead_state(db, lead))
    return _record_out(LeadOut, lead, contact)


@router.patch("/leads/{lead_id}", response_model=LeadOut)
async def update_lead(workspace_id: UUID, lead_id: UUID, body: LeadUpdate, db: DB, member: Member):
    row = await _find_record(db, Lead, workspace_id, member.user_id, Lead.id == lead_id, for_update=True)
    lead, conversation, contact = _require_record(row, Lead)
    values = body.model_dump(exclude_unset=True)
    _reject_nulls(values, "stage_id", "source", "outcome")
    if "stage_id" in values and values["stage_id"] != lead.stage_id:
        await _available_stage(db, workspace_id, values["stage_id"])
    if "owner_id" in values:
        await _validate_owner(db, conversation, values["owner_id"])
    outcome = values.get("outcome", lead.outcome)
    if outcome == "lost":
        if not values.get("loss_reason", lead.loss_reason):
            raise HTTPException(422, "Informe o motivo da perda do lead.")
    else:
        if values.get("loss_reason") is not None:
            raise HTTPException(422, "O motivo da perda só pode ser informado para um lead perdido.")
        if lead.loss_reason is not None:
            values["loss_reason"] = None
    changed_outcome = outcome != lead.outcome
    changed_stage = values.get("stage_id", lead.stage_id) != lead.stage_id
    previous = await _lead_state(db, lead) if changed_stage or changed_outcome else None
    if changed_outcome:
        values["outcome_at"] = None if outcome == "open" else datetime.now(timezone.utc)
    await _save_record(db, lead, values)
    if previous:
        current = await _lead_state(db, lead)
        _record_lead_transition(db, lead, member.user_id, previous, current)
        if changed_outcome:
            lead.outcome_context = None if outcome == "open" else {
                "stage_id": current["stage_id"], "stage_name": current["stage_name"],
                "source": lead.source, "attribution": _verified_attribution(conversation),
            }
    return _record_out(LeadOut, lead, contact)


@router.get("/demands", response_model=list[DemandOut])
async def list_demands(
    workspace_id: UUID,
    db: DB,
    member: Member,
    status: DemandStatus | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    statement = _records(Demand, workspace_id, member.user_id)
    if status is not None:
        statement = statement.where(Demand.status == status)
    rows = await db.execute(statement.order_by(Demand.updated_at.desc(), Demand.id).limit(limit).offset(offset))
    return [_record_out(DemandOut, demand, contact) for demand, _, contact in rows]


@router.get("/demands/{demand_id}", response_model=DemandOut)
async def get_demand(workspace_id: UUID, demand_id: UUID, db: DB, member: Member):
    row = await _find_record(db, Demand, workspace_id, member.user_id, Demand.id == demand_id)
    demand, _, contact = _require_record(row, Demand)
    return _record_out(DemandOut, demand, contact)


@router.get("/conversations/{conversation_id}/demand", response_model=DemandOut)
async def get_conversation_demand(workspace_id: UUID, conversation_id: UUID, db: DB, member: Member):
    row = await _find_record(
        db, Demand, workspace_id, member.user_id,
        and_(Demand.conversation_id == conversation_id, Demand.is_primary.is_(True)),
    )
    demand, _, contact = _require_record(row, Demand)
    return _record_out(DemandOut, demand, contact)


@router.post("/conversations/{conversation_id}/demand", response_model=DemandOut, status_code=201,
             responses={409: {"description": "Demanda principal existente"}})
async def create_demand(
    workspace_id: UUID, conversation_id: UUID, body: DemandCreate, db: DB, member: Member,
):
    user_id = member.user_id
    conversation, contact = await _commercial_conversation(db, workspace_id, conversation_id, user_id, lock=True)
    if await _primary_demand_exists(db, conversation):
        raise HTTPException(409, "Esta conversa já tem uma demanda principal.")
    demand = await _insert_demand(db, conversation, user_id, body.model_dump(), is_primary=True)
    return _record_out(DemandOut, demand, contact)


def _conversation_demands(conversation):
    return select(Demand).where(
        Demand.workspace_id == conversation.workspace_id, Demand.conversation_id == conversation.id,
    )


async def _primary_demand_exists(db, conversation):
    return await db.scalar(_conversation_demands(conversation).with_only_columns(Demand.id).where(
        Demand.is_primary.is_(True),
    )) is not None


async def _insert_demand(db, conversation, user_id, values, *, is_primary, request_fingerprint=None):
    await _validate_owner(db, conversation, values["owner_id"])
    demand = Demand(
        workspace_id=conversation.workspace_id, conversation_id=conversation.id, created_by_id=user_id,
        is_primary=is_primary, request_fingerprint=request_fingerprint, **values,
    )
    db.add(demand)
    await _save_record(db, demand, {})
    return demand


@router.get("/conversations/{conversation_id}/demands", response_model=list[ConversationDemandOut])
async def list_conversation_demands(workspace_id: UUID, conversation_id: UUID, db: DB, member: Member):
    conversation, contact = await _commercial_conversation(db, workspace_id, conversation_id, member.user_id)
    demands = await db.scalars(_conversation_demands(conversation).order_by(
        Demand.is_primary.desc(), Demand.created_at, Demand.id,
    ))
    return [_record_out(ConversationDemandOut, demand, contact) for demand in demands]


@router.post("/conversations/{conversation_id}/demands", response_model=ConversationDemandOut, status_code=201,
             responses={200: {"model": ConversationDemandOut, "description": "Repetição da criação idempotente"},
                        409: {"description": "Chave de idempotência já utilizada"}})
async def create_conversation_demand(
    workspace_id: UUID, conversation_id: UUID, body: KeyedDemandCreate, response: Response, db: DB, member: Member,
):
    user_id = member.user_id
    conversation, contact = await _commercial_conversation(db, workspace_id, conversation_id, user_id, lock=True)
    if body.due_at is not None:
        body.due_at = body.due_at.astimezone(timezone.utc)
    fingerprint = sha256(body.model_dump_json(exclude={"idempotency_key"}).encode()).hexdigest()
    existing = await db.scalar(_conversation_demands(conversation).where(Demand.idempotency_key == body.idempotency_key))
    if existing is not None:
        if existing.request_fingerprint != fingerprint or existing.created_by_id != user_id:
            raise HTTPException(409, "Esta chave de idempotência já foi usada.")
        response.status_code = 200
        return _record_out(ConversationDemandOut, existing, contact)
    demand = await _insert_demand(
        db, conversation, user_id, body.model_dump(),
        is_primary=not await _primary_demand_exists(db, conversation), request_fingerprint=fingerprint,
    )
    return _record_out(ConversationDemandOut, demand, contact)


@router.patch("/demands/{demand_id}", response_model=DemandOut)
async def update_demand(workspace_id: UUID, demand_id: UUID, body: DemandUpdate, db: DB, member: Member):
    row = await _find_record(db, Demand, workspace_id, member.user_id, Demand.id == demand_id, for_update=True)
    return await _update_demand(db, body, row, DemandOut)


@router.patch("/conversations/{conversation_id}/demands/{demand_id}", response_model=ConversationDemandOut)
async def update_conversation_demand(
    workspace_id: UUID, conversation_id: UUID, demand_id: UUID, body: DemandUpdate, db: DB, member: Member,
):
    row = await _find_record(
        db, Demand, workspace_id, member.user_id,
        and_(Demand.conversation_id == conversation_id, Demand.id == demand_id), for_update=True,
    )
    return await _update_demand(db, body, row, ConversationDemandOut)


async def _update_demand(db, body, row, schema):
    demand, conversation, contact = _require_record(row, Demand)
    values = body.model_dump(exclude_unset=True)
    _reject_nulls(values, "title", "status")
    if "owner_id" in values:
        await _validate_owner(db, conversation, values["owner_id"])
    await _save_record(db, demand, values)
    return _record_out(schema, demand, contact)


async def _group_conversation(db, workspace_id, conversation_id, user_id, *, lock=False):
    conversation = await get_visible_conversation_or_404(db, workspace_id, conversation_id, user_id, lock=lock)
    channel = await db.get(ChannelAccount, conversation.channel_account_id)
    if not group_tasks_available(conversation, channel):
        raise HTTPException(404, "Tarefas de grupo indisponíveis para esta conversa.")
    return conversation


async def _validate_group_demand(db, conversation, demand_id):
    if demand_id is None:
        return
    match = await db.scalar(select(Demand.id).where(
        Demand.id == demand_id,
        Demand.workspace_id == conversation.workspace_id,
        Demand.conversation_id == conversation.id,
    ).with_for_update(read=True, key_share=True))
    if match is None:
        raise HTTPException(422, "Selecione uma demanda vinculada a esta conversa.")


def _group_tasks(workspace_id, conversation_id):
    return select(GroupTask).where(
        GroupTask.workspace_id == workspace_id, GroupTask.conversation_id == conversation_id,
    )


def _record_group_task_event(db, task, actor_id, previous_status, previous_demand_id):
    db.add(ConversationEvent(
        workspace_id=task.workspace_id, conversation_id=task.conversation_id,
        type=ConvEventType.group_task_changed, actor_id=actor_id, actor_type="agent",
        payload={
            "task_id": str(task.id),
            "source_message_id": str(task.source_message_id),
            "previous_status": previous_status,
            "status": task.status,
            "previous_demand_id": str(previous_demand_id) if previous_demand_id else None,
            "demand_id": str(task.demand_id) if task.demand_id else None,
        },
    ))


@router.get("/conversations/{conversation_id}/group-tasks", response_model=list[GroupTaskOut])
async def list_group_tasks(
    workspace_id: UUID, conversation_id: UUID, db: DB, member: Member,
    before_at: AwareDatetime | None = None, before_id: UUID | None = None,
    limit: int = Query(25, ge=1, le=100),
    demand_id: UUID | None = None,
):
    await _group_conversation(db, workspace_id, conversation_id, member.user_id)
    if (before_at is None) != (before_id is None):
        raise HTTPException(422, "Informe a data e a identificação da última tarefa para continuar.")
    statement = _group_tasks(workspace_id, conversation_id)
    if demand_id is not None:
        statement = statement.where(GroupTask.demand_id == demand_id)
    if before_at is not None and before_id is not None:
        statement = statement.where(or_(
            GroupTask.created_at < before_at,
            and_(GroupTask.created_at == before_at, GroupTask.id > before_id),
        ))
    return (await db.scalars(statement.order_by(GroupTask.created_at.desc(), GroupTask.id).limit(limit))).all()


@router.post("/conversations/{conversation_id}/group-tasks", response_model=GroupTaskOut, status_code=201)
async def create_group_task(
    workspace_id: UUID, conversation_id: UUID, body: GroupTaskCreate, response: Response, db: DB, member: Member,
):
    user_id = member.user_id
    conversation = await _group_conversation(db, workspace_id, conversation_id, user_id, lock=True)
    fingerprint = sha256(body.model_dump_json(exclude={"request_id"}).encode()).hexdigest()
    existing = await db.scalar(_group_tasks(workspace_id, conversation_id).where(GroupTask.request_id == body.request_id))
    if existing is not None:
        if existing.request_fingerprint != fingerprint or existing.created_by_id != user_id:
            raise HTTPException(409, "Esta referência de criação já foi usada.")
        response.status_code = 200
        return existing

    participant, name = await group_message_participant(db, conversation, body.source_message_id)
    await _validate_owner(db, conversation, body.owner_id)
    await _validate_group_demand(db, conversation, body.demand_id)
    task = GroupTask(
        workspace_id=workspace_id, conversation_id=conversation_id,
        participant_id=participant, participant_name=name, request_fingerprint=fingerprint,
        created_by_id=user_id, updated_by_id=user_id, **body.model_dump(),
    )
    db.add(task)
    await _save_record(db, task, {})
    _record_group_task_event(db, task, user_id, None, None)
    return task


@router.patch("/conversations/{conversation_id}/group-tasks/{task_id}", response_model=GroupTaskOut)
async def update_group_task(
    workspace_id: UUID, conversation_id: UUID, task_id: UUID, body: GroupTaskUpdate, db: DB, member: Member,
):
    conversation = await _group_conversation(db, workspace_id, conversation_id, member.user_id, lock=True)
    task = await db.scalar(_group_tasks(workspace_id, conversation_id).where(GroupTask.id == task_id).with_for_update())
    if task is None:
        raise HTTPException(404, "Tarefa não encontrada.")
    values = body.model_dump(exclude_unset=True)
    if task.participant_id is None and "title" in values:
        raise HTTPException(409, "O título desta tarefa foi anonimizado.")
    _reject_nulls(values, "title", "status")
    if "owner_id" in values:
        await _validate_owner(db, conversation, values["owner_id"])
    if "demand_id" in values:
        await _validate_group_demand(db, conversation, values["demand_id"])
    if any(getattr(task, key) != value for key, value in values.items()):
        previous_status, previous_demand_id = task.status, task.demand_id
        await _save_record(db, task, {**values, "updated_by_id": member.user_id})
        _record_group_task_event(db, task, member.user_id, previous_status, previous_demand_id)
    return task
