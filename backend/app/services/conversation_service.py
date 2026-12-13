from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import ConversationSnooze, MentionInbox
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation, ConversationEvent, ConversationLabel, ConversationParticipant, Message
from app.models.enums import ConvEventType, ConversationStatus
from app.models.workspace import UserWorkspaceMembership
from app.schemas.conversation import ConversationListFilters, ConversationTransfer, ConversationUpdate


async def get_conversation_or_404(
    db: AsyncSession, workspace_id: UUID, conversation_id: UUID, *, lock: bool = False,
) -> Conversation:
    query = select(Conversation).where(Conversation.id == conversation_id, Conversation.workspace_id == workspace_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    conv = await db.scalar(query)
    if not conv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return conv


async def get_visible_conversation_or_404(
    db: AsyncSession, workspace_id: UUID, conversation_id: UUID, user_id: UUID, *, lock: bool = False,
) -> Conversation:
    conv = await get_conversation_or_404(db, workspace_id, conversation_id, lock=lock)
    if conv.is_private and conv.assignee_id != user_id:
        participant_id = await db.scalar(select(ConversationParticipant.id).where(
            ConversationParticipant.workspace_id == workspace_id,
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.user_id == user_id,
        ))
        if participant_id is None:
            raise HTTPException(404, "Conversation not found")
    return conv


def conversation_visible_to(user_id: UUID):
    participating = select(ConversationParticipant.id).where(
        ConversationParticipant.workspace_id == Conversation.workspace_id,
        ConversationParticipant.conversation_id == Conversation.id,
        ConversationParticipant.user_id == user_id,
    ).exists()
    return or_(Conversation.is_private.is_(False), Conversation.assignee_id == user_id, participating)


async def validate_assignment_recipient(
    db: AsyncSession, workspace_id: UUID, user_id: UUID | None,
) -> None:
    if user_id is None:
        return
    member_id = await db.scalar(select(UserWorkspaceMembership.id).where(
        UserWorkspaceMembership.workspace_id == workspace_id,
        UserWorkspaceMembership.user_id == user_id,
    ))
    if member_id is None:
        raise HTTPException(400, "Assignee must be a member of this workspace")


async def list_conversations(
    db: AsyncSession,
    workspace_id: UUID,
    filters: ConversationListFilters,
    current_user=None,
) -> tuple[list[Conversation], int]:
    q = select(Conversation).where(Conversation.workspace_id == workspace_id)
    if filters.status:
        q = q.where(Conversation.status == filters.status)
    if filters.assignee_id:
        q = q.where(Conversation.assignee_id == filters.assignee_id)
    if filters.sector_id:
        q = q.where(Conversation.sector_id == filters.sector_id)
    if filters.channel_account_id:
        q = q.where(Conversation.channel_account_id == filters.channel_account_id)
    if filters.priority:
        q = q.where(Conversation.priority == filters.priority)
    if filters.is_private is not None:
        q = q.where(Conversation.is_private.is_(filters.is_private))
    if filters.label_id:
        q = q.where(
            Conversation.id.in_(
                select(ConversationLabel.conversation_id).where(
                    ConversationLabel.workspace_id == workspace_id,
                    ConversationLabel.label_id == filters.label_id,
                )
            )
        )
    if filters.snoozed is True:
        q = q.where(
            Conversation.id.in_(
                select(ConversationSnooze.conversation_id).where(
                    ConversationSnooze.workspace_id == workspace_id,
                    ConversationSnooze.until > datetime.now(timezone.utc),
                )
            )
        )
    elif filters.snoozed is False:
        q = q.where(
            ~Conversation.id.in_(
                select(ConversationSnooze.conversation_id).where(
                    ConversationSnooze.workspace_id == workspace_id,
                    ConversationSnooze.until > datetime.now(timezone.utc),
                )
            )
        )
    if filters.mentions_for_user_id:
        q = q.where(
            Conversation.id.in_(
                select(MentionInbox.conversation_id).where(
                    MentionInbox.workspace_id == workspace_id,
                    MentionInbox.user_id == filters.mentions_for_user_id,
                    MentionInbox.read_at.is_(None),
                )
            )
        )
    if filters.search:
        like = f"%{filters.search}%"
        q = q.where(
            Conversation.id.in_(
                select(Contact.id)
                .where(Contact.workspace_id == workspace_id)
                .where(or_(Contact.name.ilike(like), Contact.document.ilike(like) if False else Contact.name.ilike(like)))
            )
            | Conversation.id.in_(
                select(ContactPhone.contact_id).where(
                    ContactPhone.workspace_id == workspace_id,
                    ContactPhone.phone.ilike(like),
                )
            )
            | Conversation.id.in_(
                select(Message.conversation_id).where(
                    Message.workspace_id == workspace_id,
                    Message.content.ilike(like),
                )
            )
        )

    # Hide private conversations unless assignee/participant
    if current_user is not None:
        q = q.where(conversation_visible_to(current_user.id))

    count_q = select(func.count()).select_from(q.subquery())
    total = (await db.execute(count_q)).scalar_one()

    offset = (filters.page - 1) * filters.page_size
    q = q.order_by(Conversation.updated_at.desc()).offset(offset).limit(filters.page_size)
    result = await db.execute(q)
    return result.scalars().all(), total


async def update_conversation(
    db: AsyncSession,
    workspace_id: UUID,
    conversation_id: UUID,
    body: ConversationUpdate,
    actor_id: UUID,
) -> Conversation:
    conv = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor_id, lock=True)

    if "assignee_id" in body.model_fields_set and conv.assignee_id != body.assignee_id:
        await validate_assignment_recipient(db, workspace_id, body.assignee_id)
        old_assignee = conv.assignee_id
        conv.assignee_id = body.assignee_id
        from app.services.sla_service import record_manual_assignment

        await record_manual_assignment(
            db,
            conv,
            body.assignee_id,
            actor_id,
            "manual",
            "conversation_update",
        )
        event_type = ConvEventType.assigned if body.assignee_id else ConvEventType.unassigned
        db.add(ConversationEvent(
            workspace_id=workspace_id,
            conversation_id=conv.id,
            type=event_type,
            actor_id=actor_id,
            actor_type="agent",
            payload={"from": str(old_assignee), "to": str(body.assignee_id)},
        ))

    if "sector_id" in body.model_fields_set:
        conv.sector_id = body.sector_id

    if "is_private" in body.model_fields_set and body.is_private is not None:
        conv.is_private = body.is_private

    if "service_reason_id" in body.model_fields_set:
        conv.service_reason_id = body.service_reason_id

    if "resolve_note" in body.model_fields_set:
        conv.resolve_note = body.resolve_note

    if "status" in body.model_fields_set and body.status is not None and conv.status != body.status:
        conv.status = body.status
        if body.status == ConversationStatus.resolved:
            conv.resolved_at = datetime.now(timezone.utc)
            from app.services.sla_service import record_manual_assignment

            await record_manual_assignment(db, conv, None, actor_id, "resolved", body.resolve_note)
            db.add(ConversationEvent(
                workspace_id=workspace_id,
                conversation_id=conv.id,
                type=ConvEventType.resolved,
                actor_id=actor_id,
                actor_type="agent",
                payload={
                    "service_reason_id": str(body.service_reason_id) if body.service_reason_id else None,
                    "note": body.resolve_note,
                },
            ))
            if body.send_csat:
                from app.services.csat_service import queue_survey

                await queue_survey(db, conv, actor_id)
            # External subscribers use their own session.
            try:
                from app.services.external_webhooks import emit_event

                await emit_event(
                    workspace_id,
                    "conversation.resolved",
                    {
                        "conversation_id": str(conv.id),
                        "assignee_id": str(conv.assignee_id) if conv.assignee_id else None,
                        "service_reason_id": str(body.service_reason_id) if body.service_reason_id else None,
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        elif body.status in (ConversationStatus.open, ConversationStatus.in_progress) and conv.resolved_at:
            conv.resolved_at = None
            db.add(ConversationEvent(
                workspace_id=workspace_id,
                conversation_id=conv.id,
                type=ConvEventType.reopened,
                actor_id=actor_id,
                actor_type="agent",
                payload={"note": body.resolve_note},
            ))

    if "priority" in body.model_fields_set and body.priority is not None:
        conv.priority = body.priority

    await db.flush()
    await db.refresh(conv)
    return conv


async def transfer_conversation(
    db: AsyncSession,
    workspace_id: UUID,
    conversation_id: UUID,
    body: ConversationTransfer,
    actor_id: UUID,
) -> Conversation:
    conv = await get_visible_conversation_or_404(db, workspace_id, conversation_id, actor_id, lock=True)
    old_assignee = conv.assignee_id
    old_sector = conv.sector_id

    if "assignee_id" in body.model_fields_set:
        await validate_assignment_recipient(db, workspace_id, body.assignee_id)
        conv.assignee_id = body.assignee_id
        from app.services.sla_service import record_manual_assignment

        await record_manual_assignment(
            db,
            conv,
            body.assignee_id,
            actor_id,
            "transfer",
            body.note,
        )
    if "sector_id" in body.model_fields_set:
        conv.sector_id = body.sector_id

    db.add(ConversationEvent(
        workspace_id=workspace_id,
        conversation_id=conv.id,
        type=ConvEventType.transferred,
        actor_id=actor_id,
        actor_type="agent",
        payload={
            "from_agent": str(old_assignee) if old_assignee else None,
            "to_agent": str(body.assignee_id) if body.assignee_id else None,
            "from_sector": str(old_sector) if old_sector else None,
            "to_sector": str(body.sector_id) if body.sector_id else None,
            "note": body.note,
            "transfer_reason_id": str(body.transfer_reason_id) if body.transfer_reason_id else None,
        },
    ))
    await db.flush()
    await db.refresh(conv)
    return conv
