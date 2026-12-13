from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.sla import ConversationAssignment
from app.models.stage9_extras import NotificationDelivery
from app.models.workspace import UserWorkspaceMembership
from app.services.conversation_service import conversation_visible_to
from app.websocket.events import OperationalChange, notify


ASSIGNMENT = "operational.assignment"
TRANSFER = "operational.transfer"
TRANSFER_METHODS = {"transfer", "flow_handoff", "auto_reassign", "sla_escalation"}


async def stage_assignment_notification(db: AsyncSession, assignment: ConversationAssignment) -> None:
    """Stage an in-app receipt in the same transaction as the assignment."""
    # The assignment is the durable recipient and conversation. Keep delivery
    # recipient fields empty so the legacy generic feed cannot read this receipt.
    assignment.id = uuid4()
    is_transfer = assignment.method in TRANSFER_METHODS
    db.add(NotificationDelivery(
        id=assignment.id,
        workspace_id=assignment.workspace_id,
        event_type=TRANSFER if is_transfer else ASSIGNMENT,
        title="Conversa transferida" if is_transfer else "Conversa atribuída",
        payload={},
        status="delivered",
        created_at=assignment.assigned_at,
    ))
    await db.execute(notify(OperationalChange(workspace_id=assignment.workspace_id, notification_id=assignment.id)))


def _visible_deliveries(workspace_id: UUID, user_id: UUID):
    return (
        select(
            NotificationDelivery.id,
            NotificationDelivery.event_type,
            ConversationAssignment.conversation_id,
            NotificationDelivery.created_at,
            NotificationDelivery.read_at,
        )
        .select_from(NotificationDelivery)
        .join(
            ConversationAssignment,
            (ConversationAssignment.id == NotificationDelivery.id)
            & (ConversationAssignment.workspace_id == NotificationDelivery.workspace_id),
        )
        .join(
            Conversation,
            (Conversation.id == ConversationAssignment.conversation_id)
            & (Conversation.workspace_id == ConversationAssignment.workspace_id),
        )
        .where(
            NotificationDelivery.workspace_id == workspace_id,
            NotificationDelivery.user_id.is_(None),
            NotificationDelivery.channel_id.is_(None),
            NotificationDelivery.event_type.in_((ASSIGNMENT, TRANSFER)),
            ConversationAssignment.user_id == user_id,
            conversation_visible_to(user_id),
        )
    )


async def list_operational_notifications(
    db: AsyncSession, workspace_id: UUID, user_id: UUID, *, unread_only: bool, page: int, page_size: int,
) -> dict:
    visible = _visible_deliveries(workspace_id, user_id)
    unread_total = visible.where(NotificationDelivery.read_at.is_(None)).with_only_columns(func.count())
    unread_count = await db.scalar(unread_total)
    if unread_only:
        visible = visible.where(NotificationDelivery.read_at.is_(None))
    items = (await db.execute(
        visible.order_by(NotificationDelivery.created_at.desc(), NotificationDelivery.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size + 1)
    )).mappings().all()
    return {
        "items": [dict(item) for item in items[:page_size]],
        "unread_count": unread_count,
        "has_more": len(items) > page_size,
    }


async def notification_recipients(db: AsyncSession, workspace_id: UUID, notification_id: UUID, connected: set[UUID]):
    user = await db.scalar(
        select(ConversationAssignment.user_id).join(
            UserWorkspaceMembership,
            (UserWorkspaceMembership.workspace_id == ConversationAssignment.workspace_id)
            & (UserWorkspaceMembership.user_id == ConversationAssignment.user_id),
        ).where(ConversationAssignment.id == notification_id, ConversationAssignment.workspace_id == workspace_id,
                ConversationAssignment.user_id.in_(connected)),
    )
    if user is None:
        return set()
    visible = _visible_deliveries(workspace_id, user).where(NotificationDelivery.id == notification_id)
    return {user} if await db.scalar(visible.exists().select()) else set()


async def mark_operational_notification_read(
    db: AsyncSession, workspace_id: UUID, user_id: UUID, notification_id: UUID,
) -> bool:
    visible_id = _visible_deliveries(workspace_id, user_id).with_only_columns(NotificationDelivery.id)
    updated_id = await db.scalar(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.id == notification_id,
            NotificationDelivery.id.in_(visible_id.where(NotificationDelivery.id == notification_id)),
        )
        .values(read_at=func.coalesce(NotificationDelivery.read_at, func.now()))
        .returning(NotificationDelivery.id)
    )
    if updated_id is not None:
        await db.execute(notify(OperationalChange(workspace_id=workspace_id, notification_id=updated_id)))
    return updated_id is not None
