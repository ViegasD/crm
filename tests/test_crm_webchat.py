"""Synthetic webchat HTTP checks against disposable loopback PostgreSQL."""

import os
from pathlib import Path
import sys
import unittest
from uuid import UUID, uuid4

BACKEND = Path(__file__).resolve().parents[1] / "backend"


@unittest.skipUnless(os.getenv("CRM_WEBCHAT_TEST_URL"), "requires disposable loopback PostgreSQL")
class WebchatTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url
        from unittest.mock import patch

        url = make_url(os.environ["CRM_WEBCHAT_TEST_URL"])
        if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1":
            raise RuntimeError("Use um PostgreSQL descartável em 127.0.0.1.")
        admin = create_engine(url.set(drivername="postgresql+psycopg2"), isolation_level="AUTOCOMMIT")
        cls.addClassCleanup(admin.dispose)
        database = "crm_webchat_test_" + uuid4().hex
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{database}"'))

        def cleanup():
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE "{database}" WITH (FORCE)'))

        cls.addClassCleanup(cleanup)
        cls.url = url.set(drivername="postgresql+asyncpg", database=database)
        env = patch.dict(os.environ, {"DATABASE_URL": cls.url.render_as_string(hide_password=False)})
        env.start()
        cls.addClassCleanup(env.stop)
        sys.path.insert(0, str(BACKEND))
        cls.addClassCleanup(sys.path.remove, str(BACKEND))
        config = Config(str(BACKEND / "alembic.ini"))
        config.set_main_option("script_location", str(BACKEND / "migrations"))
        command.upgrade(config, "head")
        command.downgrade(config, "202612110016")
        from datetime import datetime, timedelta, timezone
        from hashlib import sha256
        from secrets import token_urlsafe
        from app.models.channel import ChannelAccount
        from app.models.contact import Contact
        from app.models.conversation import Conversation
        from app.models.workspace import Workspace

        cls.legacy_token = token_urlsafe(32)
        cls.legacy_site = uuid4()
        workspace, channel, contact, conversation = (uuid4() for _ in range(4))
        engine = create_engine(cls.url.set(drivername="postgresql+psycopg2"))
        try:
            with engine.begin() as conn:
                records = (
                    (Workspace, {"id": workspace, "name": "Legacy fixture", "slug": uuid4().hex}),
                    (ChannelAccount, {"id": channel, "workspace_id": workspace,
                                      "channel_type": "live_chat", "display_name": "Legacy fixture"}),
                    (Contact, {"id": contact, "workspace_id": workspace, "name": "Legacy visitor"}),
                    (Conversation, {"id": conversation, "workspace_id": workspace,
                                    "channel_account_id": channel, "contact_id": contact}),
                )
                for model, row in records:
                    conn.execute(model.__table__.insert().values(**row))
                conn.execute(text("""INSERT INTO webchat_sites
                    (id, workspace_id, channel_account_id, display_name, allowed_origins, active)
                    VALUES (:site, :workspace, :channel, 'Legacy fixture', '["https://legacy.example.invalid"]', true)
                """), {"site": cls.legacy_site, "workspace": workspace, "channel": channel})
                conn.execute(text("""INSERT INTO webchat_sessions
                    (id, site_id, conversation_id, contact_id, token_hash, expires_at)
                    VALUES (:id, :site, :conversation, :contact, :hash, :expires)
                """), {"id": uuid4(), "site": cls.legacy_site, "conversation": conversation, "contact": contact,
                       "hash": sha256(cls.legacy_token.encode()).hexdigest(),
                       "expires": datetime.now(timezone.utc) + timedelta(hours=1)})
        finally:
            engine.dispose()
        command.upgrade(config, "head")

    async def asyncSetUp(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.api.v1.webchat import router
        from app.api.v1.webchat_continuity import router as continuity_router
        from app.api.v1.messages import router as inbox_router
        from app.core.database import get_db
        from app.core.dependencies import get_current_user
        from app.models.channel import ChannelAccount
        from app.models.contact import Contact
        from app.models.enums import ChannelType, WorkspaceRole
        from app.models.workspace import User, UserWorkspaceMembership, Workspace

        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with self.sessions.begin() as db:
            self.workspace = Workspace(id=uuid4(), name="Oficina de teste", slug=uuid4().hex)
            self.user = User(id=uuid4(), name="Agente sintético", email=f"{uuid4()}@example.invalid", password_hash="fixture")
            self.agent = User(id=uuid4(), name="Sem permissão de setup", email=f"{uuid4()}@example.invalid", password_hash="fixture")
            db.add_all([self.workspace, self.user, self.agent])
            await db.flush()
            self.channel = ChannelAccount(
                id=uuid4(), workspace_id=self.workspace.id, channel_type=ChannelType.live_chat, display_name="Chat sintético",
            )
            self.contact = Contact(id=uuid4(), workspace_id=self.workspace.id, name="Titular existente")
            db.add_all([
                self.channel, self.contact,
                UserWorkspaceMembership(user_id=self.user.id, workspace_id=self.workspace.id, role=WorkspaceRole.admin),
                UserWorkspaceMembership(user_id=self.agent.id, workspace_id=self.workspace.id, role=WorkspaceRole.agent),
            ])

        async def fixture_db():
            async with self.sessions() as db:
                try:
                    yield db
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

        async def fixture_actor():
            return self.actor

        self.actor = self.user
        app = FastAPI()
        self.app = app
        app.include_router(router, prefix="/api/v1")
        app.include_router(continuity_router, prefix="/api/v1")
        app.include_router(inbox_router, prefix="/api/v1")
        app.dependency_overrides.update({get_db: fixture_db, get_current_user: fixture_actor})
        self.client = AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 52123)), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        self.setup_path = f"/api/v1/workspaces/{self.workspace.id}/webchat/sites"
        self.site_data = {
            "channel_account_id": str(self.channel.id),
            "display_name": "Atendimento sintético",
            "allowed_origins": ["http://127.0.0.1:3100", "https://site.example.invalid"],
        }

    async def conversation_for(self, token):
        from hashlib import sha256
        from sqlalchemy import select
        from app.models.webchat import WebchatSession

        async with self.sessions() as db:
            return await db.scalar(select(WebchatSession.conversation_id).where(
                WebchatSession.token_hash == sha256(token.encode()).hexdigest(),
            ))

    async def site(self):
        result = await self.client.post(self.setup_path, json=self.site_data)
        self.assertEqual(result.status_code, 201, result.text)
        return "/api/v1/public/webchat/sites/" + result.json()["id"]

    async def start(self, path, **fields):
        return await self.client.post(path + "/sessions", json={"content": "Olá, atendimento!", **fields})

    async def test_legacy_widget_and_session_survive_upgrade(self):
        public = f"/api/v1/public/webchat/sites/{self.legacy_site}"
        self.assertEqual((await self.client.get(public)).json()["lead_capture_fields"], [])
        resumed = await self.client.get(public + "/messages", headers={"Authorization": "Bearer " + self.legacy_token})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual((await self.start(public)).status_code, 201)

    async def test_lead_capture_consent_scope_and_opening_retries(self):
        import asyncio
        from secrets import token_urlsafe
        from sqlalchemy import func, select
        from app.models.commercial import Lead, LeadStage
        from app.models.contact import ContactCustomAttribute, ContactEmail, ContactPhone
        from app.models.conversation import Conversation, Message
        from app.models.workspace import Workspace

        email, phone = "existing@example.invalid", "+55 11 90000-0100"
        stage_id, inactive_id, foreign_id, foreign_workspace = (uuid4() for _ in range(4))
        async with self.sessions.begin() as db:
            db.add(Workspace(id=foreign_workspace, name="Foreign fixture", slug=uuid4().hex))
            await db.flush()
            db.add_all([
                LeadStage(id=stage_id, workspace_id=self.workspace.id, name="Entrada"),
                LeadStage(id=inactive_id, workspace_id=self.workspace.id, name="Arquivada", active=False),
                LeadStage(id=foreign_id, workspace_id=foreign_workspace, name="Outro funil"),
                ContactEmail(workspace_id=self.workspace.id, contact_id=self.contact.id, email=email),
                ContactPhone(workspace_id=self.workspace.id, contact_id=self.contact.id, phone=phone),
            ])
        site, other_site = await self.site(), await self.site()
        settings = self.setup_path + "/" + site.rsplit("/", 1)[1]
        for invalid in (uuid4(), inactive_id, foreign_id):
            capture = {"stage_id": str(invalid), "fields": ["email"]}
            self.assertEqual((await self.client.patch(settings, json={"lead_capture": capture})).status_code, 422)
            self.assertEqual((await self.client.post(self.setup_path, json={**self.site_data, "lead_capture": capture})).status_code, 422)
        configured = await self.client.patch(settings, json={"lead_capture": {"stage_id": str(stage_id), "fields": ["email"]}})
        self.assertEqual(configured.status_code, 200, configured.text)
        public = await self.client.get(site)
        self.assertEqual(public.json()["lead_capture_fields"], ["email"])
        self.assertNotIn("lead_stage_id", public.json())
        self.assertEqual((await self.client.get(other_site)).json()["lead_capture_fields"], [])

        opening_key = token_urlsafe(32)
        capture = {"consent": True, "email": email}
        for rejected in ({"consent": False, "email": email}, {"consent": 1, "email": email},
                         {"consent": True}, {**capture, "phone": phone}):
            response = await self.start(site, opening_key=opening_key, lead_capture=rejected)
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual((await self.start(site, lead_capture=capture)).status_code, 422)
        self.assertEqual((await self.start(other_site, opening_key=opening_key, lead_capture=capture)).status_code, 422)
        anonymous = await self.start(site)
        self.assertEqual(anonymous.status_code, 201, anonymous.text)

        first, retry = await asyncio.gather(*(
            self.start(site, opening_key=opening_key, lead_capture=capture) for _ in range(2)
        ))
        self.assertEqual(sorted([first.status_code, retry.status_code]), [200, 201], (first.text, retry.text))
        self.assertEqual(first.json(), retry.json())
        self.assertNotIn(email, first.text)
        conflict = await self.start(site, opening_key=opening_key, lead_capture=capture, content="Outro texto")
        self.assertEqual(conflict.status_code, 409, conflict.text)

        auth = {"Authorization": "Bearer " + first.json()["resume_token"]}
        conversation_id = await self.conversation_for(first.json()["resume_token"])
        anonymous_id = await self.conversation_for(anonymous.json()["resume_token"])
        capture_path = f"/api/v1/workspaces/{self.workspace.id}/conversations/{conversation_id}/webchat-lead-capture"
        collected = await self.client.get(capture_path)
        self.assertEqual(collected.json(), {"source": "webchat_opening", "verification_state": "unverified", "fields": {"email": email}})
        self.assertEqual((await self.client.get(capture_path.replace(str(self.workspace.id), str(foreign_workspace)))).status_code, 403)
        self.assertEqual((await self.client.get(other_site + "/messages", headers=auth)).status_code, 404)
        self.assertNotIn(email, (await self.client.get(site + "/messages", headers=auth)).text)
        redemption = await self.client.post(site + "/continuity/redeem", json={"token": first.json()["resume_token"]})
        self.assertEqual(redemption.status_code, 404)

        async with self.sessions.begin() as db:
            conversation = await db.get(Conversation, conversation_id)
            self.assertNotEqual(conversation.contact_id, self.contact.id)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Message).where(Message.conversation_id == conversation_id)), 1)
            leads = (await db.scalars(select(Lead).where(Lead.workspace_id == self.workspace.id))).all()
            self.assertEqual([(lead.conversation_id, lead.stage_id, lead.source) for lead in leads],
                             [(conversation_id, stage_id, "Formulário do webchat")])
            attrs = (await db.scalars(select(ContactCustomAttribute).where(ContactCustomAttribute.workspace_id == self.workspace.id))).all()
            self.assertEqual([(row.contact_id, row.value) for row in attrs], [(conversation.contact_id, email)])
            for model in (ContactEmail, ContactPhone):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model).where(model.contact_id == conversation.contact_id)), 0)
            conversation.is_private = True
            conversation.assignee_id = self.user.id
            (await db.get(LeadStage, stage_id)).active = False
        self.actor = self.agent
        self.assertEqual((await self.client.get(capture_path)).status_code, 404)
        self.actor = self.user
        self.assertEqual((await self.client.get(site)).json()["lead_capture_fields"], [])
        self.assertEqual((await self.start(site, opening_key=token_urlsafe(32), lead_capture=capture)).status_code, 422)
        self.assertEqual((await self.client.patch(settings, json={"lead_capture": None})).status_code, 200)
        self.assertEqual((await self.start(site, opening_key=token_urlsafe(32), lead_capture=capture)).status_code, 422)
        self.assertEqual((await self.client.get(site + "/messages", headers=auth)).status_code, 200)
        self.assertEqual((await self.client.get(capture_path.replace(str(conversation_id), str(anonymous_id)))).status_code, 404)
        self.assertEqual((await self.start(site, opening_key=opening_key, lead_capture=capture)).status_code, 200)

        async with self.sessions.begin() as db:
            (await db.get(LeadStage, stage_id)).active = True
        phone_site = await self.client.post(self.setup_path, json={**self.site_data, "lead_capture": {
            "stage_id": str(stage_id), "fields": ["email", "phone"],
        }})
        self.assertEqual(phone_site.status_code, 201, phone_site.text)
        phone_path = "/api/v1/public/webchat/sites/" + phone_site.json()["id"]
        phone_opening = await self.start(phone_path, opening_key=opening_key, lead_capture={"consent": True, "phone": phone})
        self.assertEqual(phone_opening.status_code, 201, phone_opening.text)
        self.assertNotEqual(phone_opening.json()["resume_token"], first.json()["resume_token"])
        phone_id = await self.conversation_for(phone_opening.json()["resume_token"])
        collected_phone = await self.client.get(capture_path.replace(str(conversation_id), str(phone_id)))
        self.assertEqual(collected_phone.json()["fields"], {"phone": phone})

    async def test_widget_inbox_reply_and_resume_are_scoped(self):
        from hashlib import sha256
        from sqlalchemy import select

        from app.models.conversation import Conversation, Message
        from app.models.enums import MessageOrigin, MessageType, SenderType
        from app.models.webchat import WebchatSession
        from app.services.webchat import deliver_agent_message

        site = await self.site()
        public_site = await self.client.get(site)
        self.assertEqual(public_site.json()["allowed_origins"], self.site_data["allowed_origins"])
        created = await self.start(site, name=self.contact.name)
        self.assertEqual(created.status_code, 201, created.text)
        token = created.json()["resume_token"]
        auth = {"Authorization": f"Bearer {token}"}
        async with self.sessions.begin() as db:
            session = await db.scalar(select(WebchatSession).where(WebchatSession.token_hash == sha256(token.encode()).hexdigest()))
            conv = await db.get(Conversation, session.conversation_id)
            self.assertNotEqual(conv.contact_id, self.contact.id)
            staff = Message(workspace_id=conv.workspace_id, conversation_id=conv.id, sender_type=SenderType.agent,
                            sender_id=self.user.id, origin=MessageOrigin.crm_agent, type=MessageType.text,
                            content="Resposta sintética", attachments=[])
            db.add(staff)
            await deliver_agent_message(db, conv, staff)
            db.add(Message(workspace_id=conv.workspace_id, conversation_id=conv.id, sender_type=SenderType.agent,
                           sender_id=self.user.id, origin=MessageOrigin.crm_agent, type=MessageType.internal_note,
                           content="Nota privada", attachments=[], metadata_={"webchat_session_id": str(session.id)}))
            conv_id = conv.id
        inbox = await self.client.get(f"/api/v1/workspaces/{self.workspace.id}/conversations/{conv_id}/messages")
        self.assertEqual(inbox.status_code, 200, inbox.text)
        self.assertEqual(inbox.json()["total"], 3)
        transcript = await self.client.get(site + "/messages", headers=auth)
        self.assertEqual([item["content"] for item in transcript.json()["messages"]],
                         ["Olá, atendimento!", "Resposta sintética"])
        other_site = await self.site()
        self.assertEqual((await self.client.get(other_site + "/messages", headers=auth)).status_code, 404)
        self.assertEqual((await self.client.get(site + "/messages")).status_code, 404)

    async def test_setup_limits_retries_and_deactivation(self):
        self.actor = self.agent
        self.assertEqual((await self.client.post(self.setup_path, json=self.site_data)).status_code, 403)
        self.actor = self.user
        for origin in ["https://*.example.invalid", "https://site.example.invalid; frame-src *",
                       "https://trusted.example.invalid@other.example.invalid", "http://insecure.example.invalid"]:
            invalid = await self.client.post(self.setup_path, json={**self.site_data, "allowed_origins": [origin]})
            self.assertEqual(invalid.status_code, 422)
        site = await self.site()
        self.assertEqual((await self.start(site, email="existing@example.invalid")).status_code, 422)
        self.assertEqual((await self.start(site, content="x" * 13000)).status_code, 413)
        created = await self.start(site)
        self.assertEqual(created.status_code, 201, created.text)
        auth = {"Authorization": "Bearer " + created.json()["resume_token"]}
        payload = {"client_message_id": str(uuid4()), "content": "A mesma mensagem"}
        first = await self.client.post(site + "/messages", json=payload, headers=auth)
        again = await self.client.post(site + "/messages", json=payload, headers=auth)
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.json(), again.json())
        self.assertEqual((await self.client.post(site + "/messages", json={**payload, "content": "Diferente"},
                                                 headers=auth)).status_code, 409)
        paused = await self.client.patch(self.setup_path + "/" + site.rsplit("/", 1)[1], json={"active": False})
        self.assertEqual(paused.status_code, 200)
        self.assertEqual((await self.client.get(site + "/messages", headers=auth)).status_code, 404)

    async def test_visitor_attachment_is_scoped_bounded_and_idempotent(self):
        from unittest.mock import patch
        from hashlib import sha256
        from sqlalchemy import select
        from app.models.conversation import Message
        from app.models.webchat import WebchatSession

        site, other = await self.site(), await self.site()
        created = await self.start(site)
        token = created.json()["resume_token"]
        auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/pdf"}
        identifier = str(uuid4())
        path = f"{site}/attachments/{identifier}"
        content = b"%PDF-1.7\n%synthetic fixture\n%%EOF"
        with patch("app.services.webchat.upload_file") as put:
            self.assertEqual((await self.client.post(path, headers={"Content-Type": "application/pdf"},
                              params={"filename": "Anexo.pdf"}, content=content)).status_code, 404)
            self.assertEqual((await self.client.post(f"{other}/attachments/{identifier}", headers=auth,
                              params={"filename": "Anexo.pdf"}, content=content)).status_code, 404)
            self.assertEqual((await self.client.post(path, headers=auth, params={"filename": "Incorreto.pdf"},
                              content=b"<script></script>")).status_code, 415)
            self.assertEqual((await self.client.post(path, headers=auth, params={"filename": "Grande.pdf"},
                              content=content + bytes(5 * 1024 * 1024))).status_code, 413)
            first = await self.client.post(path, headers=auth, params={"filename": "Anexo.pdf"}, content=content)
            second = await self.client.post(path, headers=auth, params={"filename": "Anexo.pdf"}, content=content)
            self.assertEqual((first.status_code, second.status_code), (201, 200), first.text)
            self.assertEqual(first.json(), second.json())
            self.assertEqual(first.json()["attachment_name"], "Anexo.pdf")
            self.assertNotIn("url", first.json())
            self.assertEqual((await self.client.post(path, headers=auth, params={"filename": "Anexo.pdf"},
                              content=content + b"diff")).status_code, 409)
            put.assert_called_once()
            self.assertTrue(put.call_args.kwargs["download"])
        transcript = await self.client.get(site + "/messages", headers=auth)
        self.assertEqual(transcript.json()["messages"][-1]["attachment_name"], "Anexo.pdf")
        async with self.sessions() as db:
            session = await db.scalar(select(WebchatSession).where(
                WebchatSession.token_hash == sha256(token.encode()).hexdigest(),
            ))
            message = await db.scalar(select(Message).where(
                Message.conversation_id == session.conversation_id,
                Message.metadata_["webchat_file_hash"].as_string().is_not(None),
            ))
            self.assertEqual(message.attachments[0]["name"], "Anexo.pdf")

    async def test_agent_attachment_uses_authenticated_inbox_and_exact_active_session(self):
        from datetime import datetime, timedelta, timezone
        from io import BytesIO
        from sqlalchemy import select, update
        from unittest.mock import patch
        from app.core.dependencies import get_current_user
        from app.models.conversation import Conversation, Message
        from app.models.enums import ConversationStatus, MessageType
        from app.models.webchat import WebchatSession

        site, other_site = await self.site(), await self.site()
        token = (await self.start(site)).json()["resume_token"]
        other_token = (await self.start(site)).json()["resume_token"]
        other_site_token = (await self.start(other_site)).json()["resume_token"]
        auth = {"Authorization": f"Bearer {token}"}
        conversation = await self.conversation_for(token)
        inbox = f"/api/v1/workspaces/{self.workspace.id}/conversations/{conversation}/messages"
        filename = "Revisão.pdf"
        key = f"{self.workspace.id}/uploads/{uuid4()}/{filename}"
        document = b"%PDF-1.7\n% synthetic\n%%EOF"
        body = {"type": "file", "content": "Segue o documento.", "attachments": [{
            "key": key, "url": "https://storage.example.invalid/private", "bucket": "ignored",
            "name": "ignored.pdf", "mimeType": "text/html", "sizeBytes": 999,
        }]}

        fixture_actor = self.app.dependency_overrides.pop(get_current_user)
        try:
            self.assertIn((await self.client.post(inbox, json=body)).status_code, (401, 403))
            self.assertEqual((await self.client.post(inbox, json=body, headers=auth)).status_code, 401)
        finally:
            self.app.dependency_overrides[get_current_user] = fixture_actor
        async with self.sessions.begin() as db:
            conv = await db.get(Conversation, conversation)
            conv.is_private = True
            conv.assignee_id = self.agent.id

        with (patch("app.services.webchat.get_minio_client") as storage,
              patch("app.schemas.message.generate_presigned_url", return_value="https://storage.example.invalid/inbox"),
              patch("app.services.presence_idle.mark_agent_active")):
            def stored_pdf(*, Bucket, Key):
                self.assertEqual(Key, key)
                self.assertNotEqual(Bucket, "ignored")
                return {"Body": BytesIO(document), "ContentType": "application/pdf", "ContentLength": len(document)}

            storage.return_value.get_object.side_effect = stored_pdf
            self.assertEqual((await self.client.post(inbox, json=body)).status_code, 404)
            storage.assert_not_called()
            self.actor = self.agent
            sent = await self.client.post(inbox, json=body)
            self.assertEqual(sent.status_code, 201, sent.text)
            attachment = sent.json()["attachments"][0]
            self.assertEqual((attachment["name"], attachment["mimeType"], attachment["sizeBytes"]),
                             (filename, "application/pdf", len(document)))
            self.assertEqual(attachment["url"], "https://storage.example.invalid/inbox")
            suffix = f"/messages/{sent.json()['id']}/attachment"
            download = site + suffix

            visible = await self.client.get(site + "/messages", headers=auth)
            item = visible.json()["messages"][-1]
            self.assertEqual((item["id"], item["direction"], item["content"], item["attachment_name"],
                              item["attachment_downloadable"]),
                             (sent.json()["id"], "agent", body["content"], filename, True))
            self.assertEqual(set(item), {"id", "direction", "content", "created_at", "attachment_name",
                                        "attachment_downloadable"})
            self.assertNotIn(key, visible.text)
            self.assertNotIn("storage.example.invalid", visible.text)

            for path, headers in ((download, {}), (download, {"Authorization": f"Bearer {other_token}"}),
                                  (other_site + suffix, auth),
                                  (other_site + suffix, {"Authorization": f"Bearer {other_site_token}"})):
                self.assertEqual((await self.client.get(path, headers=headers)).status_code, 404)
            first = visible.json()["messages"][0]["id"]
            self.assertEqual((await self.client.get(f"{site}/messages/{first}/attachment", headers=auth)).status_code, 404)

            async with self.sessions.begin() as db:
                sent_row = await db.get(Message, UUID(sent.json()["id"]))
                note = Message(workspace_id=self.workspace.id, conversation_id=conversation, sender_id=self.agent.id,
                               sender_type=sent_row.sender_type, origin=sent_row.origin, type=MessageType.internal_note,
                               content="Nota interna", attachments=sent_row.attachments, metadata_=sent_row.metadata_)
                db.add(note)
                await db.flush()
                note_id = note.id
            self.assertEqual((await self.client.get(f"{site}/messages/{note_id}/attachment", headers=auth)).status_code, 404)
            storage.return_value.get_object.assert_called_once()

            file = await self.client.get(download, headers=auth)
            self.assertEqual(file.status_code, 200)
            self.assertEqual(file.content, document)
            self.assertEqual(file.headers["cache-control"], "no-store")
            self.assertEqual(file.headers["content-type"], "application/octet-stream")
            self.assertEqual(file.headers["x-content-type-options"], "nosniff")
            self.assertEqual(file.headers["content-disposition"], "attachment; filename*=UTF-8''Revis%C3%A3o.pdf")
            self.assertNotIn("location", file.headers)
            document += b" changed"
            self.assertEqual((await self.client.get(download, headers=auth)).status_code, 404)
            self.assertEqual(storage.return_value.get_object.call_count, 3)

            async with self.sessions.begin() as db:
                conv = await db.get(Conversation, conversation)
                conv.status = ConversationStatus.resolved
            self.assertEqual((await self.client.get(download, headers=auth)).status_code, 404)
            self.assertEqual((await self.client.post(inbox, json=body)).status_code, 409)
            async with self.sessions.begin() as db:
                conv = await db.get(Conversation, conversation)
                conv.status = ConversationStatus.open
                await db.execute(update(WebchatSession).where(WebchatSession.conversation_id == conversation).values(
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                ))
            self.assertEqual((await self.client.get(download, headers=auth)).status_code, 404)
            self.assertEqual(storage.return_value.get_object.call_count, 3)

    async def test_agent_attachment_rejects_private_keys_and_validates_storage_bytes(self):
        from io import BytesIO
        from unittest.mock import Mock, patch
        from app.services.webchat import UPLOAD_LIMIT

        site = await self.site()
        token = (await self.start(site)).json()["resume_token"]
        conversation = await self.conversation_for(token)
        inbox = f"/api/v1/workspaces/{self.workspace.id}/conversations/{conversation}/messages"
        key = f"{self.workspace.id}/uploads/{uuid4()}/arquivo.pdf"

        with patch("app.services.webchat.get_minio_client") as storage:
            for attachment in ({"url": "https://storage.example.invalid/file"}, {"key": f"{uuid4()}/uploads/{uuid4()}/file.pdf"},
                               {"key": f"{self.workspace.id}/{uuid4()}/0-private.pdf"},
                               {"key": f"{self.workspace.id}/uploads/{uuid4()}/bad\rname.pdf"}):
                rejected = await self.client.post(inbox, json={"type": "file", "attachments": [attachment]})
                self.assertEqual(rejected.status_code, 422, rejected.text)
            attachments = [{"key": key}]
            for invalid in ({"attachments": attachments * 2}, {"content": "x" * 2001}, {"type": "video"}):
                rejected = await self.client.post(inbox, json={"type": "file", "attachments": attachments, **invalid})
                self.assertEqual(rejected.status_code, 422, rejected.text)
            storage.assert_not_called()

            read = storage.return_value.get_object
            oversized = Mock()
            read.return_value = {"Body": oversized, "ContentType": "application/pdf", "ContentLength": UPLOAD_LIMIT + 1}
            body = {"type": "file", "attachments": attachments}
            self.assertEqual((await self.client.post(inbox, json=body)).status_code, 413)
            oversized.read.assert_not_called()
            oversized.close.assert_called_once()
            for content, mime in ((b"not a PDF", "application/pdf"), (b"GIF89a", "image/gif"),
                                  (b"\x89PNG\r\n\x1a\n synthetic", "image/png")):
                stream = BytesIO(content)
                read.return_value = {"Body": stream, "ContentType": mime, "ContentLength": len(content)}
                self.assertEqual((await self.client.post(inbox, json=body)).status_code, 415)
                self.assertTrue(stream.closed)

        transcript = await self.client.get(site + "/messages", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(len(transcript.json()["messages"]), 1)
