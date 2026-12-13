"""Authenticated conversation context and appointment operations."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import re
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request, Response
from pydantic import (
    AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field,
    StrictBool, StrictInt, StringConstraints, ValidationError, field_validator, model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_roles, require_workspace_member
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.conversation import Conversation
from app.models.service_operations import ERP_SOURCE, ErpServiceLink, ServiceAppointment
from app.models.workspace import User, UserWorkspaceMembership
from app.services.conversation_service import conversation_visible_to
from app.services import service_booking
from app.services import service_operations as service


router = APIRouter(tags=["service-operations"])
conversation_router = APIRouter(
    prefix="/workspaces/{workspace_id}/conversations/{conversation_id}/service-operations",
)
DB = Annotated[AsyncSession, Depends(get_db)]
Actor = Annotated[User, Depends(get_current_user)]
WorkspaceActor = Annotated[User, Depends(require_workspace_member)]
CalendarManager = Annotated[User, Depends(require_roles("admin", "supervisor"))]
Admin = Annotated[User, Depends(require_roles("admin"))]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2_147_483_647)]


def _require_localized_string(value):
    if not isinstance(value, str) or len(value) > 40 or "T" not in value.upper():
        raise ValueError("Informe data e hora ISO 8601 com fuso horário.")
    return value


BookingTime = Annotated[AwareDatetime, BeforeValidator(_require_localized_string)]
CalendarTime = Annotated[BookingTime, Query()]


class PublishSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Label
    agent_id: UUID
    starts_at: BookingTime
    ends_at: BookingTime


SLOTS = "/workspaces/{workspace_id}/service-operations/booking-slots"


@router.get(SLOTS)
async def booking_slots(workspace_id: UUID, db: DB, actor: CalendarManager, response: Response, offset: Offset = 0):
    response.headers["Cache-Control"] = "private, no-store"
    return await service_booking.list_published(db, workspace_id, offset)


@router.post(SLOTS, status_code=201)
async def publish_slot(workspace_id: UUID, body: PublishSlot, db: DB, actor: CalendarManager):
    return await service_booking.publish(db, workspace_id, **body.model_dump())


@router.delete(SLOTS + "/{slot_id}", status_code=204)
async def withdraw_slot(workspace_id: UUID, slot_id: UUID, db: DB, actor: CalendarManager):
    await service_booking.withdraw(db, workspace_id, slot_id)
    return Response(status_code=204)


class CalendarAppointment(BaseModel):
    id: UUID
    conversation_id: UUID
    title: str
    agent_id: UUID
    agent_name: str | None
    starts_at: AwareDatetime
    ends_at: AwareDatetime


class AppointmentCalendar(BaseModel):
    items: list[CalendarAppointment]
    next_offset: int | None


@router.get("/workspaces/{workspace_id}/service-operations/calendar")
async def appointment_calendar(
    workspace_id: UUID, db: DB, actor: WorkspaceActor, response: Response,
    starts_at: CalendarTime, ends_at: CalendarTime, agent_id: UUID | None = None,
    limit: Limit = 50, offset: Offset = 0,
) -> AppointmentCalendar:
    try:
        start, end = starts_at.astimezone(timezone.utc), ends_at.astimezone(timezone.utc)
    except OverflowError as exc:
        raise HTTPException(422, "Período fora do intervalo permitido.") from exc
    if not timedelta(0) < end - start <= timedelta(days=93):
        raise HTTPException(422, "Informe um período de até 93 dias.")

    appointment = ServiceAppointment
    # Match resolve_scope's truthiness checks, including missing and null metadata.
    falsy_json = [JSONB.NULL, False, 0, "", [], {}]
    individual = [func.coalesce(Conversation.channel_meta[key].in_(falsy_json), True)
                  for key in ("is_group", "group_jid")]
    statement = (
        select(appointment.id, appointment.conversation_id, appointment.title, appointment.agent_id,
               User.name.label("agent_name"), appointment.starts_at, appointment.ends_at)
        .join(Conversation, (Conversation.id == appointment.conversation_id)
              & (Conversation.workspace_id == workspace_id) & (Conversation.contact_id == appointment.contact_id))
        .join(Contact, (Contact.id == Conversation.contact_id) & (Contact.workspace_id == workspace_id))
        .join(ChannelAccount, (ChannelAccount.id == Conversation.channel_account_id)
              & (ChannelAccount.workspace_id == workspace_id))
        .outerjoin(UserWorkspaceMembership, (UserWorkspaceMembership.user_id == appointment.agent_id)
                   & (UserWorkspaceMembership.workspace_id == workspace_id))
        .outerjoin(User, User.id == UserWorkspaceMembership.user_id)
        .where(appointment.workspace_id == workspace_id, conversation_visible_to(actor.id), *individual,
               appointment.cancelled_at.is_(None), appointment.starts_at < end, appointment.ends_at > start)
    )
    if agent_id is not None:
        statement = statement.where(appointment.agent_id == agent_id)
    rows = (await db.execute(statement.order_by(appointment.starts_at, appointment.id)
                             .limit(limit + 1).offset(offset))).mappings().all()
    response.headers["Cache-Control"] = "private, no-store"
    return AppointmentCalendar(
        items=[CalendarAppointment.model_validate(row) for row in rows[:limit]],
        next_offset=offset + limit if len(rows) > limit else None,
    )


class OperationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    publish_to_flow: StrictBool = False


ServiceStatusValue = Literal["unknown", "operational", "degraded", "unavailable"]
ExternalServiceRef = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,100}$")]


class ServiceStatusInput(OperationInput):
    service_name: Label
    status: ServiceStatusValue
    note: Note | None = None


class ErpLinkInput(OperationInput):
    service_name: Label
    external_ref: ExternalServiceRef
    rotate_token: StrictBool = False


class ErpObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_ref: ExternalServiceRef
    status: ServiceStatusValue
    observed_at: BookingTime


class AppointmentInput(OperationInput):
    title: Label
    agent_id: UUID
    starts_at: BookingTime
    ends_at: BookingTime


class AppointmentPatch(OperationInput):
    publish_to_flow: StrictBool | None = None
    revision: StrictInt = Field(ge=1, le=2_147_483_647)
    title: Label | None = None
    agent_id: UUID | None = None
    starts_at: BookingTime | None = None
    ends_at: BookingTime | None = None

    @field_validator("title", "agent_id", "starts_at", "ends_at")
    @classmethod
    def reject_null(cls, value):
        if value is None:
            raise ValueError("Omita os campos que não precisam ser alterados.")
        return value

    @model_validator(mode="after")
    def require_change(self):
        if self.model_fields_set == {"revision"}:
            raise ValueError("Informe pelo menos um campo para alterar.")
        return self


async def _read_scope(workspace_id: UUID, conversation_id: UUID, db: DB, actor: Actor) -> service.ConversationScope:
    return await service.resolve_scope(db, workspace_id, conversation_id, actor)


async def _write_scope(workspace_id: UUID, conversation_id: UUID, db: DB, actor: Actor) -> service.ConversationScope:
    return await service.resolve_scope(db, workspace_id, conversation_id, actor, lock=True)


ReadScope = Annotated[service.ConversationScope, Depends(_read_scope)]
WriteScope = Annotated[service.ConversationScope, Depends(_write_scope)]


@conversation_router.get("")
async def conversation_context(db: DB, scope: ReadScope):
    return await service.read_context(db, scope)


@conversation_router.put("/status")
async def put_service_status(body: ServiceStatusInput, db: DB, scope: WriteScope):
    return await service.save_service_status(db, scope, **body.model_dump())


@conversation_router.get("/appointments")
async def list_appointments(db: DB, scope: ReadScope, active_only: bool = True, limit: Limit = 50, offset: Offset = 0):
    return await service.list_appointments(db, scope, active_only=active_only, limit=limit, offset=offset)


@conversation_router.get("/appointments/{appointment_id}")
async def get_appointment(appointment_id: UUID, db: DB, scope: ReadScope):
    return await service.read_appointment(db, scope, appointment_id)


@conversation_router.post("/appointments", status_code=201)
async def post_appointment(body: AppointmentInput, db: DB, scope: WriteScope):
    return await service.create_appointment(db, scope, **body.model_dump())


@conversation_router.patch("/appointments/{appointment_id}")
async def patch_appointment(appointment_id: UUID, body: AppointmentPatch, db: DB, scope: WriteScope):
    return await service.update_appointment(db, scope, appointment_id, **body.model_dump())


@conversation_router.delete("/appointments/{appointment_id}")
async def delete_appointment(
    appointment_id: UUID, db: DB, scope: WriteScope, revision: Annotated[int, Query(ge=1, le=2_147_483_647)],
):
    return await service.cancel_appointment(db, scope, appointment_id, revision=revision)


@conversation_router.get("/history")
async def history(db: DB, scope: ReadScope, limit: Limit = 50, offset: Offset = 0):
    return await service.read_history(db, scope, limit=limit, offset=offset)


ERP_WEBHOOK = "/public/erp/{workspace_id}/conversations/{conversation_id}/service-status"


@conversation_router.put("/erp")
async def link_erp(body: ErpLinkInput, db: DB, actor: Admin, scope: ReadScope, response: Response):
    contact = await db.scalar(select(Contact.id).where(
        Contact.id == scope.contact_id, Contact.workspace_id == scope.workspace_id,
    ).with_for_update())
    if contact is None:
        raise HTTPException(409, "O contato deste atendimento mudou. Atualize a conversa.")
    confirmed = await service.resolve_scope(db, scope.workspace_id, scope.conversation_id, actor, lock=True)
    if confirmed.contact_id != scope.contact_id:
        raise HTTPException(409, "O contato deste atendimento mudou. Atualize a conversa.")
    conversation = await db.get(Conversation, scope.conversation_id)
    if not await service.eligible_flow_contact(db, conversation):
        raise HTTPException(409, "O vínculo com o ERP exige um atendimento individual elegível.")
    link = await db.get(ErpServiceLink, scope.conversation_id)
    if link is not None and link.workspace_id != scope.workspace_id:
        raise HTTPException(409, "O vínculo existente exige revisão.")
    token = None
    action = "erp_service_configured"
    if link is None:
        link = ErpServiceLink(**scope.record_keys())
        db.add(link)
        action = "erp_service_linked"
    key_changed = link.contact_id != scope.contact_id or link.external_ref != body.external_ref
    if key_changed:
        link.contact_id = scope.contact_id
        link.status = link.observed_at = None
    if key_changed or body.rotate_token:
        token = token_urlsafe(32)
        link.token_hash = sha256(token.encode()).hexdigest()
    link.service_name, link.external_ref = body.service_name, body.external_ref
    link.publish_to_flow = body.publish_to_flow
    service._record_event(db, scope, scope.conversation_id, action, {"publish_to_flow": link.publish_to_flow},
                          source=ERP_SOURCE)
    response.headers["Cache-Control"] = "private, no-store"
    return {"erp_service": service.erp_summary(link), "token": token,
            "path": "/api/v1" + ERP_WEBHOOK.format(**scope.record_keys())}


@conversation_router.delete("/erp", status_code=204)
async def unlink_erp(db: DB, actor: Admin, scope: WriteScope):
    link = await service.erp_link(db, scope)
    if link is not None:
        await db.delete(link)
        service._record_event(db, scope, scope.conversation_id, "erp_service_unlinked", {}, source=ERP_SOURCE)
    return Response(status_code=204)


@router.post(ERP_WEBHOOK, status_code=204)
async def receive_erp_status(
    workspace_id: UUID, conversation_id: UUID, request: Request, db: DB,
    authorization: Annotated[str, Header(max_length=80)] = "",
):
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization):
        raise HTTPException(403, "Evento sem autorização.")
    digest = sha256(authorization[7:].encode()).hexdigest()
    link = await db.get(ErpServiceLink, conversation_id)
    if link is None or link.workspace_id != workspace_id or not compare_digest(link.token_hash, digest):
        raise HTTPException(403, "Evento sem autorização.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise HTTPException(413, "Evento muito grande.")
        raw.extend(chunk)
    try:
        event = ErpObservation.model_validate_json(raw)
        observed_at = event.observed_at.astimezone(timezone.utc)
    except (ValidationError, OverflowError):
        raise HTTPException(422, "Informe o identificador, a situação e a data com fuso horário.") from None
    if observed_at > datetime.now(timezone.utc) + timedelta(minutes=1):
        raise HTTPException(422, "A data da observação está no futuro.")
    bound_contact = link.contact_id
    contact = await db.scalar(select(Contact.id).where(
        Contact.id == bound_contact, Contact.workspace_id == workspace_id,
    ).with_for_update())
    if contact is None:
        raise HTTPException(403, "Evento sem autorização.")
    conversation = await db.get(Conversation, conversation_id, with_for_update=True, populate_existing=True)
    link = await db.get(ErpServiceLink, conversation_id, populate_existing=True)
    if (conversation is None or link is None or workspace_id != conversation.workspace_id
            or link.workspace_id != workspace_id or conversation.contact_id != bound_contact or link.contact_id != bound_contact
            or not compare_digest(link.token_hash, digest)
            or not await service.eligible_flow_contact(db, conversation)):
        raise HTTPException(403, "Evento sem autorização.")
    if link.external_ref != event.external_ref:
        raise HTTPException(409, "O identificador do serviço diverge do vínculo.")
    if link.observed_at is not None and observed_at <= link.observed_at:
        if observed_at == link.observed_at and event.status != link.status:
            raise HTTPException(409, "A observação diverge da situação recebida para a mesma data.")
        return Response(status_code=204)
    changed = link.status != event.status
    link.observed_at, link.status = observed_at, event.status
    if changed:
        scope = service.ConversationScope(workspace_id, conversation_id, link.contact_id, None)
        service._record_event(db, scope, conversation_id, "erp_service_observed",
                              {"status": event.status, "observed_at": observed_at}, source=ERP_SOURCE)
    return Response(status_code=204)


router.include_router(conversation_router)
