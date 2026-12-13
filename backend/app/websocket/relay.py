"""Relay committed worker events to authorized local WebSocket connections."""

import asyncio
import logging

import asyncpg
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import AsyncSessionLocal, engine
from app.models.conversation import Conversation, Message
from app.models.workspace import UserWorkspaceMembership
from app.services.conversation_service import conversation_visible_to
from app.services.operational_notifications import notification_recipients
from app.websocket.events import CHANNEL, EVENT, MessageChange
from app.websocket.manager import manager


logger = logging.getLogger(__name__)
QUEUE_LIMIT = 512


async def deliver(raw, rooms, sessions):
    try:
        event = EVENT.validate_json(raw)
    except ValidationError:
        return
    workspace = str(event.workspace_id)
    connected = rooms.users(workspace)
    if not connected:
        return

    async with sessions() as db:
        if isinstance(event, MessageChange):
            members = UserWorkspaceMembership
            visible = select(members.user_id).join(
                Conversation, Conversation.workspace_id == members.workspace_id,
            ).join(Message, (Message.workspace_id == Conversation.workspace_id)
                           & (Message.conversation_id == Conversation.id)).where(
                members.workspace_id == event.workspace_id, members.user_id.in_(connected),
                Conversation.id == event.conversation_id, Message.id == event.message_id,
                conversation_visible_to(members.user_id),
            )
            recipients = set((await db.scalars(visible)).all())
            payload = event.model_dump(mode="json", exclude={"workspace_id"})
        else:
            recipients = await notification_recipients(db, event.workspace_id, event.notification_id, connected)
            payload = {"type": event.type}

    if recipients:
        await rooms.broadcast(workspace, payload, recipients=recipients)
        if event.type == "message.new":
            await rooms.broadcast(workspace, {
                "type": "conversation.updated", "conversation_id": str(event.conversation_id),
            }, recipients=recipients)


async def listen(database, rooms, sessions):
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=QUEUE_LIMIT)
    overflow = False

    def enqueue(connection, pid, channel, payload):
        nonlocal overflow
        if queue.full():
            overflow = True
        else:
            queue.put_nowait(payload)

    def disconnected(connection):
        if not queue.full():
            queue.put_nowait(None)

    async with database.connect() as connection:
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        await driver.add_listener(CHANNEL, enqueue)
        driver.add_termination_listener(disconnected)
        try:
            await rooms.resync()
            while not driver.is_closed():
                item = await queue.get()
                if item is None:
                    return
                await deliver(item, rooms, sessions)
                if overflow and queue.empty():
                    overflow = False
                    await rooms.resync()
        finally:
            if not driver.is_closed():
                driver.remove_termination_listener(disconnected)
                await driver.remove_listener(CHANNEL, enqueue)


async def run_event_relay(database=engine, rooms=manager, sessions=AsyncSessionLocal):
    while True:
        try:
            await listen(database, rooms, sessions)
        except (SQLAlchemyError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            logger.warning("CRM WebSocket relay disconnected. Retrying PostgreSQL subscription.")
        await asyncio.sleep(2)
