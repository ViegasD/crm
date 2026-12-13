from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import require_workspace_member
from app.models.workspace import User
from app.services.operational_notifications import (
    list_operational_notifications,
    mark_operational_notification_read,
)


router = APIRouter(
    prefix="/workspaces/{workspace_id}/operational-notifications",
    tags=["operational-notifications"],
)


class OperationalNotificationOut(BaseModel):
    id: UUID
    event_type: Literal["operational.assignment", "operational.transfer"]
    conversation_id: UUID
    created_at: datetime
    read_at: datetime | None


class OperationalNotificationPage(BaseModel):
    items: list[OperationalNotificationOut]
    unread_count: int
    has_more: bool


@router.get("", response_model=OperationalNotificationPage)
async def list_notifications(
    workspace_id: UUID,
    current_user: Annotated[User, Depends(require_workspace_member)],
    db: Annotated[AsyncSession, Depends(get_db)],
    response: Response,
    unread_only: bool = False,
    page: int = Query(1, ge=1, le=100_000),
    page_size: int = Query(20, ge=1, le=50),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await list_operational_notifications(
        db, workspace_id, current_user.id, unread_only=unread_only, page=page, page_size=page_size,
    )


@router.put("/{notification_id}/read", status_code=204)
async def mark_read(
    workspace_id: UUID,
    notification_id: UUID,
    current_user: Annotated[User, Depends(require_workspace_member)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    if not await mark_operational_notification_read(db, workspace_id, current_user.id, notification_id):
        raise HTTPException(404, "Notification not found")
