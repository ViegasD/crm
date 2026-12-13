from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from jose import JWTError
from redis.exceptions import RedisError
from sqlalchemy import select
from uuid import UUID

from app.core.database import AsyncSessionLocal
from app.core.security import decode_token
from app.models.workspace import UserWorkspaceMembership
from app.services.presence_idle import mark_agent_active
from app.websocket.manager import manager

router = APIRouter()


@router.websocket("/ws/{workspace_id}")
async def websocket_endpoint(websocket: WebSocket, workspace_id: str):
    # Authenticate via token query param: ws://host/ws/{workspace_id}?token=<jwt>
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=4001)
        return
    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            raise ValueError
        user_id = UUID(str(payload.get("sub")))
        workspace_uuid = UUID(workspace_id)
    except (JWTError, ValueError):
        await websocket.close(code=4001)
        return

    async with AsyncSessionLocal() as db:
        membership = await db.scalar(select(UserWorkspaceMembership.id).where(
            UserWorkspaceMembership.workspace_id == workspace_uuid,
            UserWorkspaceMembership.user_id == user_id,
        ))
    if membership is None:
        await websocket.close(code=4003)
        return
    workspace_id = str(workspace_uuid)
    await manager.connect(workspace_id, websocket, user_id)
    try:
        await refresh_presence(workspace_uuid, user_id)
        while True:
            # Keep connection alive; client may send pings
            data = await websocket.receive_text()
            if data == "ping":
                await refresh_presence(workspace_uuid, user_id)
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(workspace_id, websocket)


async def refresh_presence(workspace_id: UUID, user_id: UUID):
    try:
        await mark_agent_active(workspace_id, user_id)
    except RedisError:
        # Presence has a separate dependency from the inbox connection.
        pass
