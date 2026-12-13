"""Internal conversation operations and a read-only projection for future flows."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_workspace_member
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.enums import ContactStatus
from app.models.conversation import Conversation
from app.models.privacy import PrivacySubject
from app.models.service_operations import (
    ERP_SOURCE,
    INTERNAL_SOURCE,
    ErpServiceLink,
    InternalServiceStatus,
    ServiceAppointment,
    ServiceOperationEvent,
)
from app.models.workspace import User
from app.services.conversation_service import conversation_visible_to, validate_assignment_recipient


CONTEXT_APPOINTMENT_LIMIT = 25
MAX_BOOKING_HORIZON = timedelta(days=365)
MAX_APPOINTMENT_DURATION = timedelta(hours=24)
ERP_STATUS_MAX_AGE = timedelta(hours=24)


@dataclass(frozen=True)
class ConversationScope:
    workspace_id: UUID
    conversation_id: UUID
    contact_id: UUID
    actor_id: UUID | None

    def record_keys(self):
        return dict(
            workspace_id=self.workspace_id,
            conversation_id=self.conversation_id,
            contact_id=self.contact_id,
        )

    def records(self, model):
        return select(model).filter_by(**self.record_keys())


async def resolve_scope(
    db: AsyncSession, workspace_id: UUID, conversation_id: UUID, actor: User, *, lock: bool = False,
) -> ConversationScope:
    """Resolve the CRM link and current access. Mutations hold the conversation row lock."""
    await get_workspace_member(workspace_id, current_user=actor, db=db)
    statement = (
        select(Conversation.contact_id, Conversation.channel_meta)
        .join(Contact, (Contact.id == Conversation.contact_id) & (Contact.workspace_id == workspace_id))
        .join(ChannelAccount, (ChannelAccount.id == Conversation.channel_account_id)
              & (ChannelAccount.workspace_id == workspace_id))
        .where(
            Conversation.id == conversation_id,
            Conversation.workspace_id == workspace_id,
            conversation_visible_to(actor.id),
        )
    )
    if lock:
        statement = statement.with_for_update(of=Conversation)
    row = (await db.execute(statement)).one_or_none()
    if row is None or (row.channel_meta or {}).get("is_group") or (row.channel_meta or {}).get("group_jid"):
        raise HTTPException(404, "Conversa individual com contato vinculado não encontrada.")
    return ConversationScope(workspace_id, conversation_id, row.contact_id, actor.id)


def _service_result(row: InternalServiceStatus) -> dict:
    return {
        "service_name": row.service_name,
        "status": row.status,
        "note": row.note,
        "publish_to_flow": row.publish_to_flow,
        "provider_confirmed": False,
    }


def _appointment_result(row: ServiceAppointment) -> dict:
    return {
        "title": row.title,
        "agent_id": row.agent_id,
        "starts_at": row.starts_at,
        "ends_at": row.ends_at,
        "status": "cancelled" if row.cancelled_at is not None else "scheduled",
        "cancelled_at": row.cancelled_at,
        "publish_to_flow": row.publish_to_flow,
        "revision": row.revision,
        "provider_confirmed": False,
    }


def _record_payload(row: InternalServiceStatus | ServiceAppointment, result: dict) -> dict:
    return {
        **result,
        "id": row.id,
        "contact_id": row.contact_id,
        "source": row.source,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _record_event(
    db: AsyncSession, scope: ConversationScope, resource_id: UUID, action: str, result: dict,
    *, source: str = INTERNAL_SOURCE,
) -> None:
    db.add(ServiceOperationEvent(
        **scope.record_keys(),
        actor_id=scope.actor_id,
        resource_id=resource_id,
        action=action,
        result=jsonable_encoder(result),
        source=source,
    ))


def erp_summary(link: ErpServiceLink) -> dict:
    return {
        "service_name": link.service_name,
        "external_ref": link.external_ref,
        "publish_to_flow": link.publish_to_flow,
        "status": link.status,
        "observed_at": link.observed_at,
        "fresh": (link.observed_at is not None
                  and datetime.now(timezone.utc) - link.observed_at < ERP_STATUS_MAX_AGE),
    }


async def erp_link(db, scope):
    return await db.scalar(scope.records(ErpServiceLink))


async def _published_service(db, scope):
    link = await erp_link(db, scope)
    if link is not None:
        if link.publish_to_flow and erp_summary(link)["fresh"]:
            return link.status, ERP_SOURCE
        return None, ERP_SOURCE
    row = await db.scalar(scope.records(InternalServiceStatus).where(InternalServiceStatus.publish_to_flow))
    return (row.status, row.source) if row else (None, None)


async def read_context(db: AsyncSession, scope: ConversationScope) -> dict:
    status = await db.scalar(scope.records(InternalServiceStatus))
    link = await erp_link(db, scope)
    return {
        "contact_id": scope.contact_id,
        "erp_service": erp_summary(link) if link else None,
        "service_status": _record_payload(status, _service_result(status)) if status else None,
        "active_appointments": await list_appointments(
            db, scope, active_only=True, limit=CONTEXT_APPOINTMENT_LIMIT, offset=0,
        ),
    }


async def save_service_status(
    db: AsyncSession, scope: ConversationScope, *, service_name: str, status: str,
    note: str | None, publish_to_flow: bool,
) -> dict:
    row = await db.scalar(scope.records(InternalServiceStatus))
    action = "service_status_updated"
    if row is None:
        row = InternalServiceStatus(**scope.record_keys(), source=INTERNAL_SOURCE)
        db.add(row)
        action = "service_status_created"
    row.service_name = service_name
    row.status = status
    row.note = note
    row.publish_to_flow = publish_to_flow
    await db.flush()
    await db.refresh(row)
    result = _service_result(row)
    _record_event(db, scope, row.id, action, result)
    await db.flush()
    return _record_payload(row, result)


def _active_appointments(statement):
    return statement.where(
        ServiceAppointment.cancelled_at.is_(None),
        ServiceAppointment.ends_at > datetime.now(timezone.utc),
    )


async def list_appointments(
    db: AsyncSession, scope: ConversationScope, *, active_only: bool, limit: int, offset: int,
) -> list[dict]:
    statement = scope.records(ServiceAppointment)
    if active_only:
        statement = _active_appointments(statement)
    rows = await db.scalars(statement.order_by(ServiceAppointment.starts_at, ServiceAppointment.id)
                            .limit(limit).offset(offset))
    return [_record_payload(row, _appointment_result(row)) for row in rows]


async def _appointment(
    db: AsyncSession, scope: ConversationScope, appointment_id: UUID,
) -> ServiceAppointment:
    row = await db.scalar(scope.records(ServiceAppointment).where(ServiceAppointment.id == appointment_id))
    if row is None:
        raise HTTPException(404, "Agendamento não encontrado.")
    return row


async def read_appointment(db: AsyncSession, scope: ConversationScope, appointment_id: UUID) -> dict:
    row = await _appointment(db, scope, appointment_id)
    return _record_payload(row, _appointment_result(row))


async def _validate_agent(db: AsyncSession, scope: ConversationScope, agent_id: UUID) -> None:
    await validate_assignment_recipient(db, scope.workspace_id, agent_id)
    visible = await db.scalar(select(Conversation.id).where(
        Conversation.id == scope.conversation_id, conversation_visible_to(agent_id),
    ))
    if visible is None:
        raise HTTPException(422, "O responsável deve ter acesso à conversa.")


def _booking_window(starts_at: datetime, ends_at: datetime) -> tuple[datetime, datetime]:
    if starts_at.utcoffset() is None or ends_at.utcoffset() is None:
        raise HTTPException(422, "Informe data e hora com fuso horário.")
    try:
        start, end = starts_at.astimezone(timezone.utc), ends_at.astimezone(timezone.utc)
    except OverflowError as exc:
        raise HTTPException(422, "Horário fora do intervalo permitido.") from exc
    now = datetime.now(timezone.utc)
    if not now <= start < end <= now + MAX_BOOKING_HORIZON or end - start > MAX_APPOINTMENT_DURATION:
        raise HTTPException(422, "Use um horário futuro nos próximos 365 dias, com duração de até 24 horas.")
    return start, end


async def _save_appointment(
    db: AsyncSession, scope: ConversationScope, row: ServiceAppointment, action: str,
) -> dict:
    await db.flush()
    await db.refresh(row)
    result = _appointment_result(row)
    _record_event(db, scope, row.id, action, result,
                  source=row.source if action == "appointment_created" else INTERNAL_SOURCE)
    await db.flush()
    return _record_payload(row, result)


async def _lock_calendars(db, workspace, *agents):
    for agent in sorted(set(agents)):
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:calendar, 0))"),
                         {"calendar": f"service-calendar:{workspace}:{agent}"})


async def _check_availability(db, workspace, agent, start, end, *, except_id=None):
    statement = select(ServiceAppointment.id).where(
        ServiceAppointment.workspace_id == workspace, ServiceAppointment.agent_id == agent,
        ServiceAppointment.cancelled_at.is_(None),
        ServiceAppointment.starts_at < end, ServiceAppointment.ends_at > start,
    )
    if except_id is not None:
        statement = statement.where(ServiceAppointment.id != except_id)
    if await db.scalar(statement.limit(1)) is not None:
        raise HTTPException(409, "O responsável já tem um agendamento nesse horário.")


async def create_appointment(
    db: AsyncSession, scope: ConversationScope, *, title: str, agent_id: UUID,
    starts_at: datetime, ends_at: datetime, publish_to_flow: bool, source: str = INTERNAL_SOURCE,
) -> dict:
    start, end = _booking_window(starts_at, ends_at)
    await _validate_agent(db, scope, agent_id)
    await _lock_calendars(db, scope.workspace_id, agent_id)
    await _check_availability(db, scope.workspace_id, agent_id, start, end)
    row = ServiceAppointment(
        **scope.record_keys(), title=title, agent_id=agent_id, starts_at=start, ends_at=end,
        publish_to_flow=publish_to_flow, source=source,
    )
    db.add(row)
    return await _save_appointment(db, scope, row, "appointment_created")


def _require_revision(row: ServiceAppointment, revision: int) -> None:
    if revision != row.revision:
        raise HTTPException(409, "O agendamento mudou. Recarregue antes de continuar.")


async def update_appointment(
    db: AsyncSession, scope: ConversationScope, appointment_id: UUID, *, revision: int,
    title: str | None, agent_id: UUID | None, starts_at: datetime | None, ends_at: datetime | None,
    publish_to_flow: bool | None,
) -> dict:
    row = await _appointment(db, scope, appointment_id)
    if row.cancelled_at is not None:
        raise HTTPException(409, "O agendamento já está cancelado.")
    _require_revision(row, revision)
    target_agent = agent_id or row.agent_id
    if starts_at is not None or ends_at is not None or agent_id is not None:
        start, end = _booking_window(starts_at or row.starts_at, ends_at or row.ends_at)
        await _validate_agent(db, scope, target_agent)
        await _lock_calendars(db, scope.workspace_id, row.agent_id, target_agent)
        await _check_availability(db, scope.workspace_id, target_agent, start, end, except_id=row.id)
        row.starts_at, row.ends_at, row.agent_id = start, end, target_agent
    if title is not None:
        row.title = title
    if publish_to_flow is not None:
        row.publish_to_flow = publish_to_flow
    row.revision += 1
    return await _save_appointment(db, scope, row, "appointment_updated")


async def cancel_appointment(
    db: AsyncSession, scope: ConversationScope, appointment_id: UUID, *, revision: int,
) -> dict:
    row = await _appointment(db, scope, appointment_id)
    if row.cancelled_at is not None:
        return _record_payload(row, _appointment_result(row))
    _require_revision(row, revision)
    await _lock_calendars(db, scope.workspace_id, row.agent_id)
    row.cancelled_at = datetime.now(timezone.utc)
    row.publish_to_flow = False
    row.revision += 1
    return await _save_appointment(db, scope, row, "appointment_cancelled")


async def read_history(db: AsyncSession, scope: ConversationScope, *, limit: int, offset: int) -> list[dict]:
    events = await db.scalars(scope.records(ServiceOperationEvent)
                             .order_by(ServiceOperationEvent.occurred_at.desc(), ServiceOperationEvent.id.desc())
                             .limit(limit).offset(offset))
    return [{
        "id": event.id, "resource_id": event.resource_id, "actor_id": event.actor_id,
        "action": event.action, "source": event.source, "result": event.result, "occurred_at": event.occurred_at,
    } for event in events]


async def get_flow_context(
    db: AsyncSession, workspace_id: UUID, conversation_id: UUID, actor: User, *, consultation_enabled: bool,
) -> dict | None:
    """Read opted-in fields for an authorized principal and an enabled published flow."""
    if consultation_enabled is not True:
        return None
    scope = await resolve_scope(db, workspace_id, conversation_id, actor)
    status, source = await _published_service(db, scope)
    if source == ERP_SOURCE:
        conversation = await db.get(Conversation, scope.conversation_id)
        if not await eligible_flow_contact(db, conversation):
            status = None
    appointments = await db.scalars(
        _active_appointments(scope.records(ServiceAppointment)).where(ServiceAppointment.publish_to_flow)
        .order_by(ServiceAppointment.starts_at, ServiceAppointment.id).limit(CONTEXT_APPOINTMENT_LIMIT)
    )
    return jsonable_encoder({
        "service_status": {
            "status": status, "source": source, "provider_confirmed": source == ERP_SOURCE,
        } if status else None,
        "active_appointments": [{
            "starts_at": row.starts_at, "ends_at": row.ends_at,
            "source": row.source, "provider_confirmed": False,
        } for row in appointments],
    })


async def eligible_flow_contact(db, conversation) -> bool:
    meta = conversation.channel_meta if conversation is not None else {}
    if conversation is None or conversation.is_private or (meta or {}).get("is_group") or (meta or {}).get("group_jid"):
        return False
    record = await db.scalar(select(Contact.id).where(
        Contact.id == conversation.contact_id, Contact.workspace_id == conversation.workspace_id,
        Contact.status != ContactStatus.blocked,
    ))
    if record is None:
        return False
    privacy = await db.get(PrivacySubject, (conversation.workspace_id, conversation.contact_id))
    return not privacy or (privacy.consent != "withdrawn" and privacy.anonymized_at is None)


async def flow_observations(db, conversation, keys: set[str]) -> dict[str, bool | None]:
    """Project explicitly shared fields from an eligible inbound conversation."""
    observations = dict.fromkeys(keys)
    if not keys or not await eligible_flow_contact(db, conversation):
        return observations
    scope = ConversationScope(conversation.workspace_id, conversation.id, conversation.contact_id, None)
    if "service_operational" in keys:
        status, _ = await _published_service(db, scope)
        if status and status != "unknown":
            observations["service_operational"] = status == "operational"
    if "appointment_scheduled" in keys:
        appointment = await db.scalar(_active_appointments(scope.records(ServiceAppointment)).where(
            ServiceAppointment.publish_to_flow.is_(True),
        ).limit(1))
        if appointment:
            observations["appointment_scheduled"] = True
    return observations
