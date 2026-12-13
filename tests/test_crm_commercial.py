"""Commercial API and migration checks on a disposable loopback PostgreSQL cluster."""

import asyncio
import os
from pathlib import Path
import sys
import unittest
from uuid import uuid4


BACKEND = Path(__file__).resolve().parents[1] / "backend"


@unittest.skipUnless(os.getenv("CRM_COMMERCIAL_TEST_URL"), "requires disposable loopback PostgreSQL")
class CommercialTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url
        from unittest.mock import patch

        url = make_url(os.environ["CRM_COMMERCIAL_TEST_URL"])
        if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1":
            raise RuntimeError("Use a disposable PostgreSQL server on 127.0.0.1")
        admin = create_engine(url.set(drivername="postgresql+psycopg2"), isolation_level="AUTOCOMMIT")
        cls.addClassCleanup(admin.dispose)
        database = "crm_commercial_test_" + uuid4().hex
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database}"'))

        def drop_database():
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{database}" WITH (FORCE)'))

        cls.addClassCleanup(drop_database)
        cls.db_url = url.set(drivername="postgresql+asyncpg", database=database)
        env = patch.dict(os.environ, {"DATABASE_URL": cls.db_url.render_as_string(hide_password=False)})
        env.start()
        cls.addClassCleanup(env.stop)
        sys.path.insert(0, str(BACKEND))
        cls.addClassCleanup(sys.path.remove, str(BACKEND))
        config = Config(str(BACKEND / "alembic.ini"))
        config.set_main_option("script_location", str(BACKEND / "migrations"))
        cls.migrations = config
        # Start at head so later dependencies from metadata-based historical revisions
        # are removed by their matching downgrade before testing the commercial base.
        command.upgrade(config, "head")
        command.downgrade(config, "202612100001")
        command.upgrade(config, "head")
        command.downgrade(config, "202612110014")
        command.upgrade(config, "head")
        from app.core.config import settings

        secret = patch.object(settings, "secret_key", uuid4().hex + uuid4().hex)
        secret.start()
        cls.addClassCleanup(secret.stop)

    async def asyncSetUp(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.api.v1.commercial import router
        from app.core.database import get_db
        from app.core.security import create_access_token
        from app.models.channel import ChannelAccount
        from app.models.contact import Contact
        from app.models.conversation import Conversation, ConversationParticipant
        from app.models.enums import ChannelType, WorkspaceRole
        from app.models.workspace import User, UserWorkspaceMembership, Workspace

        engine = create_async_engine(self.db_url)
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as db:
            workspace = Workspace(id=uuid4(), name="Fixture", slug=uuid4().hex)
            other = Workspace(id=uuid4(), name="Other", slug=uuid4().hex)
            users = {
                role: User(id=uuid4(), name=role, email=f"{uuid4().hex}@example.invalid", password_hash="fixture")
                for role in ("admin", "assignee", "participant", "peer", "outsider")
            }
            db.add_all([workspace, other, *users.values()])
            await db.flush()
            accounts = [
                ChannelAccount(id=uuid4(), workspace_id=item.id, channel_type=ChannelType.live_chat, display_name="Fixture")
                for item in (workspace, other)
            ]
            contacts = [
                Contact(id=uuid4(), workspace_id=item.id, name="Synthetic contact")
                for item in (workspace, other)
            ]
            db.add_all([*accounts, *contacts])
            for name, user in users.items():
                db.add(UserWorkspaceMembership(
                    user_id=user.id, workspace_id=other.id if name == "outsider" else workspace.id,
                    role=WorkspaceRole.admin if name in {"admin", "outsider"} else WorkspaceRole.agent,
                ))
            await db.flush()
            conv = Conversation(id=uuid4(), workspace_id=workspace.id, channel_account_id=accounts[0].id,
                                contact_id=contacts[0].id, is_private=True, assignee_id=users["assignee"].id)
            bad_contact = Conversation(id=uuid4(), workspace_id=workspace.id, channel_account_id=accounts[0].id,
                                        contact_id=contacts[1].id)
            sibling = Conversation(id=uuid4(), workspace_id=workspace.id, channel_account_id=accounts[0].id,
                                   contact_id=contacts[0].id)
            other_conversation = Conversation(id=uuid4(), workspace_id=other.id, channel_account_id=accounts[1].id,
                                              contact_id=contacts[1].id)
            db.add_all([conv, bad_contact, sibling, other_conversation])
            await db.flush()
            db.add(ConversationParticipant(workspace_id=workspace.id, conversation_id=conv.id,
                                           user_id=users["participant"].id))
        self.users = users
        self.base = f"/api/v1/workspaces/{workspace.id}"
        self.other = f"/api/v1/workspaces/{other.id}"
        self.conv = f"/conversations/{conv.id}"
        self.sibling = f"/conversations/{sibling.id}"
        self.other_conversation = f"/conversations/{other_conversation.id}"
        self.bad_contact = f"/conversations/{bad_contact.id}"
        self.contact_id = str(contacts[0].id)
        self.sessions = sessions
        self.tokens = {role: create_access_token(str(user.id)) for role, user in users.items()}

        async def fixture_db():
            async with sessions.begin() as db:
                yield db

        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[get_db] = fixture_db
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)

    async def call(self, method, path, *, who="assignee", other=False, **kwargs):
        return await self.client.request(
            method, (self.other if other else self.base) + path,
            headers={"Authorization": f"Bearer {self.tokens[who]}"} if who else {}, **kwargs,
        )

    async def stage(self, name="Proposta", *, other=False, **config):
        result = await self.call("POST", "/lead-stages", other=other,
                                 who="outsider" if other else "admin", json={"name": name, **config})
        self.assertEqual(result.status_code, 201, result.text)
        return result.json()["id"]

    async def test_scoped_stage_configuration_and_idempotent_creation(self):
        stage = await self.stage(position=20)
        other_stage = await self.stage(other=True)
        unauthorized = await self.call("GET", "/lead-stages", who=None)
        self.assertIn(unauthorized.status_code, {401, 403})
        self.assertIn("Autenticação", unauthorized.json()["detail"])
        self.assertEqual((await self.call("POST", "/lead-stages", json={"name": "Negado"})).status_code, 403)
        duplicate_stage = await self.call("POST", "/lead-stages", who="admin", json={"name": "proposta"})
        self.assertEqual(duplicate_stage.status_code, 409)
        self.assertIn("Já existe", duplicate_stage.json()["detail"])
        renamed = await self.call("PATCH", f"/lead-stages/{stage}", who="admin",
                                  json={"name": "Qualificado", "position": 5})
        self.assertEqual((renamed.json()["name"], renamed.json()["position"]), ("Qualificado", 5))
        self.assertEqual((await self.call("POST", self.conv + "/lead", json={"stage_id": other_stage})).status_code, 422)
        self.assertEqual((await self.call("POST", self.conv + "/lead", json={
            "owner_id": str(self.users["outsider"].id),
        })).status_code, 422)
        self.assertEqual((await self.call("POST", self.bad_contact + "/lead", json={})).status_code, 404)
        self.assertEqual((await self.call("POST", self.conv + "/lead", json={
            "contact_id": str(uuid4()),
        })).status_code, 422)
        self.assertEqual((await self.call("POST", self.conv + "/lead", json={
            "interest_value_cents": 1.5,
        })).status_code, 422)

        first, second = await asyncio.gather(*(
            self.call("POST", self.conv + "/lead", json={
                "stage_id": stage, "interest_value_cents": 12500, "source": "indicacao",
            }) for _ in range(2)
        ))
        self.assertEqual(sorted([first.status_code, second.status_code]), [200, 201])
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(first.json()["contact_id"], self.contact_id)
        self.assertEqual(first.json()["contact_name"], "Synthetic contact")
        self.assertEqual(first.json()["interest_value_cents"], 12500)
        self.assertEqual((await self.call("GET", self.conv + "/lead", who="participant")).status_code, 200)
        self.assertEqual((await self.call("GET", self.conv + "/lead", who="admin")).status_code, 404)
        self.assertEqual((await self.call("GET", "/leads", who="peer")).json(), [])
        self.assertEqual((await self.call("GET", "/leads", who="outsider")).status_code, 403)
        self.assertEqual((await self.call("GET", "/leads/" + first.json()["id"],
                                          who="outsider", other=True)).status_code, 404)

    async def test_board_totals_search_and_cursor_cover_all_visible_leads(self):
        from datetime import datetime, timedelta, timezone
        from uuid import UUID

        from app.models.commercial import Lead
        from app.models.contact import Contact
        from app.models.conversation import Conversation

        stage = await self.stage()
        archived = await self.stage("Etapa antiga")
        foreign = await self.stage(other=True)
        private = await self.call("POST", self.conv + "/lead", json={"stage_id": stage, "interest_value_cents": 999999})
        self.assertEqual(private.status_code, 201)
        other_lead = await self.call("POST", self.other_conversation + "/lead", who="outsider", other=True,
                                     json={"stage_id": foreign, "interest_value_cents": 500000})
        self.assertEqual(other_lead.status_code, 201)
        closed = await self.call("POST", self.sibling + "/lead", json={"stage_id": archived, "interest_value_cents": 190000})
        self.assertEqual(closed.status_code, 201)
        self.assertEqual((await self.call("PATCH", "/leads/" + closed.json()["id"], json={"outcome": "won"})).status_code, 200)
        self.assertEqual((await self.call("PATCH", f"/lead-stages/{archived}", who="admin", json={"active": False})).status_code, 200)
        now = datetime(2026, 12, 13, 12, 0, 0, 123456, tzinfo=timezone.utc)
        async with self.sessions.begin() as db:
            sibling = await db.get(Conversation, UUID(self.sibling.rsplit("/", 1)[-1]))
            contacts = [
                Contact(id=uuid4(), workspace_id=sibling.workspace_id,
                        name="Clínica 100% Norte" if index == 204 else f"Contato {index}")
                for index in range(205)
            ]
            db.add_all(contacts)
            await db.flush()
            conversations = [
                Conversation(id=uuid4(), workspace_id=sibling.workspace_id,
                             channel_account_id=sibling.channel_account_id, contact_id=contact.id)
                for contact in contacts
            ]
            db.add_all(conversations)
            await db.flush()
            db.add_all([
                Lead(workspace_id=sibling.workspace_id, conversation_id=conv.id, stage_id=UUID(stage),
                     interest_value_cents=2**53 - 1 if index < 2 else 350,
                     updated_at=now - timedelta(days=int(index == 204)))
                for index, conv in enumerate(conversations)
            ])

        result = await self.call("GET", "/leads/board", who="peer", params={"outcome": "open", "limit": 20})
        self.assertEqual(result.status_code, 200, result.text)
        column, = result.json()
        self.assertEqual((column["stage_id"], column["count"], column["total_cents"]),
                         (stage, 205, str(2 * (2**53 - 1) + 203 * 350)))
        self.assertEqual(len(column["leads"]), 20)
        self.assertNotIn("Clínica 100% Norte", [lead["contact_name"] for lead in column["leads"]])
        assignee = (await self.call("GET", "/leads/board", params={"outcome": "open"})).json()
        self.assertEqual(assignee[0]["count"], 206)
        participant = (await self.call("GET", "/leads/board", who="participant", params={"outcome": "open"})).json()
        self.assertEqual(participant[0]["count"], 206)
        self.assertEqual((await self.call("GET", "/leads/board", who="outsider")).status_code, 403)

        leads = column["leads"]
        while len(leads) < column["count"]:
            last = leads[-1]
            result = await self.call("GET", "/leads", who="peer", params={
                "outcome": "open", "stage_id": stage, "limit": 50,
                "cursor_updated_at": last["updated_at"], "cursor_id": last["id"],
            })
            self.assertEqual(result.status_code, 200, result.text)
            self.assertTrue(result.json())
            leads += result.json()
        self.assertEqual(len({lead["id"] for lead in leads}), 205)
        self.assertEqual(leads[-1]["contact_name"], "Clínica 100% Norte")
        searched, = (await self.call("GET", "/leads/board", who="peer", params={"q": "100% norte"})).json()
        self.assertEqual((searched["count"], searched["total_cents"]), (1, "350"))
        self.assertEqual((await self.call("GET", "/leads/board", params={"q": "%"})).json()[0]["count"], 1)
        won, = (await self.call("GET", "/leads/board", who="peer", params={"outcome": "won"})).json()
        self.assertEqual((won["stage_id"], won["count"], won["total_cents"]), (archived, 1, "190000"))
        self.assertEqual((await self.call("GET", "/leads", params={"cursor_id": last["id"]})).status_code, 422)

    async def test_outcomes_conversion_and_demands_are_separate(self):
        from uuid import UUID
        from app.models.conversation import Conversation

        initial_stage = await self.stage()
        async with self.sessions.begin() as db:
            conversation = await db.get(Conversation, UUID(self.conv.rsplit("/", 1)[1]))
            conversation.channel_meta = {"meta_referral": {"source": "ad", "source_id": "43121"}}
        lead = await self.call("POST", self.conv + "/lead", json={
            "next_action": "Retornar", "next_action_due_at": "2026-12-15T18:00:00Z",
        })
        lead_path = "/leads/" + lead.json()["id"]
        self.assertEqual((await self.call("PATCH", lead_path, who="peer", json={"outcome": "won"})).status_code, 404)
        self.assertEqual((await self.call("PATCH", lead_path, json={"outcome": "lost"})).status_code, 422)
        lost = await self.call("PATCH", lead_path, json={"outcome": "lost", "loss_reason": "Prazo"})
        self.assertEqual(lost.json()["outcome"], "lost")
        self.assertTrue(lost.json()["outcome_at"])
        repeated = await self.call("PATCH", lead_path, json={"outcome": "lost"})
        self.assertEqual(repeated.json()["outcome_at"], lost.json()["outcome_at"])
        totals = await self.call("GET", "/leads/conversion")
        self.assertEqual((totals.json()["won"], totals.json()["lost"], totals.json()["conversion_rate"]), (0, 1, 0))
        totals = await self.call("GET", "/leads/conversion", who="peer")
        self.assertEqual(totals.json()["lost"], 0)
        won = await self.call("PATCH", lead_path, json={"outcome": "won", "quote": "Proposta 42"})
        self.assertEqual(won.json()["quote"], "Proposta 42")
        self.assertIsNone(won.json()["loss_reason"])
        totals = await self.call("GET", "/leads/conversion")
        self.assertEqual((totals.json()["won"], totals.json()["lost"], totals.json()["conversion_rate"]), (1, 0, 1))
        self.assertEqual(totals.json()["by_attribution"], [{"id": "ad:43121", "label": "Anúncio 43121", "won": 1, "lost": 0}])
        later_stage = await self.stage("Pós-venda", position=1)
        self.assertEqual((await self.call("PATCH", lead_path, json={"stage_id": later_stage})).status_code, 200)
        totals = (await self.call("GET", "/leads/conversion")).json()
        self.assertEqual(totals["by_stage"], [{"id": initial_stage, "label": "Proposta", "won": 1, "lost": 0}])
        history = (await self.call("GET", lead_path + "/history", who="participant")).json()
        self.assertEqual([entry["current"]["outcome"] for entry in history], ["won", "won", "lost", "open"])
        self.assertEqual(history[0]["previous"]["stage_id"], initial_stage)
        self.assertEqual(history[0]["current"]["stage_id"], later_stage)
        self.assertEqual(history[0]["actor_name"], "assignee")
        self.assertEqual((await self.call("GET", lead_path + "/history", who="peer")).status_code, 404)
        before_outcome = await self.call("GET", "/leads/conversion", params={"to": won.json()["outcome_at"]})
        self.assertEqual(before_outcome.json(), {
            "won": 0, "lost": 0, "closed": 0, "conversion_rate": None, "by_stage": [], "by_attribution": [],
        })
        from_outcome = await self.call("GET", "/leads/conversion", params={"from": won.json()["outcome_at"]})
        self.assertEqual(from_outcome.json()["won"], 1)

        demand = await self.call("POST", self.conv + "/demand", json={"title": "Conferir documentos"})
        self.assertEqual(demand.status_code, 201, demand.text)
        self.assertEqual(demand.json()["contact_id"], self.contact_id)
        self.assertEqual(demand.json()["contact_name"], "Synthetic contact")
        retry = await self.call("POST", self.conv + "/demand", json={"title": "Repeated"})
        self.assertEqual(retry.status_code, 409, retry.text)
        self.assertEqual((await self.call("GET", self.conv + "/demand")).json(), demand.json())
        demand_path = "/demands/" + demand.json()["id"]
        self.assertEqual((await self.call("GET", demand_path, who="peer")).status_code, 404)
        done = await self.call("PATCH", demand_path, json={"status": "done"})
        self.assertEqual(done.json()["status"], "done")
        self.assertEqual((await self.call("GET", lead_path)).json()["outcome"], "won")

    async def test_keyed_demands_are_independent_and_scoped(self):
        from sqlalchemy import delete
        from uuid import UUID

        from app.models.commercial import Demand

        path = self.conv + "/demands"
        self.assertEqual((await self.call("GET", path)).json(), [])
        self.assertEqual((await self.call("GET", self.conv + "/demand")).status_code, 404)
        self.assertEqual((await self.call("POST", path, json={"title": "Missing key"})).status_code, 422)
        one = {"title": "Synthetic first", "idempotency_key": str(uuid4()), "due_at": "2026-12-20T12:00:00-03:00"}
        two = {"title": "Synthetic second", "idempotency_key": str(uuid4()), "description": "Independent"}
        calls = await asyncio.gather(
            self.call("POST", path, json=one),
            self.call("POST", path, json={**one, "due_at": "2026-12-20T15:00:00Z"}),
            self.call("POST", path, json=two),
        )
        self.assertEqual(sorted(item.status_code for item in calls), [200, 201, 201], [item.text for item in calls])
        first, replay, second = (item.json() for item in calls)
        self.assertEqual(first, replay)
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotIn("idempotency_key", first)
        self.assertEqual(sum(item["is_primary"] for item in (first, second)), 1)
        primary = first if first["is_primary"] else second
        secondary = second if first["is_primary"] else first

        async def remove_secondary():
            async with self.sessions.begin() as db:
                await db.execute(delete(Demand).where(Demand.id == UUID(secondary["id"])))

        self.addAsyncCleanup(remove_secondary)
        self.assertEqual((await self.call("GET", path, who="participant")).json(), [primary, secondary])
        self.assertEqual((await self.call("GET", self.conv + "/demand")).json()["id"], primary["id"])
        self.assertEqual((await self.call("POST", self.conv + "/demand", json={"title": "Legacy repeat"})).status_code, 409)
        self.assertEqual((await self.call("POST", path, json={**one, "title": "Conflict"})).status_code, 409)
        self.assertEqual((await self.call("POST", path, who="participant", json=one)).status_code, 409)
        self.assertEqual((await self.call("GET", path, who="peer")).status_code, 404)
        self.assertEqual((await self.call("GET", self.bad_contact + "/demands")).status_code, 404)
        self.assertEqual((await self.call("POST", path, who="outsider", json=one)).status_code, 403)
        self.assertEqual((await self.call("GET", path, other=True, who="outsider")).status_code, 404)
        self.assertEqual((await self.call("GET", self.sibling + "/demands")).json(), [])
        sibling = await self.call("POST", self.sibling + "/demands", json=one)
        other = await self.call("POST", self.other_conversation + "/demands", other=True, who="outsider", json=one)
        self.assertEqual((sibling.status_code, other.status_code), (201, 201))
        self.assertEqual(len({sibling.json()["id"], other.json()["id"], first["id"]}), 3)

        exact = path + "/" + secondary["id"]
        for denied_path, kwargs in [
            (exact, {"who": "peer"}),
            (exact, {"who": "outsider", "other": True}),
            (self.sibling + "/demands/" + secondary["id"], {}),
        ]:
            self.assertEqual((await self.call("PATCH", denied_path, json={"status": "done"}, **kwargs)).status_code, 404)
        invalid_owner = await self.call("PATCH", exact, json={"owner_id": str(self.users["peer"].id)})
        self.assertEqual(invalid_owner.status_code, 422)
        updated = await self.call("PATCH", exact, json={
            "title": "Updated secondary", "status": "done", "owner_id": str(self.users["participant"].id),
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["title"], "Updated secondary")
        self.assertEqual(updated.json()["status"], "done")
        self.assertFalse(updated.json()["is_primary"])
        self.assertEqual((await self.call("GET", path)).json(), [primary, updated.json()])
        self.assertEqual((await self.call("GET", "/demands/" + secondary["id"])).json()["status"], "done")
        original_body = one if secondary["id"] == first["id"] else two
        stable_replay = await self.call("POST", path, json=original_body)
        self.assertEqual((stable_replay.status_code, stable_replay.json()), (200, updated.json()))

    async def test_migration_preserves_primary_and_guards_lossy_downgrade(self):
        from alembic import command
        from sqlalchemy import text
        from uuid import UUID

        legacy_id = uuid4()
        workspace_id = UUID(self.base.rsplit("/", 1)[1])
        conversation_id = UUID(self.conv.rsplit("/", 1)[1])
        await asyncio.to_thread(command.downgrade, self.migrations, "202612120023")
        try:
            async with self.sessions.begin() as db:
                await db.execute(text("""
                    INSERT INTO demands (id, workspace_id, conversation_id, title, status)
                    VALUES (:id, :workspace, :conversation, 'Synthetic legacy record', 'in_progress')
                """), {"id": legacy_id, "workspace": workspace_id, "conversation": conversation_id})
        finally:
            await asyncio.to_thread(command.upgrade, self.migrations, "head")

        path = self.conv + "/demands"
        rows = (await self.call("GET", path)).json()
        self.assertEqual([(item["id"], item["is_primary"], item["status"]) for item in rows],
                         [(str(legacy_id), True, "in_progress")])
        created = await self.call("POST", path, json={"title": "Synthetic extra", "idempotency_key": str(uuid4())})
        self.assertEqual(created.status_code, 201, created.text)
        try:
            with self.assertRaisesRegex(RuntimeError, "Cannot downgrade multiple demands"):
                await asyncio.to_thread(command.downgrade, self.migrations, "202612120023")
            self.assertEqual((await self.call("GET", path)).json(), [*rows, created.json()])
        finally:
            async with self.sessions.begin() as db:
                await db.execute(text("DELETE FROM demands WHERE id = :id"), {"id": UUID(created.json()["id"])})

    async def test_stage_moves_private_ownership_and_current_contact(self):
        from sqlalchemy import update
        from app.models.contact import Contact

        self.assertEqual((await self.call("POST", self.conv + "/lead", json={})).status_code, 409)
        later = await self.stage("Depois", position=20)
        first = await self.stage("Antes", position=10)
        self.assertEqual([stage["id"] for stage in (await self.call("GET", "/lead-stages")).json()], [first, later])
        lead = (await self.call("POST", self.conv + "/lead", json={})).json()
        lead_path = f"/leads/{lead['id']}"
        self.assertEqual(lead["stage_id"], first)
        owner = await self.call("PATCH", lead_path, json={"owner_id": str(self.users["participant"].id)})
        self.assertEqual(owner.json()["owner_id"], str(self.users["participant"].id))
        denied = await self.call("PATCH", lead_path, json={"owner_id": str(self.users["peer"].id)})
        self.assertEqual(denied.status_code, 422)
        self.assertIn("conversa privada", denied.json()["detail"])

        await self.call("PATCH", f"/lead-stages/{later}", who="admin", json={"active": False})
        self.assertEqual((await self.call("PATCH", lead_path, json={"stage_id": later})).status_code, 422)
        await self.call("PATCH", f"/lead-stages/{later}", who="admin", json={"active": True})
        moved = await self.call("PATCH", lead_path, json={"stage_id": later})
        self.assertEqual(moved.json()["stage_id"], later)
        await self.call("PATCH", f"/lead-stages/{later}", who="admin", json={"active": False})
        self.assertEqual((await self.call("PATCH", lead_path, json={"next_action": "Confirmar"})).status_code, 200)
        async with self.sessions.begin() as db:
            await db.execute(update(Contact).where(Contact.id == self.contact_id).values(name="Renamed contact"))
        listed = await self.call("GET", "/leads", params={"stage_id": later}, who="participant")
        self.assertEqual([row["contact_name"] for row in listed.json()], ["Renamed contact"])


    async def test_group_tasks_use_exact_message_participant_and_preserve_access(self):
        from sqlalchemy import delete, select, text
        from uuid import UUID

        from app.models.channel import ChannelAccount
        from app.models.contact import ContactPhone
        from app.models.conversation import Conversation, ConversationEvent, ConversationParticipant, Message
        from app.models.enums import ChannelType, ConvEventType, MessageOrigin, SenderType, WhatsAppProvider
        from app.services.timeline_service import resolve_inbound_conversation

        path = self.conv + "/group-tasks"
        self.assertEqual((await self.call("GET", path)).status_code, 404)
        workspace_id = UUID(self.base.rsplit("/", 1)[1])
        conv_id = UUID(self.conv.rsplit("/", 1)[1])
        group_id = "120000000000000123@g.us"
        second_group = "120000000000000789@g.us"
        ids = {name: uuid4() for name in ("phone", "lid", "no_sender", "wrong_group", "outbound", "other_protocol")}
        async with self.sessions.begin() as db:
            conv = await db.get(Conversation, conv_id)
            channel = await db.get(ChannelAccount, conv.channel_account_id)
            channel.channel_type = ChannelType.whatsapp
            channel.provider = WhatsAppProvider.evolution_baileys
            conv.channel_meta = {"is_group": True, "group_jid": group_id}
            db.add_all([
                ContactPhone(workspace_id=workspace_id, contact_id=conv.contact_id, phone=group_id),
                ContactPhone(workspace_id=workspace_id, contact_id=conv.contact_id, phone=second_group),
            ])
            await db.flush()
            second_route = await resolve_inbound_conversation(
                db, workspace_id=workspace_id, channel_account_id=channel.id,
                contact_id=conv.contact_id, group_jid=second_group,
            )
            other = second_route.conversation
            self.assertNotEqual(other.id, conv.id)
            self.assertEqual(other.channel_meta["group_jid"], second_group)
            first_route = await resolve_inbound_conversation(
                db, workspace_id=workspace_id, channel_account_id=channel.id,
                contact_id=conv.contact_id, group_jid=group_id,
            )
            self.assertEqual(first_route.conversation.id, conv.id)
            for name, message_id in ids.items():
                metadata = {
                    "is_group": True,
                    "group_jid": second_group if name in {"wrong_group", "other_protocol"} else group_id,
                    "sender_name": "Rita" if name == "lid" else "João",
                }
                if name != "no_sender":
                    metadata["group_participant_id"] = "80311223344556@lid" if name == "lid" else "5563999990001@s.whatsapp.net"
                db.add(Message(
                    id=message_id, workspace_id=workspace_id, conversation_id=other.id if name == "other_protocol" else conv.id,
                    sender_id=self.users["assignee"].id if name == "outbound" else conv.contact_id,
                    sender_type=SenderType.agent if name == "outbound" else SenderType.contact,
                    origin=MessageOrigin.crm_agent if name == "outbound" else MessageOrigin.customer,
                    content="Synthetic group request", metadata_=metadata,
                ))
            other_path = f"/conversations/{other.id}"

        demand_response = await self.call("POST", self.conv + "/demand", json={"title": "Solicitações recebidas"})
        other_demand = await self.call("POST", other_path + "/demand", json={"title": "Outro protocolo"})
        self.assertEqual(demand_response.status_code, 201, demand_response.text)
        self.assertEqual(other_demand.status_code, 201, other_demand.text)
        additional = await self.call("POST", self.conv + "/demands", json={
            "title": "Demanda adicional", "idempotency_key": str(uuid4()),
        })
        self.assertEqual(additional.status_code, 201, additional.text)
        additional_id = additional.json()["id"]
        demand_id = demand_response.json()["id"]
        payload = {
            "request_id": str(uuid4()), "source_message_id": str(ids["phone"]), "title": "Conferir pedido de João",
            "demand_id": demand_id, "owner_id": str(self.users["participant"].id), "due_at": "2026-12-18T18:00:00Z",
        }
        for name in ("no_sender", "wrong_group", "outbound", "other_protocol"):
            response = await self.call("POST", path, json={**payload, "source_message_id": str(ids[name])})
            self.assertEqual(response.status_code, 422, (name, response.text))
        self.assertEqual((await self.call("POST", path, json={**payload, "participant_id": "spoofed"})).status_code, 422)
        self.assertEqual((await self.call("POST", path, json={**payload, "demand_id": other_demand.json()["id"]})).status_code, 422)
        self.assertEqual((await self.call("POST", path, json={**payload, "owner_id": str(self.users["peer"].id)})).status_code, 422)
        created, retried = await asyncio.gather(
            self.call("POST", path, json=payload), self.call("POST", path, json=payload),
        )
        self.assertEqual(sorted([created.status_code, retried.status_code]), [200, 201], (created.text, retried.text))
        task = created.json()
        self.assertEqual(task, retried.json())
        edited_retry = await self.call("POST", path, json={**payload, "title": "Outro título"})
        self.assertEqual(edited_retry.status_code, 409)
        self.assertEqual((task["participant_id"], task["participant_name"], task["demand_id"]),
                         ("5563999990001@s.whatsapp.net", "João", demand_id))
        self.assertEqual((await self.call("POST", path, json={**payload, "source_message_id": str(ids["lid"])})).status_code, 409)
        second = await self.call("POST", path, who="participant", json={
            "request_id": str(uuid4()), "source_message_id": str(ids["lid"]), "title": "Responder à solicitação da Rita",
            "demand_id": additional_id,
        })
        self.assertEqual(second.status_code, 201, second.text)
        self.assertEqual(second.json()["participant_id"], "80311223344556@lid")
        self.assertEqual((await self.call("GET", path, who="peer")).status_code, 404)
        self.assertEqual((await self.call("GET", path, who="outsider")).status_code, 403)
        task_path = path + "/" + task["id"]
        self.assertEqual((await self.call("PATCH", task_path, json={"source_message_id": str(ids["lid"])})).status_code, 422)
        done = await self.call("PATCH", task_path, who="participant", json={"status": "done"})
        self.assertEqual((done.json()["status"], done.json()["updated_by_id"]), ("done", str(self.users["participant"].id)))
        self.assertEqual((await self.call("PATCH", task_path, json={"demand_id": other_demand.json()["id"]})).status_code, 422)
        self.assertEqual((await self.call("PATCH", other_path + "/group-tasks/" + task["id"],
                                          json={"demand_id": additional_id})).status_code, 404)
        moved = await self.call("PATCH", task_path, json={"demand_id": additional_id})
        self.assertEqual((moved.status_code, moved.json()["demand_id"]), (200, additional_id))
        self.assertEqual(moved.json()["source_message_id"], str(ids["phone"]))
        self.assertEqual((await self.call("GET", path, params={"demand_id": demand_id})).json(), [])
        associated = await self.call("GET", path, params={"demand_id": additional_id})
        self.assertEqual({item["id"] for item in associated.json()}, {task["id"], second.json()["id"]})
        unlinked = await self.call("PATCH", task_path, json={"demand_id": None})
        self.assertEqual(unlinked.status_code, 200)
        self.assertIsNone(unlinked.json()["demand_id"])
        associated = await self.call("GET", path, params={"demand_id": additional_id})
        self.assertEqual([item["id"] for item in associated.json()], [second.json()["id"]])

        reloaded = await self.call("GET", path)
        self.assertEqual({item["id"] for item in reloaded.json()}, {task["id"], second.json()["id"]})
        latest = (await self.call("GET", path, params={"limit": 1})).json()[0]
        self.assertEqual(latest["id"], second.json()["id"])
        earlier = await self.call("GET", path, params={"before_at": latest["created_at"], "before_id": latest["id"]})
        self.assertEqual([item["id"] for item in earlier.json()], [task["id"]])
        async with self.sessions.begin() as db:
            audit = (await db.scalars(select(ConversationEvent).where(
                ConversationEvent.conversation_id == conv_id, ConversationEvent.type == ConvEventType.group_task_changed,
                ConversationEvent.payload["task_id"].astext == task["id"],
            ).order_by(ConversationEvent.created_at))).all()
            self.assertEqual([item.payload["status"] for item in audit], ["open", "done", "done", "done"])
            self.assertEqual([(item.payload["previous_demand_id"], item.payload["demand_id"]) for item in audit],
                             [(None, demand_id), (demand_id, demand_id),
                              (demand_id, additional_id), (additional_id, None)])
            await db.execute(delete(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conv_id,
                ConversationParticipant.user_id == self.users["participant"].id,
            ))
        self.assertEqual((await self.call("GET", path, who="participant")).status_code, 404)
        self.assertEqual((await self.call("PATCH", task_path, who="participant", json={"status": "open"})).status_code, 404)

        from alembic import command
        from app.models.commercial import Demand

        async with self.sessions.begin() as db:
            await db.execute(delete(Demand).where(Demand.id == UUID(additional_id)))
        await asyncio.to_thread(command.downgrade, self.migrations, "202612110014")
        try:
            async with self.sessions.begin() as db:
                count = await db.scalar(text(
                    "SELECT count(*) FROM conversation_events WHERE type::text = 'group_task_changed'"
                ))
                self.assertEqual(count, 0)
        finally:
            await asyncio.to_thread(command.upgrade, self.migrations, "head")
