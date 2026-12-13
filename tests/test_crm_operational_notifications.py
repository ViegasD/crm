"""Run with RUN_CRM_OPERATIONAL_NOTIFICATIONS_PG=1 and local PostgreSQL binaries."""

import asyncio
from contextlib import AsyncExitStack, suppress
import json
import os
import shutil
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4


BACKEND = Path(__file__).resolve().parents[1] / "backend"


@unittest.skipUnless(os.getenv("RUN_CRM_OPERATIONAL_NOTIFICATIONS_PG") == "1", "requires local PostgreSQL")
class OperationalNotificationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from alembic import command
        from alembic.config import Config

        pg_bin = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))
        initdb = shutil.which("initdb") or str(pg_bin / "initdb.exe")
        pg_ctl = shutil.which("pg_ctl") or str(pg_bin / "pg_ctl.exe")
        if not Path(initdb).is_file() or not Path(pg_ctl).is_file():
            raise unittest.SkipTest("PostgreSQL initdb and pg_ctl are required")

        directory = TemporaryDirectory(prefix="crm-op-notifications-pg-")
        cls.addClassCleanup(directory.cleanup)
        cluster = str(Path(directory.name) / "pgdata")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subprocess.run(
            [initdb, "-D", cluster, "-U", "fixture", "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True, stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [pg_ctl, "-D", cluster, "-l", str(Path(directory.name) / "postgres.log"),
             "-o", f"-h 127.0.0.1 -p {port}", "-w", "start"],
            check=True, stdout=subprocess.DEVNULL,
        )
        cls.addClassCleanup(
            subprocess.run, [pg_ctl, "-D", cluster, "-m", "fast", "-w", "stop"],
            check=True, stdout=subprocess.DEVNULL,
        )
        cls.url = f"postgresql+asyncpg://fixture@127.0.0.1:{port}/postgres"
        with patch.dict(os.environ, {"DATABASE_URL": cls.url}):
            config = Config(str(BACKEND / "alembic.ini"))
            config.set_main_option("script_location", str(BACKEND / "migrations"))
            command.upgrade(config, "202605220004")

    async def asyncSetUp(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.api.v1 import conversations, operational_notifications, sla, stage9_extras
        from app.core.config import settings
        from app.core.database import get_db
        from app.core.security import create_access_token
        from app.models.channel import ChannelAccount
        from app.models.contact import Contact
        from app.models.conversation import Conversation
        from app.models.enums import ChannelType, UserStatus
        from app.models.workspace import User, UserWorkspaceMembership, Workspace

        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        self.workspace, self.other_workspace = uuid4(), uuid4()
        self.users = {name: uuid4() for name in ("sender", "receiver", "peer", "outsider")}
        self.conv, self.public_conv = uuid4(), uuid4()
        async with self.sessions.begin() as db:
            db.add_all([
                Workspace(id=wid, name="Fixture", slug=wid.hex)
                for wid in (self.workspace, self.other_workspace)
            ])
            db.add_all([
                User(id=uid, name=name, email=f"{uid.hex}@example.invalid", password_hash="fixture",
                     status=UserStatus.online if name == "receiver" else UserStatus.offline)
                for name, uid in self.users.items()
            ])
            await db.flush()
            db.add_all([
                UserWorkspaceMembership(
                    user_id=uid, workspace_id=self.other_workspace if name == "outsider" else self.workspace,
                ) for name, uid in self.users.items()
            ])
            db.add(UserWorkspaceMembership(user_id=self.users["receiver"], workspace_id=self.other_workspace))
            channel_id, contact_id = uuid4(), uuid4()
            db.add_all([
                ChannelAccount(id=channel_id, workspace_id=self.workspace, channel_type=ChannelType.live_chat,
                               display_name="Fixture channel"),
                Contact(id=contact_id, workspace_id=self.workspace, name="Synthetic contact"),
            ])
            await db.flush()
            db.add_all([
                Conversation(id=self.conv, workspace_id=self.workspace, channel_account_id=channel_id,
                             contact_id=contact_id, is_private=True, assignee_id=self.users["sender"]),
                Conversation(id=self.public_conv, workspace_id=self.workspace, channel_account_id=channel_id,
                             contact_id=contact_id),
            ])

        app = FastAPI()
        for module in (operational_notifications, conversations, sla, stage9_extras):
            app.include_router(module.router, prefix="/api/v1")

        async def fixture_db():
            async with self.sessions.begin() as session:
                yield session

        app.dependency_overrides[get_db] = fixture_db
        signer = patch.object(settings, "secret_key", uuid4().hex)
        signer.start()
        self.addCleanup(signer.stop)
        audit = patch.object(conversations, "log_security_event", new_callable=AsyncMock)
        self.audit = audit.start()
        self.addCleanup(audit.stop)
        self.headers = {
            name: {"Authorization": f"Bearer {create_access_token(str(uid))}"}
            for name, uid in self.users.items()
        }
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture.test")
        self.addAsyncCleanup(self.client.aclose)
        self.workspace_path = f"/api/v1/workspaces/{self.workspace}"
        self.feed = f"{self.workspace_path}/operational-notifications"

    async def transfer(self, recipient="receiver", *, actor="sender", conversation=None, **kwargs):
        return await self.client.post(
            f"{self.workspace_path}/conversations/{conversation or self.conv}/transfer",
            headers=self.headers[actor], json={"assignee_id": str(self.users[recipient]), **kwargs},
        )

    async def inbox(self, user="receiver", **query):
        result = await self.client.get(self.feed, headers=self.headers[user], params=query)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers["cache-control"], "private, no-store")
        return result.json()

    async def test_private_transfer_and_idempotent_read(self):
        response = await self.transfer(note="Sensitive fixture note")
        self.assertEqual(response.status_code, 200, response.text)
        feed = await self.inbox(unread_only=True)
        self.assertEqual(feed["unread_count"], 1)
        [item] = feed["items"]
        self.assertEqual(item["event_type"], "operational.transfer")
        self.assertEqual(item["conversation_id"], str(self.conv))
        self.assertEqual(set(item), {"id", "event_type", "conversation_id", "created_at", "read_at"})
        self.assertIsNone(item["read_at"])
        read_path = f"{self.feed}/{item['id']}/read"
        for user in ("sender", "peer"):
            self.assertEqual((await self.inbox(user))["items"], [])
            self.assertEqual((await self.client.put(read_path, headers=self.headers[user])).status_code, 404)
        self.assertEqual((await self.client.get(self.feed)).status_code, 403)
        self.assertEqual((await self.client.get(self.feed, headers=self.headers["outsider"])).status_code, 403)
        other = self.feed.replace(str(self.workspace), str(self.other_workspace))
        self.assertEqual((await self.client.get(other, headers=self.headers["receiver"])).json()["items"], [])
        other_read = read_path.replace(str(self.workspace), str(self.other_workspace))
        self.assertEqual((await self.client.put(other_read, headers=self.headers["receiver"])).status_code, 404)

        legacy = f"{self.workspace_path}/notifications"
        headers = self.headers["receiver"]
        self.assertEqual((await self.client.get(legacy, headers=headers)).json()["items"], [])
        self.assertEqual((await self.client.post(f"{legacy}/read", headers=headers, json={})).status_code, 204)
        self.assertEqual((await self.inbox())["unread_count"], 1)
        self.assertEqual((await self.client.put(read_path, headers=headers)).status_code, 204)
        first_read = await self.inbox()
        self.assertEqual(first_read["unread_count"], 0)
        self.assertIsNotNone(first_read["items"][0]["read_at"])
        self.assertEqual((await self.client.put(read_path, headers=headers)).status_code, 204)
        self.assertEqual(await self.inbox(), first_read)
        self.assertEqual((await self.inbox(unread_only=True))["items"], [])

    async def test_committed_worker_events_reach_only_authorized_websockets(self):
        import uvicorn
        import websockets
        from fastapi import FastAPI
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        from app.models.conversation import Conversation, Message
        from app.models.enums import SenderType
        from app.models.webhook import WebhookEvent
        from app.websocket import handlers
        from app.websocket.events import CHANNEL, MessageChange, notify
        from app.websocket.manager import ConnectionManager
        from app.websocket.relay import run_event_relay

        message_id, webhook_id = uuid4(), uuid4()
        async with self.sessions.begin() as db:
            conversation = await db.get(Conversation, self.conv)
            db.add(Message(
                id=message_id, workspace_id=self.workspace, conversation_id=self.conv,
                sender_id=conversation.contact_id, sender_type=SenderType.contact, attachments=[{"ready": False}],
                content="Fixture", type="file",
            ))
            db.add(WebhookEvent(id=webhook_id, workspace_id=self.workspace, channel_account_id=conversation.channel_account_id,
                                provider="meta_cloud"))

        media_worker = """
import sys
from unittest.mock import patch
from app.workers.tasks.media import _store_message_attachment
workspace, message = sys.argv[1:]
with patch("app.workers.tasks.media.upload_file"), patch(
    "app.workers.tasks.media.generate_presigned_url", return_value="https://files.example.invalid/fixture.pdf"
):
    _store_message_attachment(workspace, message, 0, f"{workspace}/{message}/fixture.pdf",
                              "crm-media", b"synthetic", "application/pdf")
"""
        replay_worker = """
import sys
from unittest.mock import patch
from uuid import UUID
from app.models.conversation import Message
from app.workers.tasks.webhook import process_webhook_event

async def persisted(session, account, event):
    stored = await session.get(Message, UUID(sys.argv[2]))
    stored.content = "Fixture reprocessada"
    return stored

from app.channels.base import NormalizedEvent
event = NormalizedEvent("message.received", "whatsapp", "meta_cloud", "", "", "inbound",
                        "text", "demo", "5500000000000", "Fixture", "0", "customer")
with patch("app.channels.whatsapp.meta_cloud.MetaCloudAdapter.parse_webhook", return_value=[event]), patch(
    "app.workers.tasks.webhook.persist_normalized_event", side_effect=persisted
):
    process_webhook_event.run(sys.argv[1])
"""

        async def worker(program, *arguments):
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-c", program, *map(str, arguments),
                env={**os.environ, "DATABASE_URL": self.url}, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, error = await asyncio.wait_for(process.communicate(), 20)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            self.assertEqual(process.returncode, 0, error.decode(errors="replace"))

        rooms = ConnectionManager()
        engine = create_async_engine(self.url, pool_pre_ping=True)
        self.addAsyncCleanup(engine.dispose)
        app = FastAPI()
        app.include_router(handlers.router)
        wire = socket.socket()
        self.addCleanup(wire.close)
        wire.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", ws="websockets"))
        port = wire.getsockname()[1]

        async def no_event(ws):
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.15)

        async def event(ws, kind):
            received = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(received["type"], kind)
            return received

        with (patch.object(handlers, "AsyncSessionLocal", self.sessions),
              patch.object(handlers, "manager", rooms),
              patch.object(handlers, "mark_agent_active", new_callable=AsyncMock)):
            web_task = asyncio.create_task(server.serve(sockets=[wire]))
            relay_task = None
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        await asyncio.sleep(0.02)
                async with AsyncExitStack() as clients:
                    async def connect(workspace, user):
                        token = self.headers[user]["Authorization"].removeprefix("Bearer ")
                        return await clients.enter_async_context(websockets.connect(f"ws://127.0.0.1:{port}/ws/{workspace}?token={token}"))

                    sender = await connect(self.workspace, "sender")
                    receiver = await connect(self.workspace, "receiver")
                    other = await connect(self.other_workspace, "receiver")
                    relay_task = asyncio.create_task(run_event_relay(engine, rooms, self.sessions))
                    for ws in (sender, receiver, other):
                        await event(ws, "workspace.resync")

                    async with self.sessions() as db:
                        await db.execute(notify(MessageChange(
                            type="message.updated", workspace_id=self.workspace,
                            conversation_id=self.conv, message_id=message_id,
                        )))
                        await no_event(sender)
                        await db.rollback()
                    await no_event(sender)
                    await worker(media_worker, self.workspace, message_id)
                    self.assertEqual(await event(sender, "message.updated"), {
                        "type": "message.updated", "conversation_id": str(self.conv), "message_id": str(message_id),
                    })
                    async with self.sessions() as db:
                        self.assertTrue((await db.get(Message, message_id)).attachments[0]["ready"])
                    await no_event(receiver)
                    await no_event(other)

                    self.assertEqual((await self.transfer()).status_code, 200)
                    self.assertEqual(await event(receiver, "operational.updated"), {"type": "operational.updated"})
                    [receipt] = (await self.inbox())["items"]
                    self.assertEqual((await self.client.put(f"{self.feed}/{receipt['id']}/read",
                                                           headers=self.headers["receiver"])).status_code, 204)
                    await event(receiver, "operational.updated")
                    await no_event(sender)
                    await no_event(other)

                    await worker(replay_worker, webhook_id, message_id)
                    self.assertEqual((await event(receiver, "message.new"))["message_id"], str(message_id))
                    await event(receiver, "conversation.updated")
                    async with self.sessions() as db:
                        self.assertEqual((await db.get(Message, message_id)).content, "Fixture reprocessada")
                    await no_event(sender)

                    async with self.sessions.begin() as db:
                        disconnected = await db.scalar(text("""
                            SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                            WHERE pid <> pg_backend_pid() AND datname = current_database()
                                AND split_part(query, ' ', 1) = 'LISTEN' AND query LIKE :channel
                        """), {"channel": f"%{CHANNEL}%"})
                        self.assertIs(disconnected, True)
                    await event(receiver, "workspace.resync")
                    await receiver.send("ping")
                    self.assertEqual(await asyncio.wait_for(receiver.recv(), 5), "pong")
            finally:
                if relay_task is not None:
                    relay_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await relay_task
                server.should_exit = True
                await asyncio.wait_for(web_task, 6)

    async def test_revocation_and_participant_access(self):
        from app.models.conversation import ConversationParticipant

        self.assertEqual((await self.transfer()).status_code, 200)
        [item] = (await self.inbox())["items"]
        self.assertEqual((await self.transfer("peer", actor="receiver")).status_code, 200)
        self.assertEqual((await self.inbox())["unread_count"], 0)
        self.assertEqual((await self.inbox())["items"], [])
        response = await self.client.put(f"{self.feed}/{item['id']}/read", headers=self.headers["receiver"])
        self.assertEqual(response.status_code, 404)
        self.assertEqual((await self.transfer(actor="receiver")).status_code, 404)
        async with self.sessions.begin() as db:
            db.add(ConversationParticipant(
                workspace_id=self.workspace, conversation_id=self.conv, user_id=self.users["receiver"],
            ))
        self.assertEqual((await self.inbox())["items"], [item])

    async def test_transfer_checks_access_after_locking_a_cached_conversation(self):
        from fastapi import HTTPException
        from app.models.conversation import Conversation
        from app.schemas.conversation import ConversationTransfer
        from app.services.conversation_service import transfer_conversation

        async with self.sessions() as stale_session:
            cached = await stale_session.get(Conversation, self.conv)
            self.assertEqual(cached.assignee_id, self.users["sender"])
            self.assertEqual((await self.transfer()).status_code, 200)
            with self.assertRaises(HTTPException) as error:
                await transfer_conversation(
                    stale_session, self.workspace, self.conv,
                    ConversationTransfer(assignee_id=self.users["peer"]), self.users["sender"],
                )
            self.assertEqual(error.exception.status_code, 404)
        self.assertEqual((await self.inbox())["unread_count"], 1)

    async def test_manual_assignment_retry_and_invalid_targets(self):
        path = f"{self.workspace_path}/conversations/{self.public_conv}"
        headers = self.headers["sender"]
        for recipient, status in (("outsider", 400), ("receiver", 200), ("receiver", 200)):
            result = await self.client.patch(path, headers=headers, json={"assignee_id": str(self.users[recipient])})
            self.assertEqual(result.status_code, status, result.text)
        [item] = (await self.inbox())["items"]
        self.assertEqual(item["event_type"], "operational.assignment")
        self.assertEqual(item["conversation_id"], str(self.public_conv))
        self.assertEqual((await self.transfer("outsider")).status_code, 400)
        self.assertEqual((await self.transfer(actor="peer")).status_code, 404)
        self.assertEqual((await self.inbox())["items"], [item])

    async def test_concurrent_repeat_transfer_and_pagination(self):
        responses = await asyncio.gather(
            self.transfer(conversation=self.public_conv), self.transfer(conversation=self.public_conv),
        )
        self.assertEqual([result.status_code for result in responses], [200, 200])
        self.assertEqual((await self.inbox())["unread_count"], 1)
        self.assertEqual((await self.transfer()).status_code, 200)
        first = await self.inbox(page_size=1)
        second = await self.inbox(page_size=1, page=2)
        self.assertEqual(first["unread_count"], 2)
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])

    async def test_automatic_handoff_and_rollback(self):
        from app.models.conversation import Conversation
        from app.services.sla_service import assign_conversation_if_needed

        async def handoff(db):
            conversation = await db.get(Conversation, self.public_conv)
            _, assigned, _ = await assign_conversation_if_needed(db, conversation, method="flow_handoff")
            self.assertTrue(assigned)

        async with self.sessions() as db:
            await handoff(db)
            self.assertEqual((await self.inbox())["items"], [])
            await db.rollback()
        self.assertEqual((await self.inbox())["items"], [])
        async with self.sessions.begin() as db:
            await handoff(db)
        [item] = (await self.inbox())["items"]
        self.assertEqual(item["event_type"], "operational.transfer")
        self.assertEqual(item["conversation_id"], str(self.public_conv))

    async def test_manual_dispatch_requires_access_to_an_unassigned_private_conversation(self):
        from app.models.conversation import Conversation, ConversationParticipant

        async with self.sessions.begin() as db:
            conv = await db.get(Conversation, self.conv)
            conv.assignee_id = None

        path = f"{self.workspace_path}/sla/assign-next"
        headers = self.headers["peer"]
        body = {"conversation_id": str(self.conv)}
        denied = await self.client.post(path, headers=headers, json=body)
        self.assertEqual(denied.status_code, 404, denied.text)
        self.assertEqual((await self.inbox())["items"], [])

        async with self.sessions.begin() as db:
            db.add(ConversationParticipant(
                workspace_id=self.workspace, conversation_id=self.conv, user_id=self.users["peer"],
            ))
        assigned = await self.client.post(path, headers=headers, json=body)
        self.assertEqual(assigned.status_code, 200, assigned.text)
        [item] = (await self.inbox())["items"]
        self.assertEqual(item["event_type"], "operational.assignment")
        self.assertEqual(item["conversation_id"], str(self.conv))
