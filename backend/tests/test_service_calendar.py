"""Synthetic calendar API checks with a disposable local PostgreSQL cluster."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.service_operations import router
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.base import Base
from app.models.channel import ChannelAccount
from app.models.contact import Contact
from app.models.conversation import Conversation, ConversationParticipant
from app.models.enums import ChannelType, WorkspaceRole
from app.models.service_operations import ServiceAppointment
from app.services.service_operations import flow_observations
from app.models.workspace import User, UserWorkspaceMembership, Workspace


@unittest.skipUnless(os.getenv("RUN_CRM_CALENDAR_PG") == "1", "requires disposable local PostgreSQL")
class CalendarTests(unittest.IsolatedAsyncioTestCase):
    start = datetime(2030, 12, 12, 3, tzinfo=timezone.utc)
    end = start + timedelta(days=1)

    @classmethod
    def setUpClass(cls):
        bin_dir = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))
        initdb = shutil.which("initdb") or bin_dir / "initdb.exe"
        pg_ctl = shutil.which("pg_ctl") or bin_dir / "pg_ctl.exe"
        if not Path(initdb).is_file() or not Path(pg_ctl).is_file():
            raise unittest.SkipTest("PostgreSQL initdb and pg_ctl are required")
        directory = TemporaryDirectory(prefix="crm-calendar-pg-")
        cls.addClassCleanup(directory.cleanup)
        cluster = Path(directory.name) / "data"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subprocess.run([initdb, "-D", cluster, "-U", "fixture", "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run([pg_ctl, "-D", cluster, "-l", Path(directory.name) / "postgres.log", "-o",
                        f"-h 127.0.0.1 -p {port}", "-w", "start"], check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(subprocess.run, [pg_ctl, "-D", cluster, "-m", "fast", "-w", "stop"],
                            check=True, stdout=subprocess.DEVNULL)
        cls.url = f"postgresql+asyncpg://fixture@127.0.0.1:{port}/postgres"
        asyncio.run(cls.seed())

    @classmethod
    async def seed(cls):
        engine = create_async_engine(cls.url)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with async_sessionmaker(engine)() as db:
                cls.workspace, cls.other_workspace = uuid4(), uuid4()
                cls.viewer, cls.agent, cls.outsider = uuid4(), uuid4(), uuid4()
                cls.visible, cls.private, cls.assigned, cls.hidden = (uuid4() for _ in range(4))
                group_flag, group_jid, corrupt, cross_channel, external = (uuid4() for _ in range(5))
                contact, other_contact, channel, other_channel = (uuid4() for _ in range(4))
                db.add_all([
                    Workspace(id=cls.workspace, name="Fixture", slug="fixture"),
                    Workspace(id=cls.other_workspace, name="Other", slug="other"),
                    User(id=cls.viewer, name="Pessoa A", email="a@example.test", password_hash="fixture"),
                    User(id=cls.agent, name="Pessoa B", email="b@example.test", password_hash="fixture"),
                    User(id=cls.outsider, name="Pessoa C", email="c@example.test", password_hash="fixture"),
                ])
                await db.flush()
                db.add_all([
                    UserWorkspaceMembership(workspace_id=cls.workspace, user_id=cls.viewer, role=WorkspaceRole.admin),
                    UserWorkspaceMembership(workspace_id=cls.workspace, user_id=cls.agent),
                    UserWorkspaceMembership(workspace_id=cls.other_workspace, user_id=cls.outsider),
                    ChannelAccount(id=channel, workspace_id=cls.workspace, channel_type=ChannelType.whatsapp, display_name="Fixture"),
                    ChannelAccount(id=other_channel, workspace_id=cls.other_workspace, channel_type=ChannelType.whatsapp, display_name="Other"),
                    Contact(id=contact, workspace_id=cls.workspace, name="Fixture"),
                    Contact(id=other_contact, workspace_id=cls.other_workspace, name="Other"),
                ])
                await db.flush()
                for conversation, data in [
                    (cls.visible, {"channel_meta": {"is_group": False, "group_jid": None}}),
                    (cls.assigned, {"is_private": True, "assignee_id": cls.viewer}),
                    (cls.private, {"is_private": True, "assignee_id": cls.agent}),
                    (cls.hidden, {"is_private": True, "assignee_id": cls.agent}),
                    (group_flag, {"channel_meta": {"is_group": True}}),
                    (group_jid, {"channel_meta": {"group_jid": "fixture@g.us"}}),
                    (corrupt, {}),
                    (cross_channel, {"channel_account_id": other_channel}),
                    (external, {"workspace_id": cls.other_workspace, "contact_id": other_contact,
                                "channel_account_id": other_channel}),
                ]:
                    fields = {"workspace_id": cls.workspace, "contact_id": contact, "channel_account_id": channel}
                    db.add(Conversation(id=conversation, **(fields | data)))
                await db.flush()
                db.add_all([
                    ConversationParticipant(workspace_id=cls.workspace, conversation_id=cls.private, user_id=cls.viewer),
                    ConversationParticipant(workspace_id=cls.other_workspace, conversation_id=cls.hidden, user_id=cls.viewer),
                ])

                def appointment(title, protocol, hour, agent=None, **changes):
                    starts = cls.start + timedelta(hours=hour)
                    fields = dict(workspace_id=cls.workspace, contact_id=contact, title=title,
                                  agent_id=agent or cls.agent, starts_at=starts, ends_at=starts + timedelta(hours=1))
                    db.add(ServiceAppointment(conversation_id=protocol, **(fields | changes)))

                appointment("Encerrado no início", cls.visible, -1)
                appointment("Sobreposição", cls.visible, -0.5)
                appointment("Participante", cls.private, 1, id=UUID(int=1))
                appointment("Atribuído", cls.assigned, 1, agent=cls.viewer, id=UUID(int=2))
                appointment("Oculto", cls.hidden, 3, agent=cls.viewer)
                appointment("Grupo", group_flag, 3)
                appointment("JID", group_jid, 3)
                appointment("Contato divergente", corrupt, 3, contact_id=other_contact)
                appointment("Canal divergente", cross_channel, 3)
                appointment("Outro workspace", external, 3, workspace_id=cls.other_workspace, contact_id=other_contact)
                appointment("Responsável removido", cls.visible, 4, agent=cls.outsider)
                appointment("Cancelado", cls.visible, 5, cancelled_at=cls.start)
                appointment("Aberto no fim", cls.visible, 24)
                await db.commit()
        finally:
            await engine.dispose()

    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v1")
        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def fixture_db():
            async with self.sessions() as session:
                yield session
                await session.commit()

        self.app.dependency_overrides[get_db] = fixture_db
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        self.base = f"/api/v1/workspaces/{self.workspace}/service-operations/calendar"
        self.query = {"starts_at": "2030-12-12T00:00:00-03:00", "ends_at": "2030-12-13T00:00:00-03:00"}

    def acting_as(self, user_id):
        self.app.dependency_overrides[get_current_user] = lambda: User(id=user_id)

    async def test_lists_only_visible_individual_protocols_and_minimal_fields(self):
        self.acting_as(self.viewer)
        response = await self.client.get(self.base, params=self.query)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        items = response.json()["items"]
        self.assertEqual([item["title"] for item in items],
                         ["Sobreposição", "Participante", "Atribuído", "Responsável removido"])
        self.assertEqual([item["conversation_id"] for item in items],
                         [str(self.visible), str(self.private), str(self.assigned), str(self.visible)])
        self.assertEqual([item["agent_name"] for item in items], ["Pessoa B", "Pessoa B", "Pessoa A", None])
        self.assertEqual(set(items[0]), {"id", "conversation_id", "title", "agent_id", "agent_name", "starts_at", "ends_at"})

    async def test_agent_filter_applies_before_stable_pagination(self):
        self.acting_as(self.viewer)
        params = self.query | {"agent_id": str(self.agent), "limit": 1}
        first = (await self.client.get(self.base, params=params)).json()
        self.assertEqual([item["title"] for item in first["items"]], ["Sobreposição"])
        self.assertEqual(first["next_offset"], 1)
        second = (await self.client.get(self.base, params=params | {"offset": first["next_offset"]})).json()
        self.assertEqual([item["title"] for item in second["items"]], ["Participante"])
        self.assertIsNone(second["next_offset"])
        tie = (await self.client.get(self.base, params=self.query | {"offset": 1, "limit": 2})).json()
        self.assertEqual([item["title"] for item in tie["items"]], ["Participante", "Atribuído"])

    async def test_requires_authentication_and_membership(self):
        self.assertIn((await self.client.get(self.base, params=self.query)).status_code, (401, 403))
        self.acting_as(self.outsider)
        self.assertEqual((await self.client.get(self.base, params=self.query)).status_code, 403)
        self.acting_as(self.viewer)
        self.assertEqual((await self.client.get(self.base.replace(str(self.workspace), str(self.other_workspace)),
                                                params=self.query)).status_code, 403)

    async def test_validates_period_and_preserves_existing_route(self):
        self.acting_as(self.viewer)
        for changes in ({"starts_at": "2030-12-12T00:00:00"}, {"starts_at": "1928289600"},
                        {"starts_at": self.query["ends_at"]}, {"ends_at": "2031-05-01T00:00:00Z"}):
            with self.subTest(changes=changes):
                response = await self.client.get(self.base, params=self.query | changes)
                self.assertEqual(response.status_code, 422, response.text)
        old_path = f"/api/v1/workspaces/{self.workspace}/conversations/{self.visible}/service-operations/appointments"
        response = await self.client.get(old_path, params={"active_only": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("Cancelado", {item["title"] for item in response.json()})


    async def test_erp_binding_rejects_invalid_deliveries_and_controls_flow_context(self):
        path = f"/api/v1/workspaces/{self.workspace}/conversations/{self.visible}/service-operations"
        settings = {"service_name": "Manutenção da loja", "external_ref": "OS-25", "publish_to_flow": True}
        self.acting_as(self.agent)
        self.assertEqual((await self.client.put(path + "/erp", json=settings)).status_code, 403)
        self.acting_as(self.viewer)
        private_path = path.replace(str(self.visible), str(self.assigned))
        self.assertEqual((await self.client.put(private_path + "/erp", json=settings)).status_code, 409)
        self.assertEqual((await self.client.put(path + "/status", json={
            "service_name": "Registro da equipe", "status": "operational", "publish_to_flow": True,
        })).status_code, 200)
        linked = await self.client.put(path + "/erp", json=settings)
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual(linked.headers["Cache-Control"], "private, no-store")
        result = linked.json()
        token, webhook = result["token"], result["path"]
        headers = {"Authorization": f"Bearer {token}"}
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        event = {"status": "degraded", "external_ref": "OS-25", "observed_at": recent.isoformat()}
        cross_workspace = webhook.replace(str(self.workspace), str(self.other_workspace))
        self.assertEqual((await self.client.post(cross_workspace, headers=headers, json=event)).status_code, 403)
        self.assertEqual((await self.client.post(webhook, json=event)).status_code, 403)
        self.assertEqual((await self.client.post(webhook, headers=headers,
                                                json=event | {"external_ref": "OS-26"})).status_code, 409)
        self.assertEqual((await self.client.post(webhook, headers=headers,
                                                json=event | {"observed_at": recent.date().isoformat()})).status_code, 422)

        async def observation():
            async with self.sessions() as db:
                conversation = await db.get(Conversation, self.visible)
                return (await flow_observations(db, conversation, {"service_operational"}))["service_operational"]

        self.assertIsNone(await observation())  # Manual status cannot replace a pending ERP signal.
        old_event = event | {"observed_at": (recent - timedelta(days=2)).isoformat()}
        self.assertEqual((await self.client.post(webhook, headers=headers, json=old_event)).status_code, 204)
        self.assertIsNone(await observation())
        first, duplicate = await asyncio.gather(
            self.client.post(webhook, headers=headers, json=event),
            self.client.post(webhook, headers=headers, json=event),
        )
        self.assertEqual([first.status_code, duplicate.status_code], [204, 204])
        self.assertIs(await observation(), False)
        self.assertEqual((await self.client.post(webhook, headers=headers, json=event | {"status": "operational"})).status_code, 409)
        self.assertEqual((await self.client.post(webhook, headers=headers, json=old_event)).status_code, 204)
        panel = (await self.client.get(path)).json()
        self.assertEqual(panel["erp_service"]["status"], "degraded")
        self.assertEqual(panel["service_status"]["status"], "operational")
        self.assertNotIn(token, str(panel))
        self.assertNotIn("token_hash", str(panel))
        history = (await self.client.get(path + "/history")).json()
        observed = [row for row in history if row["action"] == "erp_service_observed"]
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["source"], "erp_webhook")

        muted = await self.client.put(path + "/erp", json=settings | {"publish_to_flow": False})
        self.assertIsNone(muted.json()["token"])
        self.assertIsNone(await observation())
        rotated = (await self.client.put(path + "/erp", json=settings | {"rotate_token": True})).json()["token"]
        self.assertNotEqual(token, rotated)
        self.assertEqual((await self.client.post(webhook, headers=headers, json=event)).status_code, 403)
        new_headers = {"Authorization": f"Bearer {rotated}"}
        self.assertEqual((await self.client.post(webhook, headers=new_headers, json=event)).status_code, 204)

        self.assertEqual((await self.client.delete(path + "/erp")).status_code, 204)
        self.assertEqual((await self.client.post(webhook, headers=new_headers, json=event)).status_code, 403)
        self.assertIs(await observation(), True)
