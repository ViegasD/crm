"""Synthetic privacy API and migration checks on a disposable PostgreSQL cluster."""

import base64
from importlib import import_module
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4


@unittest.skipUnless(os.getenv("RUN_CRM_PRIVACY_PG") == "1", "requires disposable loopback PostgreSQL")
class PrivacyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        pg_bin = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))
        initdb = shutil.which("initdb") or str(pg_bin / "initdb.exe")
        pg_ctl = shutil.which("pg_ctl") or str(pg_bin / "pg_ctl.exe")
        if not Path(initdb).is_file() or not Path(pg_ctl).is_file():
            raise unittest.SkipTest("Local PostgreSQL binaries required")
        temp = TemporaryDirectory(prefix="crm-privacy-pg-")
        cls.addClassCleanup(temp.cleanup)
        cluster = str(Path(temp.name) / "pgdata")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subprocess.run([initdb, "-D", cluster, "-U", "fixture", "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run([pg_ctl, "-D", cluster, "-l", str(Path(temp.name) / "pg.log"),
                        "-o", f"-h 127.0.0.1 -p {port}", "-w", "start"], check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(subprocess.run, [pg_ctl, "-D", cluster, "-m", "fast", "-w", "stop"],
                            check=True, stdout=subprocess.DEVNULL)
        cls.url = f"postgresql+asyncpg://fixture@127.0.0.1:{port}/postgres"

    async def asyncSetUp(self):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from fastapi import FastAPI
        import httpx
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.api.v1.media import router as media_router
        from app.api.v1.privacy import router
        from app.api.v1.service_operations import router as service_operations_router
        from app.core.config import settings
        from app.core.database import get_db
        from app.core.security import create_access_token
        from app.models import Base, ChannelAccount, Contact, Conversation, Message, User, UserWorkspaceMembership, Workspace
        from app.models.contact import ContactCustomAttribute, ContactEmail, ContactPhone
        from app.models.enums import ChannelType, ConversationStatus, MessageType, SenderType, WorkspaceRole
        from app.models.privacy import PrivacyAttachmentPurge, PrivacyRequest, PrivacySubject

        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

        def create_schema(connection):
            Base.metadata.create_all(connection, tables=[
                table for table in Base.metadata.sorted_tables
                if table not in (PrivacyRequest.__table__, PrivacySubject.__table__, PrivacyAttachmentPurge.__table__)
            ])
            revision = import_module("backend.migrations.versions.202612100008_privacy")
            self.assertEqual(revision.down_revision, "202612100007")
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
                revision.downgrade()
                revision.upgrade()
                media_revision = import_module("backend.migrations.versions.202612120028_privacy_attachments")
                media_revision.upgrade()
                group_revision = import_module("backend.migrations.versions.202612120029_privacy_groups")
                group_revision.upgrade()

        if not getattr(type(self), "schema_ready", False):
            async with engine.begin() as connection:
                await connection.run_sync(create_schema)
            type(self).schema_ready = True

        signing = patch.object(settings, "secret_key", uuid4().hex + uuid4().hex)
        signing.start()
        self.addCleanup(signing.stop)
        encryption = patch.object(settings, "credential_encryption_key", base64.b64encode(os.urandom(32)).decode())
        encryption.start()
        self.addCleanup(encryption.stop)
        self.org, self.other, self.contact, self.foreign_contact, self.thread = (uuid4() for _ in range(5))
        self.admin, self.agent, self.outsider, channel = (uuid4() for _ in range(4))
        async with self.sessions.begin() as db:
            db.add_all([
                Workspace(id=id_, slug=id_.hex, name="Synthetic workspace") for id_ in (self.org, self.other)
            ])
            db.add_all([
                User(id=id_, name="Synthetic user", email=f"{id_.hex}@example.invalid", password_hash="fixture")
                for id_ in (self.admin, self.agent, self.outsider)
            ])
            await db.flush()
            db.add_all([
                UserWorkspaceMembership(workspace_id=self.org, user_id=self.admin, role=WorkspaceRole.admin),
                UserWorkspaceMembership(workspace_id=self.org, user_id=self.agent, role=WorkspaceRole.agent),
                UserWorkspaceMembership(workspace_id=self.other, user_id=self.outsider, role=WorkspaceRole.admin),
                Contact(id=self.contact, workspace_id=self.org, name="Synthetic Person", document="fixture-doc",
                        company="Synthetic Company", integration_id="fixture-integration", address={"city": "Test"}),
                Contact(id=self.foreign_contact, workspace_id=self.other, name="Foreign synthetic contact"),
                ChannelAccount(id=channel, workspace_id=self.org, channel_type=ChannelType.whatsapp,
                               display_name="Synthetic channel"),
            ])
            await db.flush()
            db.add_all([
                ContactPhone(contact_id=self.contact, workspace_id=self.org, phone="15550101000"),
                ContactEmail(contact_id=self.contact, workspace_id=self.org, email="subject@example.invalid"),
                ContactCustomAttribute(contact_id=self.contact, workspace_id=self.org, key="reference", value="fixture"),
                Conversation(id=self.thread, workspace_id=self.org, contact_id=self.contact, channel_account_id=channel,
                             status=ConversationStatus.resolved, resolve_note="Synthetic resolution"),
            ])
            await db.flush()
            db.add_all([
                Message(workspace_id=self.org, conversation_id=self.thread, sender_id=self.contact,
                        sender_type=SenderType.contact, content="Synthetic customer message", metadata_={"pii": "fixture"}),
                Message(workspace_id=self.org, conversation_id=self.thread, sender_id=self.agent,
                        sender_type=SenderType.agent, type=MessageType.internal_note, content="Internal-only note"),
            ])

        async def fixture_db():
            async with self.sessions() as db:
                try:
                    yield db
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.include_router(media_router, prefix="/api/v1")
        app.include_router(service_operations_router, prefix="/api/v1")
        app.dependency_overrides[get_db] = fixture_db
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.local")
        self.addAsyncCleanup(self.client.aclose)
        self.root = f"/api/v1/workspaces/{self.org}/privacy"
        self.foreign_root = f"/api/v1/workspaces/{self.other}/privacy"
        self.auth = {name: {"Authorization": f"Bearer {create_access_token(str(getattr(self, name)))}"}
                     for name in ("admin", "agent", "outsider")}

    async def create(self, kind="export"):
        result = await self.client.post(self.root + "/requests", headers=self.auth["admin"],
                                        json={"contact_id": str(self.contact), "kind": kind})
        self.assertEqual(result.status_code, 201, result.text)
        return self.root + "/requests/" + result.json()["id"]

    async def verify(self, path):
        result = await self.client.post(path + "/verify", headers=self.auth["admin"], json={"confirmed": True})
        self.assertEqual(result.status_code, 200, result.text)

    async def test_admin_boundaries_and_audit_filters(self):
        result = await self.client.get(self.root + "/requests")
        self.assertEqual(result.status_code, 403)
        for role in ("agent", "outsider"):
            result = await self.client.get(self.root + "/requests", headers=self.auth[role])
            self.assertEqual(result.status_code, 403)
        result = await self.client.post(self.root + "/requests", headers=self.auth["admin"],
                                        json={"contact_id": str(self.foreign_contact), "kind": "export"})
        self.assertEqual(result.status_code, 404)
        path = await self.create()
        request_id = path.rsplit("/", 1)[1]
        result = await self.client.post(self.foreign_root + f"/requests/{request_id}/verify",
                                        headers=self.auth["outsider"], json={"confirmed": True})
        self.assertEqual(result.status_code, 404)
        audit = await self.client.get(self.foreign_root + "/audit", headers=self.auth["outsider"])
        self.assertEqual(audit.json(), [])
        await self.verify(path)
        audit = await self.client.get(self.root + "/audit", headers=self.auth["admin"],
                                      params={"request_id": request_id, "action": "privacy.request_verified"})
        self.assertEqual([row["action"] for row in audit.json()], ["privacy.request_verified"])
        self.assertNotIn("Synthetic Person", audit.text)

    async def test_export_requires_verification_and_excludes_internal_data(self):
        path = await self.create()
        result = await self.client.post(path + "/export", headers=self.auth["admin"])
        self.assertEqual(result.status_code, 409)
        await self.verify(path)
        result = await self.client.post(path + "/export", headers=self.auth["admin"])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertIn("attachment", result.headers["Content-Disposition"])
        exported = result.json()
        self.assertEqual(exported["contact"]["phones"][0]["phone"], "15550101000")
        self.assertEqual([row["content"] for row in exported["conversations"][0]["messages"]],
                         ["Synthetic customer message"])
        self.assertNotIn("Internal-only note", result.text)
        self.assertNotIn("fixture-integration", result.text)
        self.assertEqual((await self.client.get(self.root + "/requests", headers=self.auth["admin"],
                                                params={"status": "completed"})).json()[0]["kind"], "export")

    async def test_retention_hold_and_anonymization_preserve_relations(self):
        from sqlalchemy import select
        from app.models import Contact, Conversation, Message
        from app.models.contact import ContactPhone

        auth = self.auth["admin"]
        path = await self.create("anonymize")
        subject = self.root + f"/subjects/{self.contact}"
        state = await self.client.patch(subject, headers=auth, json={"retention_hold": True, "consent": "granted"})
        self.assertEqual(state.status_code, 200, state.text)
        await self.verify(path)
        blocked = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(blocked.status_code, 409, blocked.text)
        await self.client.patch(subject, headers=auth, json={"retention_hold": False})
        rejected = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": False})
        self.assertEqual(rejected.status_code, 422)
        result = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["consent"], "granted")
        history = await self.client.get(self.root + "/audit", headers=auth, params={"contact_id": str(self.contact)})
        self.assertIn("privacy.subject_anonymized", [row["action"] for row in history.json()])
        self.assertIn({"retention_hold": True, "consent": "granted"}, [row["changes"] for row in history.json()])
        async with self.sessions() as db:
            contact = await db.get(Contact, self.contact)
            self.assertEqual(contact.name, "Contato anonimizado")
            self.assertIsNone(contact.document)
            self.assertEqual((await db.get(Contact, self.foreign_contact)).name, "Foreign synthetic contact")
            self.assertIsNone(await db.scalar(select(ContactPhone).where(ContactPhone.contact_id == self.contact)))
            thread = await db.get(Conversation, self.thread)
            self.assertEqual(thread.contact_id, self.contact)
            self.assertIsNone(thread.resolve_note)
            messages = (await db.scalars(select(Message).where(Message.conversation_id == thread.id))).all()
            self.assertEqual(len(messages), 2)
            self.assertTrue(all(row.content is None and not row.metadata_ for row in messages))
        denied = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(denied.status_code, 409)



    async def test_erp_link_is_exported_revoked_and_anonymized_with_contact(self):
        from datetime import datetime, timezone

        auth = self.auth["admin"]
        context = f"/api/v1/workspaces/{self.org}/conversations/{self.thread}/service-operations"
        body = {"service_name": "Synthetic service", "external_ref": "SYN-12", "publish_to_flow": True}
        connected = await self.client.put(context + "/erp", headers=auth, json=body)
        self.assertEqual(connected.status_code, 200, connected.text)
        token, webhook = connected.json()["token"], connected.json()["path"]
        event = {"external_ref": "SYN-12", "status": "operational", "observed_at": datetime.now(timezone.utc).isoformat()}
        credentials = {"Authorization": f"Bearer {token}"}
        self.assertEqual((await self.client.post(webhook, headers=credentials, json=event)).status_code, 204)
        request = await self.create()
        await self.verify(request)
        response = await self.client.post(request + "/export", headers=auth)
        thread = response.json()["conversations"][0]
        self.assertEqual(thread["erp_service"]["external_ref"], "SYN-12")
        self.assertEqual([item["status"] for item in thread["erp_history"]], ["operational"])
        self.assertNotIn(token, response.text)
        self.assertNotIn("token_hash", response.text)

        subject = self.root + f"/subjects/{self.contact}"
        withdrawn = await self.client.patch(subject, headers=auth, json={"consent": "withdrawn"})
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        self.assertEqual((await self.client.put(context + "/erp", headers=auth, json=body)).status_code, 409)
        self.assertEqual((await self.client.post(webhook, headers=credentials, json=event)).status_code, 403)
        await self.client.patch(subject, headers=auth, json={"consent": "granted"})
        self.assertEqual((await self.client.post(webhook, headers=credentials, json=event)).status_code, 403)
        new = await self.client.put(context + "/erp", headers=auth, json=body)
        self.assertEqual(new.status_code, 200, new.text)
        new_credentials = {"Authorization": f"Bearer {new.json()['token']}"}
        request = await self.create("anonymize")
        await self.verify(request)
        result = await self.client.post(request + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.client.post(webhook, headers=new_credentials, json=event)).status_code, 403)
        current = (await self.client.get(context, headers=auth)).json()
        self.assertIsNone(current["erp_service"])
        self.assertEqual((await self.client.get(context + "/history", headers=auth)).json(), [])

    async def test_unhandled_fk_blocks_anonymization_without_mutation(self):
        from sqlalchemy import text
        from app.models import Contact

        async with self.sessions.begin() as db:
            await db.execute(text("CREATE TABLE IF NOT EXISTS fixture_link (contact_id uuid REFERENCES contacts(id))"))
            await db.execute(text("INSERT INTO fixture_link (contact_id) VALUES (:subject)"), {"subject": self.contact})
        path = await self.create("anonymize")
        await self.verify(path)
        blocked = await self.client.post(path + "/anonymize", headers=self.auth["admin"], json={"confirmed": True})
        self.assertEqual(blocked.status_code, 409, blocked.text)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Contact, self.contact)).name, "Synthetic Person")

    async def test_open_threads_and_attachments_block_anonymization(self):
        from sqlalchemy import select
        from app.models import Conversation, Message
        from app.models.enums import ConversationStatus, SenderType

        path = await self.create("anonymize")
        await self.verify(path)
        async with self.sessions.begin() as db:
            thread = await db.get(Conversation, self.thread)
            thread.status = ConversationStatus.open
        blocked = await self.client.post(path + "/anonymize", headers=self.auth["admin"], json={"confirmed": True})
        self.assertEqual(blocked.status_code, 409)
        async with self.sessions.begin() as db:
            thread = await db.get(Conversation, self.thread)
            thread.status = ConversationStatus.resolved
            message = await db.scalar(select(Message).where(
                Message.conversation_id == self.thread, Message.sender_type == SenderType.contact,
            ))
            message.attachments = [{"name": "synthetic attachment"}]
        blocked = await self.client.post(path + "/anonymize", headers=self.auth["admin"], json={"confirmed": True})
        self.assertEqual(blocked.status_code, 409)


    async def test_zip_exports_scoped_files_and_only_confirmed_group_author(self):
        from io import BytesIO
        import json
        from unittest.mock import Mock
        from zipfile import ZipFile

        from botocore.exceptions import ClientError
        from sqlalchemy import select

        from app.core.config import settings
        from app.models import ChannelAccount, Contact, Conversation, Message
        from app.models.contact import ContactPhone
        from app.models.enums import MessageOrigin, MessageType, SenderType, WhatsAppProvider

        async with self.sessions.begin() as db:
            individual = await db.scalar(select(Message).where(
                Message.conversation_id == self.thread, Message.sender_type == SenderType.contact,
            ))
            note = await db.scalar(select(Message).where(
                Message.conversation_id == self.thread, Message.type == MessageType.internal_note,
            ))
            conversation = await db.get(Conversation, self.thread)
            channel = await db.get(ChannelAccount, conversation.channel_account_id)
            channel.provider = WhatsAppProvider.evolution_cloud
            stored = f"{self.org}/{individual.id}/0-signed.pdf"
            missing = f"{self.org}/{individual.id}/1-missing.pdf"
            foreign = f"{self.other}/{individual.id}/0-private.pdf"
            wrong_message = f"{self.org}/{note.id}/0-private.pdf"
            note.attachments = [{"key": wrong_message, "name": "nota interna.pdf", "ready": True}]
            individual.attachments = [
                {"key": stored, "name": "../../comprovante.pdf", "ready": True},
                {"key": missing, "name": "arquivo indisponível.pdf", "ready": True},
                {"key": foreign, "name": "foreign-private.pdf", "ready": True},
                {"key": wrong_message, "name": "internal-private.pdf", "ready": True},
                {"sourceUrl": "https://provider.example.invalid/private-token"},
            ]
            grp_contact = Contact(workspace_id=self.org, name="Grupo fictício")
            db.add(grp_contact)
            await db.flush()
            jid = "160001-15555@g.us"
            db.add(ContactPhone(workspace_id=self.org, contact_id=grp_contact.id, phone=jid))
            group = Conversation(workspace_id=self.org, contact_id=grp_contact.id, channel_account_id=channel.id,
                                 channel_meta={"is_group": True, "group_jid": jid})
            hidden = Conversation(workspace_id=self.org, contact_id=grp_contact.id, channel_account_id=channel.id,
                                  channel_meta={"is_group": True, "group_jid": jid},
                                  is_private=True, assignee_id=self.agent)
            db.add_all([group, hidden])
            await db.flush()
            group_id = group.id
            for thread, participant, bound, content in (
                (group, "15550101000:12@s.whatsapp.net", jid, "Mensagem exclusiva do titular"),
                (group, "15550102000@s.whatsapp.net", jid, "Conversa de outro participante"),
                (group, "15550101000@lid", jid, "Identificador opaco"),
                (group, "15550101000@s.whatsapp.net", "170001@g.us", "Grupo divergente"),
                (hidden, "15550101000@s.whatsapp.net", jid, "Mensagem em conversa restrita"),
            ):
                db.add(Message(workspace_id=self.org, conversation_id=thread.id, sender_id=grp_contact.id,
                               sender_type=SenderType.contact, origin=MessageOrigin.customer, content=content,
                               metadata_={"group_jid": bound, "is_group": True, "group_participant_id": participant}))

        def storage(Bucket, Key):
            self.assertEqual(Bucket, settings.minio_bucket)
            if Key == stored:
                return {"ContentLength": 5, "Body": BytesIO(b"%PDF!")}
            self.assertEqual(Key, missing)
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        path = await self.create("export")
        await self.verify(path)
        with patch("app.services.privacy_export.get_minio_client", return_value=Mock(get_object=Mock(side_effect=storage))) as mocked:
            result = await self.client.post(path + "/export?format=zip", headers=self.auth["admin"],
                                            json={"confirmed_group_phone": "15550101000"})
        self.assertEqual(result.status_code, 200, result.text if result.status_code != 200 else None)
        self.assertEqual(result.headers["Content-Type"], "application/zip")
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertEqual(mocked.call_count, 2)
        with ZipFile(BytesIO(result.content)) as archive:
            manifest = json.loads(archive.read("dados.json"))
            self.assertEqual([item["id"] for item in manifest["group_conversations"]], [str(group_id)])
            only = manifest["group_conversations"][0]["messages"]
            self.assertEqual([message["content"] for message in only], ["Mensagem exclusiva do titular"])
            files = manifest["conversations"][0]["messages"][0]["attachments"]
            self.assertEqual([file["status"] for file in files],
                             ["included", "missing_in_storage", "manual_review", "manual_review", "manual_review"])
            self.assertEqual(archive.namelist(), [files[0]["path"], "dados.json"])
            self.assertTrue(files[0]["path"].endswith("/1-comprovante.pdf"))
            self.assertEqual(archive.read(files[0]["path"]), b"%PDF!")
            manifest_text = archive.read("dados.json").decode()
            for secret in ("private-token", "Internal-only note", "Identificador opaco", foreign, stored, "../../"):
                self.assertNotIn(secret, manifest_text)
        audit = await self.client.get(self.root + "/audit", headers=self.auth["admin"])
        self.assertNotIn("15550101000", audit.text)

    async def test_zip_failure_keeps_request_verified_and_group_number_conflict_fails_closed(self):
        from io import BytesIO
        from unittest.mock import Mock

        from botocore.exceptions import ClientError
        from sqlalchemy import select

        from app.models import Contact, Message
        from app.models.contact import ContactPhone
        from app.models.enums import SenderType

        async with self.sessions.begin() as db:
            message = await db.scalar(select(Message).where(
                Message.conversation_id == self.thread, Message.sender_type == SenderType.contact,
            ))
            message.attachments = [{"key": f"{self.org}/{message.id}/0-file.pdf", "ready": True}]
            different = Contact(workspace_id=self.org, name="Outro titular")
            db.add(different)
            await db.flush()
            db.add(ContactPhone(workspace_id=self.org, contact_id=different.id, phone="+1 (555) 010-1000"))

        path = await self.create("export")
        await self.verify(path)
        with patch("app.services.privacy_export.get_minio_client") as storage:
            collision = await self.client.post(path + "/export?format=zip", headers=self.auth["admin"],
                                               json={"confirmed_group_phone": "15550101000"})
            self.assertEqual(collision.status_code, 409, collision.text)
            storage.assert_not_called()

        def provider_error(**_):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

        with patch("app.services.privacy_export.get_minio_client",
                   return_value=Mock(get_object=provider_error)):
            failed = await self.client.post(path + "/export?format=zip", headers=self.auth["admin"])
        self.assertEqual(failed.status_code, 503, failed.text)
        data = {"ContentLength": 1, "Body": BytesIO(b"a")}
        with patch("app.services.privacy_export.get_minio_client", return_value=Mock(get_object=lambda **_: data)), \
                patch("app.services.privacy_export.MAX_EXPORT_BYTES", 0):
            too_large = await self.client.post(path + "/export?format=zip", headers=self.auth["admin"])
        self.assertEqual(too_large.status_code, 413, too_large.text)
        self.assertTrue(data["Body"].closed)
        verified = await self.client.get(self.root + "/requests?status=verified", headers=self.auth["admin"])
        self.assertEqual(len(verified.json()), 1)
        with patch("app.services.privacy_export.get_minio_client") as storage:
            metadata = await self.client.post(path + "/export", headers=self.auth["admin"])
        self.assertEqual(metadata.status_code, 200, metadata.text)
        inventory = metadata.json()["conversations"][0]["messages"][0]["attachments"]
        self.assertEqual(inventory, [{"status": "available_in_zip", "name": "0-file.pdf"}])
        storage.assert_not_called()


    async def test_attachment_removal_is_audited_retryable_and_blocks_reuse(self):
        import asyncio
        from datetime import datetime, timedelta, timezone
        from unittest.mock import Mock
        from uuid import UUID

        from botocore.exceptions import ClientError
        from sqlalchemy import select

        from app.core.config import settings
        from app.models import Message
        from app.models.enums import SenderType
        from app.models.privacy import PrivacyAttachmentPurge
        from app.services import privacy_attachments
        from app.workers.tasks.media import _store_message_attachment

        async with self.sessions.begin() as db:
            message = await db.scalar(select(Message).where(
                Message.conversation_id == self.thread, Message.sender_type == SenderType.contact,
            ))
            message_id = message.id
            key = f"{self.org}/{message.id}/0-sensitive.pdf"
            message.attachments = [{"key": key, "ready": True, "name": "sensitive.pdf"}]
        path = await self.create("anonymize")
        await self.verify(path)
        auth = self.auth["admin"]
        verified = await self.client.get(self.root + "/requests?status=verified", headers=auth)
        self.assertEqual(verified.json()[0]["contact_name"], "Synthetic Person")
        accepted = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["status"], "erasing")
        self.assertEqual(accepted.json()["attachment_purge"], {"total": 1, "removed": 0, "issues": []})
        replay = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(replay.json()["attachment_purge"]["total"], 1)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Message, message_id)).attachments, [])
            active = (await db.scalars(select(PrivacyAttachmentPurge).where(
                PrivacyAttachmentPurge.workspace_id == self.org,
            ))).one()
            self.assertNotIn(key, active.encrypted_locator)
        presign = await self.client.get("/api/v1/media/presign", headers=auth, params={"key": key})
        self.assertEqual(presign.status_code, 404, presign.text)

        with patch.object(settings, "database_url", self.url), patch("app.workers.tasks.media.upload_file") as publish:
            await asyncio.to_thread(_store_message_attachment, str(self.org), str(message_id),
                                    0, key, settings.minio_bucket, b"%PDF-", "application/pdf")
        publish.assert_not_called()
        moment = datetime.now(timezone.utc)
        storage = Mock()
        storage.get_bucket_versioning.return_value = {}
        storage.delete_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")
        with patch.object(privacy_attachments, "get_minio_privacy_client", return_value=storage):
            async with self.sessions.begin() as db:
                self.assertTrue(await privacy_attachments.process_next(db, moment))
        listing = await self.client.get(self.root + "/requests?status=erasing", headers=auth)
        self.assertEqual(listing.json()[0]["attachment_purge"]["issues"], ["storage_denied"])

        storage.delete_object.side_effect = None
        storage.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")
        with patch.object(privacy_attachments, "get_minio_privacy_client", return_value=storage):
            async with self.sessions.begin() as db:
                self.assertTrue(await privacy_attachments.process_next(db, moment + timedelta(minutes=5)))
        request_id = UUID(path.rsplit("/", 1)[1])
        completed = await self.client.get(self.root + "/requests?status=completed", headers=auth)
        self.assertEqual(completed.json()[0]["status"], "completed")
        self.assertEqual(completed.json()[0]["contact_name"], "Contato anonimizado")
        self.assertEqual(completed.json()[0]["attachment_purge"]["removed"], 1)
        async with self.sessions() as db:
            tombstone = await db.scalar(select(PrivacyAttachmentPurge).where(PrivacyAttachmentPurge.request_id == request_id))
            self.assertIsNone(tombstone.encrypted_locator)
            self.assertIsNotNone(tombstone.removed_at)
            self.assertTrue(await privacy_attachments.is_withdrawn(db, self.org, key))
            from fastapi import HTTPException

            with self.assertRaises(HTTPException) as error:
                await privacy_attachments.lock_keys(db, self.org, [key])
            self.assertEqual(error.exception.status_code, 409)
        audit = await self.client.get(self.root + "/audit", headers=auth)
        self.assertEqual(sum(row["action"] == "privacy.attachments_removed" for row in audit.json()), 1)
        self.assertNotIn("sensitive.pdf", audit.text)

    async def test_shared_upload_cannot_be_removed_from_unrelated_chat(self):
        from sqlalchemy import select

        from app.models import CannedResponse, Contact, Message
        from app.models.enums import SenderType

        async with self.sessions.begin() as db:
            message = await db.scalar(select(Message).where(
                Message.conversation_id == self.thread, Message.sender_type == SenderType.agent,
            ))
            key = f"{self.org}/uploads/{uuid4()}/modelo.pdf"
            message.attachments = [{"key": key, "ready": True}]
            template = CannedResponse(workspace_id=self.org, title="Modelo fictício", shortcut="teste-modelo",
                                      content="Documento padrão", attachments=[{"key": key}])
            db.add(template)
            await db.flush()
            template_id = template.id
        path = await self.create("anonymize")
        await self.verify(path)
        auth = self.auth["admin"]
        blocked = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertIn("resposta rápida", blocked.json()["detail"])
        async with self.sessions.begin() as db:
            self.assertEqual((await db.get(Contact, self.contact)).name, "Synthetic Person")
            await db.delete(await db.get(CannedResponse, template_id))
        queued = await self.client.post(path + "/anonymize", headers=auth, json={"confirmed": True})
        self.assertEqual(queued.json()["status"], "erasing")

    def test_versioned_removal_preserves_current_marker_until_data_versions_are_gone(self):
        from unittest.mock import Mock

        from botocore.exceptions import ClientError

        from app.services.privacy_attachments import _remove_batch

        key = "fixture/report"
        bucket = "privacy-fixture"
        marker = {"Key": key, "VersionId": "marker-1", "IsLatest": True}
        version = {"Key": key, "VersionId": "null", "IsLatest": False}
        foreign = {"Key": key + ".other", "VersionId": "keep", "IsLatest": True}
        storage = Mock()
        storage.get_bucket_versioning.return_value = {"Status": "Suspended"}
        storage.head_object.side_effect = ClientError({"Error": {"Code": "NotFound"}}, "HeadObject")
        storage.list_object_versions.side_effect = [
            {"Versions": [version, foreign], "DeleteMarkers": [marker]},
            {"Versions": [foreign], "DeleteMarkers": [marker]},
            {"Versions": [foreign]},
        ]
        storage.delete_objects.return_value = {}
        self.assertFalse(_remove_batch(storage, bucket, key))
        self.assertFalse(_remove_batch(storage, bucket, key))
        self.assertTrue(_remove_batch(storage, bucket, key))
        self.assertEqual([call.kwargs["Delete"]["Objects"] for call in storage.delete_objects.call_args_list],
                         [[{"Key": key, "VersionId": "null"}], [{"Key": key, "VersionId": "marker-1"}]])
        storage.delete_object.assert_not_called()


    async def test_group_request_redacts_only_confirmed_scope_and_retires_bound_attachment(self):
        from datetime import datetime, timezone
        from unittest.mock import Mock

        from botocore.exceptions import ClientError
        from sqlalchemy import select

        from app.models import ChannelAccount, Contact, Conversation, Message
        from app.models.catalog import MentionInbox
        from app.models.commercial import GroupTask
        from app.models.contact import ContactPhone
        from app.models.conversation import ConversationEvent
        from app.models.enums import ConversationStatus, MessageOrigin, MessageType, SenderType, WhatsAppProvider
        from app.schemas.message import serialize_message_out
        from app.services import privacy_attachments

        jid = "1999111-001@g.us"
        phone = "15550101000"
        own_id, other_id, opaque_id, hidden_msg_id = (uuid4() for _ in range(4))
        group_id, hidden_id, own_task_id, other_task_id = (uuid4() for _ in range(4))

        async with self.sessions.begin() as db:
            individual = await db.get(Conversation, self.thread)
            individual.status = ConversationStatus.open
            channel = await db.get(ChannelAccount, individual.channel_account_id)
            channel.provider = WhatsAppProvider.evolution_cloud
            group_contact = Contact(workspace_id=self.org, name="Grupo de apoio")
            db.add(group_contact)
            await db.flush()
            group_contact_id = group_contact.id
            db.add(ContactPhone(workspace_id=self.org, contact_id=group_contact_id, phone=jid))
            db.add_all([
                Conversation(id=group_id, workspace_id=self.org, contact_id=group_contact_id,
                             channel_account_id=channel.id, status=ConversationStatus.open,
                             channel_meta={"is_group": True, "group_jid": jid}, resolve_note="Notas do grupo"),
                Conversation(id=hidden_id, workspace_id=self.org, contact_id=group_contact_id,
                             channel_account_id=channel.id, is_private=True, assignee_id=self.agent,
                             channel_meta={"is_group": True, "group_jid": jid}),
            ])
            await db.flush()
            for key, participant, conversation_id, content in (
                (own_id, f"{phone}:12@s.whatsapp.net", group_id, "Dados do titular"),
                (other_id, "15550101999@s.whatsapp.net", group_id, "Mensagem de outra pessoa"),
                (opaque_id, f"{phone}@lid", group_id, "Identificador opaco"),
                (hidden_msg_id, f"{phone}@s.whatsapp.net", hidden_id, "Mensagem restrita"),
            ):
                db.add(Message(
                    id=key, workspace_id=self.org, conversation_id=conversation_id, sender_id=group_contact_id,
                    sender_type=SenderType.contact, origin=MessageOrigin.customer, content=content,
                    attachments=[{"key": f"{self.org}/{key}/0-laudo.pdf", "ready": True}] if key == own_id else [],
                    metadata_={"is_group": True, "group_jid": jid, "group_participant_id": participant,
                               "sender_name": "Nome vinculado" if key == own_id else "Outro nome"},
                ))
            await db.flush()
            for task_id, source_id, number, title in (
                (own_task_id, own_id, phone, "Nome e dados da tarefa do titular"),
                (other_task_id, other_id, "15550101999", "Tarefa diferente"),
            ):
                db.add(GroupTask(id=task_id, workspace_id=self.org, conversation_id=group_id, request_id=uuid4(),
                                 request_fingerprint="a" * 64, source_message_id=source_id,
                                 participant_id=f"{number}@s.whatsapp.net", participant_name=title, title=title,
                                 owner_id=self.agent, status="in_progress"))
            db.add_all([
                MentionInbox(workspace_id=self.org, user_id=self.agent, conversation_id=group_id,
                             message_id=own_id, snippet="Dados do titular"),
                MentionInbox(workspace_id=self.org, user_id=self.agent, conversation_id=group_id,
                             message_id=other_id, snippet="Mensagem de outra pessoa"),
                ConversationEvent(workspace_id=self.org, conversation_id=group_id, type="message_inbound",
                                  payload={"message_id": str(own_id), "preview": "Dados do titular"}),
                ConversationEvent(workspace_id=self.org, conversation_id=group_id, type="message_inbound",
                                  payload={"message_id": str(other_id), "preview": "Mensagem de outra pessoa"}),
            ])

        path = await self.create("group_erase")
        await self.verify(path)
        auth = self.auth["admin"]
        body = {"confirmed_group_phone": phone}
        subject = f"{self.root}/subjects/{self.contact}"
        await self.client.patch(subject, headers=auth, json={"retention_hold": True})
        held = await self.client.post(path + "/group-scope", headers=auth, json=body)
        self.assertEqual(held.status_code, 409, held.text)
        await self.client.patch(subject, headers=auth, json={"retention_hold": False})
        preview = await self.client.post(path + "/group-scope", headers=auth, json=body)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual({k: v for k, v in preview.json().items() if k != "scope"},
                         {"groups": 1, "messages": 1, "tasks": 1, "attachments": 1})

        invalid = await self.client.post(path + "/anonymize-group", headers=auth,
                                         json={**body, "scope": preview.json()["scope"], "confirmed": 1})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        async with self.sessions.begin() as db:
            task = await db.get(GroupTask, own_task_id)
            task.title = "Uma edição ocorrida após a conferência"
        stale = await self.client.post(path + "/anonymize-group", headers=auth,
                                       json={**body, "scope": preview.json()["scope"], "confirmed": True})
        self.assertEqual(stale.status_code, 409, stale.text)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Message, own_id)).content, "Dados do titular")

        checked = await self.client.post(path + "/group-scope", headers=auth, json=body)
        result = await self.client.post(path + "/anonymize-group", headers=auth,
                                        json={**body, "scope": checked.json()["scope"], "confirmed": True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "erasing")
        self.assertIsNone(result.json()["anonymized_at"])
        self.assertEqual(result.json()["attachment_purge"]["total"], 1)
        async with self.sessions() as db:
            hidden = await db.get(Message, hidden_msg_id)
            other = await db.get(Message, other_id)
            opaque = await db.get(Message, opaque_id)
            self.assertEqual([hidden.content, other.content, opaque.content],
                             ["Mensagem restrita", "Mensagem de outra pessoa", "Identificador opaco"])
            scrubbed = await db.get(Message, own_id)
            self.assertIsNone(scrubbed.content)
            self.assertTrue(serialize_message_out(scrubbed).anonymized)
            self.assertIsNone(serialize_message_out(scrubbed).group_participant_id)
            self.assertEqual(scrubbed.attachments, [])
            self.assertEqual((await db.get(Conversation, group_id)).channel_meta["group_jid"], jid)
            self.assertEqual((await db.get(Conversation, group_id)).resolve_note, "Notas do grupo")
            self.assertEqual((await db.get(Contact, self.contact)).name, "Synthetic Person")
            own_task = await db.get(GroupTask, own_task_id)
            self.assertIsNone(own_task.participant_id)
            self.assertIsNone(own_task.participant_name)
            self.assertEqual(own_task.title, "Tarefa de mensagem anonimizada")
            self.assertEqual(own_task.owner_id, self.agent)
            self.assertEqual(own_task.status, "in_progress")
            self.assertEqual((await db.get(GroupTask, other_task_id)).title, "Tarefa diferente")
            mentions = dict((await db.execute(select(MentionInbox.message_id, MentionInbox.snippet).where(
                MentionInbox.conversation_id == group_id,
            ))).all())
            self.assertIsNone(mentions[own_id])
            self.assertEqual(mentions[other_id], "Mensagem de outra pessoa")
            events = (await db.scalars(select(ConversationEvent).where(ConversationEvent.conversation_id == group_id))).all()
            events_by_message = {event.payload["message_id"]: event.payload for event in events}
            self.assertNotIn("preview", events_by_message[str(own_id)])
            self.assertEqual(events_by_message[str(other_id)]["preview"], "Mensagem de outra pessoa")

        storage = Mock()
        storage.get_bucket_versioning.return_value = {}
        storage.head_object.side_effect = ClientError({"Error":{"Code":"NoSuchKey"}}, "HeadObject")
        with patch.object(privacy_attachments, "get_minio_privacy_client", return_value=storage):
            async with self.sessions.begin() as db:
                self.assertTrue(await privacy_attachments.process_next(db, datetime.now(timezone.utc)))
        self.assertTrue(storage.delete_object.call_args.kwargs["Key"].endswith(f"{own_id}/0-laudo.pdf"))
        completed = await self.client.get(self.root + "/requests?status=completed", headers=auth)
        self.assertEqual(completed.json()[0]["kind"], "group_erase")
        audit = await self.client.get(self.root + "/audit?action=privacy.group_messages_anonymized", headers=auth)
        self.assertEqual(audit.json()[0]["changes"], {"groups": 1, "messages": 1, "tasks": 1, "attachments": 1})
        self.assertNotIn(phone, audit.text)
