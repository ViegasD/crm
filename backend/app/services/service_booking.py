"""Offer published slots and book into the workspace's existing service calendar."""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update

from app.models.conversation import Conversation
from app.models.enums import ConversationStatus
from app.models.service_booking import ServiceBookingRequest, ServiceBookingSlot
from app.models.service_operations import ServiceAppointment
from app.models.workspace import UserWorkspaceMembership
from app.services import service_operations
from app.services.document_requests import automatic_invitation, now, verified_requests


SLOT = ServiceBookingSlot
REQUEST = ServiceBookingRequest


def available_slots(workspace_id):
    return select(SLOT).where(
        SLOT.workspace_id == workspace_id, SLOT.starts_at > now(),
        SLOT.withdrawn_at.is_(None), SLOT.booked_at.is_(None),
    )


def slot_details(slot):
    return {"id": slot.id, "title": slot.title, "starts_at": slot.starts_at, "ends_at": slot.ends_at}


def published_slot(slot):
    return {**slot_details(slot), "agent_id": slot.agent_id,
            "booked": slot.booked_at is not None}


async def list_published(db, workspace_id, offset):
    rows = (await db.scalars(select(SLOT).where(
        SLOT.workspace_id == workspace_id, SLOT.starts_at > now(), SLOT.withdrawn_at.is_(None),
    ).order_by(SLOT.starts_at, SLOT.id).offset(offset).limit(51))).all()
    return {"items": [published_slot(row) for row in rows[:50]],
            "next_offset": offset + 50 if len(rows) > 50 else None}


async def publish(db, workspace_id, *, title, agent_id, starts_at, ends_at):
    start, end = service_operations._booking_window(starts_at, ends_at)
    await service_operations.validate_assignment_recipient(db, workspace_id, agent_id)
    await service_operations._lock_calendars(db, workspace_id, agent_id)
    await service_operations._check_availability(db, workspace_id, agent_id, start, end)
    duplicate = await db.scalar(available_slots(workspace_id).with_only_columns(SLOT.id).where(
        SLOT.agent_id == agent_id, SLOT.starts_at < end, SLOT.ends_at > start,
    ).limit(1))
    if duplicate is not None:
        raise HTTPException(409, "Já existe um horário publicado nesse período para este responsável.")
    row = SLOT(workspace_id=workspace_id, title=title, agent_id=agent_id, starts_at=start, ends_at=end)
    db.add(row)
    await db.flush()
    return published_slot(row)


async def withdraw(db, workspace_id, slot_id):
    row = await db.scalar(select(SLOT).where(SLOT.id == slot_id, SLOT.workspace_id == workspace_id)
                          .with_for_update())
    if row is None:
        raise HTTPException(404, "Horário indisponível.")
    if row.booked_at:
        raise HTTPException(409, "Horário reservado. Abra o atendimento na agenda para gerenciá-lo.")
    if row.withdrawn_at is None:
        row.withdrawn_at = now()


async def create(db, source, execution, demand_id, title):
    from app.services import webchat_continuity

    row = REQUEST(
        workspace_id=source.workspace_id, conversation_id=source.id, contact_id=source.contact_id,
        execution_id=execution.id, demand_id=demand_id, title=title, expires_at=now() + timedelta(days=3),
    )
    db.add(row)
    await db.flush()
    try:
        async with db.begin_nested():
            invite = await webchat_continuity.issue_for_flow_request(db, source, booking_request_id=row.id)
            if invite:
                row.invitation_id = invite.id
    except HTTPException as failure:
        if failure.status_code not in {404, 409, 422, 503}:
            raise
        await db.refresh(row)
    return row


async def validate_automatic_invitation(db, request_id, invite, source):
    return await automatic_invitation(db, REQUEST, request_id, invite, source, REQUEST.appointment_id.is_(None))


def _matching_slots(row):
    return available_slots(row.workspace_id).where(func.lower(SLOT.title) == func.lower(row.title))


def _open_slots(row):
    appointment = ServiceAppointment
    busy = select(appointment.id).where(
        appointment.workspace_id == SLOT.workspace_id, appointment.agent_id == SLOT.agent_id,
        appointment.cancelled_at.is_(None), appointment.starts_at < SLOT.ends_at,
        appointment.ends_at > SLOT.starts_at,
    ).exists()
    member = select(UserWorkspaceMembership.id).where(
        UserWorkspaceMembership.workspace_id == SLOT.workspace_id, UserWorkspaceMembership.user_id == SLOT.agent_id,
    ).exists()
    return _matching_slots(row).where(~busy, member).order_by(SLOT.starts_at, SLOT.id).limit(8)


async def _summary(db, row):
    if row.appointment_id is None:
        slots = (await db.scalars(_open_slots(row))).all()
        return {"id": row.id, "title": row.title, "status": "pending",
                "slots": [slot_details(slot) for slot in slots]}
    # Read the current appointment so cancellations and staff reschedules are reflected on reload.
    appointment = await db.scalar(select(ServiceAppointment).where(
        ServiceAppointment.id == row.appointment_id, ServiceAppointment.workspace_id == row.workspace_id,
        ServiceAppointment.conversation_id == row.conversation_id, ServiceAppointment.contact_id == row.contact_id,
    ))
    if appointment is None or appointment.cancelled_at is not None:
        return {"id": row.id, "title": row.title, "status": "cancelled", "slots": []}
    return {"id": row.id, "title": row.title, "status": "confirmed", "slots": [],
            "starts_at": appointment.starts_at, "ends_at": appointment.ends_at}


async def for_visitor(db, session, conversation):
    if conversation.status == ConversationStatus.resolved:
        return []
    rows = (await db.scalars(verified_requests(REQUEST, session, conversation).where(
        or_(REQUEST.appointment_id.is_not(None), REQUEST.expires_at > now()),
    ).order_by(REQUEST.created_at.desc()).limit(12))).all()
    return [await _summary(db, row) for row in rows]


async def confirm(db, session, conversation, request_id, slot_id):
    if conversation.status == ConversationStatus.resolved:
        raise HTTPException(409, "Conversa encerrada. Inicie outro atendimento.")
    row = await db.scalar(verified_requests(REQUEST, session, conversation).where(REQUEST.id == request_id)
                          .with_for_update(of=REQUEST))
    if row is None:
        raise HTTPException(404, "Pedido de agendamento indisponível neste atendimento.")
    if row.appointment_id is not None:
        if row.slot_id != slot_id:
            raise HTTPException(409, "Já existe um horário confirmado para este pedido.")
        return await _summary(db, row)
    if row.expires_at <= now():
        raise HTTPException(409, "Este pedido expirou. Solicite um novo horário na conversa.")
    source = await db.scalar(select(Conversation).where(
        Conversation.id == row.conversation_id, Conversation.contact_id == row.contact_id,
        Conversation.workspace_id == row.workspace_id,
    ).with_for_update())
    if source is None or not await service_operations.eligible_flow_contact(db, source):
        raise HTTPException(404, "Pedido de agendamento indisponível neste atendimento.")
    slot = await db.scalar(_matching_slots(row).where(SLOT.id == slot_id).with_for_update())
    if slot is None:
        raise HTTPException(409, "O horário ficou indisponível. Escolha outro horário.")
    scope = service_operations.ConversationScope(
        row.workspace_id, row.conversation_id, row.contact_id, actor_id=None,
    )
    appointment = await service_operations.create_appointment(
        db, scope, title=slot.title, agent_id=slot.agent_id, starts_at=slot.starts_at, ends_at=slot.ends_at,
        publish_to_flow=True, source="webchat_booking",
    )
    row.slot_id, row.appointment_id = slot.id, appointment["id"]
    slot.booked_at = now()
    return await _summary(db, row)


async def revoke_for_contact(db, workspace_id, contact_id):
    await db.execute(update(REQUEST).where(
        REQUEST.workspace_id == workspace_id, REQUEST.contact_id == contact_id,
        REQUEST.revoked_at.is_(None), REQUEST.appointment_id.is_(None),
    ).values(revoked_at=now()))
