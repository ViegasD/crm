"""Media-assist API tests using disposable PostgreSQL and synthetic provider fixtures."""

import os
from pathlib import Path
import sys
import unittest
from uuid import uuid4

BACKEND = Path(__file__).resolve().parents[1] / "backend"


@unittest.skipUnless(os.getenv("CRM_ASSIST_MEDIA_TEST_URL"), "requires disposable loopback PostgreSQL")
class AssistMediaTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url
        from unittest.mock import patch

        url = make_url(os.environ["CRM_ASSIST_MEDIA_TEST_URL"])
        if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1":
            raise RuntimeError("Use a disposable PostgreSQL server at 127.0.0.1.")
        admin = create_engine(url.set(drivername="postgresql+psycopg2"), isolation_level="AUTOCOMMIT")
        cls.addClassCleanup(admin.dispose)
        name = "crm_assist_media_" + uuid4().hex
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))

        def cleanup():
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))

        cls.addClassCleanup(cleanup)
        cls.url = url.set(drivername="postgresql+asyncpg", database=name)
        env = patch.dict(os.environ, {"DATABASE_URL": cls.url.render_as_string(hide_password=False)})
        env.start()
        cls.addClassCleanup(env.stop)
        sys.path.insert(0, str(BACKEND))
        cls.addClassCleanup(sys.path.remove, str(BACKEND))
        config = Config(str(BACKEND / "alembic.ini"))
        config.set_main_option("script_location", str(BACKEND / "migrations"))
        command.upgrade(config, "202612100013")

    async def asyncSetUp(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from unittest.mock import patch

        from app.api.v1.assist_media import router
        from app.core.config import settings
        from app.core.database import get_db
        from app.core.dependencies import get_current_user
        from app.models.assist import AssistSettings
        from app.models.channel import ChannelAccount
        from app.models.contact import Contact
        from app.models.conversation import Conversation, Message
        from app.models.enums import ChannelType, MessageType, SenderType
        from app.models.workspace import User, UserWorkspaceMembership, Workspace

        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with self.sessions.begin() as db:
            self.workspace = Workspace(id=uuid4(), name="Empresa sintética", slug=uuid4().hex)
            self.staff = User(id=uuid4(), name="Atendente", email=f"{uuid4()}@example.invalid", password_hash="test")
            self.peer = User(id=uuid4(), name="Outro", email=f"{uuid4()}@example.invalid", password_hash="test")
            db.add_all([self.workspace, self.staff, self.peer])
            await db.flush()
            db.add_all([
                UserWorkspaceMembership(user_id=self.staff.id, workspace_id=self.workspace.id),
                UserWorkspaceMembership(user_id=self.peer.id, workspace_id=self.workspace.id),
                AssistSettings(workspace_id=self.workspace.id, enabled=True, model="gpt-5-mini"),
            ])
            channel = ChannelAccount(id=uuid4(), workspace_id=self.workspace.id, channel_type=ChannelType.whatsapp,
                                     display_name="WhatsApp sintético")
            contact = Contact(id=uuid4(), workspace_id=self.workspace.id, name="Contato sintético")
            db.add_all([channel, contact])
            await db.flush()
            self.conversation = Conversation(id=uuid4(), workspace_id=self.workspace.id, contact_id=contact.id,
                                             channel_account_id=channel.id, is_private=True, assignee_id=self.staff.id)
            db.add(self.conversation)
            await db.flush()
            message_id = uuid4()
            self.key_prefix = f"{self.workspace.id}/{message_id}/"
            self.message = Message(
                id=message_id, workspace_id=self.workspace.id, conversation_id=self.conversation.id,
                sender_type=SenderType.contact, sender_id=contact.id, type=MessageType.audio,
                attachments=[
                    {"key": self.key_prefix + f"{index}-private.{ext}", "mimeType": mime, "ready": True,
                     "bucket": "fixture-bucket", "url": "https://never-used.example.invalid/private"}
                    for index, (ext, mime) in enumerate(
                        (("wav", "audio/wav"), ("png", "image/png"), ("pdf", "application/pdf"))
                    )
                ],
            )
            db.add(self.message)
        self.actor = self.staff

        async def get_actor():
            return self.actor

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
        app.dependency_overrides.update({get_db: fixture_db, get_current_user: get_actor})
        self.http = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.http.aclose)
        for name, value in {"minio_bucket": "fixture-bucket", "openai_api_key": "not-a-real-key"}.items():
            context = patch.object(settings, name, value)
            context.start()
            self.addCleanup(context.stop)
        self.env = patch.dict(os.environ, {
            "CRM_ASSIST_MODELS": "gpt-5-mini",
            **{f"CRM_ASSIST_MEDIA_{kind}_WORKSPACES": str(self.workspace.id) for kind in ("AUDIO", "IMAGE", "DOCUMENT")},
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = (f"/api/v1/workspaces/{self.workspace.id}/conversations/{self.conversation.id}"
                     f"/messages/{self.message.id}/attachments")

    async def test_review_outputs_and_usage_use_only_server_object(self):
        from io import BytesIO
        from unittest.mock import Mock, patch

        import httpx
        from sqlalchemy import select
        from app.models.assist import AssistRun
        from app.services import assist_media

        calls = []
        objects = {
            self.key_prefix + "0-private.wav": (b"RIFF\x24\0\0\0WAVEsynthetic", "audio/wav"),
            self.key_prefix + "1-private.png": (b"\x89PNG\r\n\x1a\nsynthetic", "image/png"),
            self.key_prefix + "2-private.pdf": (b"%PDF-1.4\nsynthetic", "application/pdf"),
        }
        streams = []

        def fetch(*, Bucket, Key):
            self.assertEqual(Bucket, "fixture-bucket")
            data, mime = objects[Key]
            body = BytesIO(data)
            streams.append(body)
            return {"Body": body, "ContentLength": len(data), "ContentType": mime}

        async def provider(request):
            import json
            self.assertEqual(str(request.url.host), "api.openai.com")
            body = await request.aread()
            self.assertNotIn(b"private.", body)
            self.assertNotIn(b"never-used", body)
            calls.append(request.url.path)
            if request.url.path == "/v1/audio/transcriptions":
                self.assertIn(b"gpt-transcribe", body)
                self.assertIn(b"RIFF", body)
                return httpx.Response(200, json={
                    "text": "Transcrição sintética.", "usage": {"type": "duration", "seconds": 42.75},
                })
            payload = json.loads(body)
            self.assertEqual(payload["model"], "gpt-6-luna")
            self.assertFalse(payload["store"])
            self.assertNotIn("tools", payload)
            part = payload["input"][0]["content"][1]
            self.assertIn(part["type"], {"input_image", "input_file"})
            self.assertTrue(part.get("image_url", part.get("file_data", "")).startswith("data:"))
            return httpx.Response(200, json={"status": "completed", "output": [{
                "type": "message", "content": [{"type": "output_text", "text": "Resumo sintético."}],
            }], "usage": {"input_tokens": 11, "output_tokens": 3}})

        with patch.object(assist_media, "get_minio_client", return_value=Mock(get_object=fetch)), patch.object(
            assist_media, "_provider_client", side_effect=lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider)),
        ):
            for index, expected in enumerate(("transcript", "image_summary", "document_summary")):
                status = await self.http.get(f"{self.path}/{index}/assist")
                self.assertTrue(status.json()["available"])
                response = await self.http.post(f"{self.path}/{index}/assist", json={"confirm_unredacted_upload": True})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["kind"], expected)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(calls, ["/v1/audio/transcriptions", "/v1/responses", "/v1/responses"])
        self.assertTrue(all(stream.closed for stream in streams))
        async with self.sessions() as db:
            runs = (await db.scalars(select(AssistRun).where(AssistRun.workspace_id == self.workspace.id))).all()
            self.assertEqual({(run.kind, run.status) for run in runs}, {
                ("transcript", "completed"), ("image_summary", "completed"), ("document_summary", "completed"),
            })
            from decimal import Decimal

            transcript = next(run for run in runs if run.kind == "transcript")
            self.assertEqual(transcript.audio_seconds, Decimal("42.750"))
            self.assertEqual(transcript.estimated_cost_usd, Decimal("0.003206250"))

    async def test_denials_and_quota_never_read_storage_or_call_provider(self):
        from unittest.mock import patch

        from app.services import assist_media

        endpoint = self.path + "/0/assist"
        with patch.object(assist_media, "get_minio_client") as storage, patch.object(assist_media, "_provider_client") as provider:
            self.actor = self.peer
            self.assertEqual((await self.http.post(endpoint, json={"confirm_unredacted_upload": True})).status_code, 404)
            self.actor = self.staff
            unknown_workspace = endpoint.replace(str(self.workspace.id), str(uuid4()), 1)
            self.assertEqual((await self.http.post(unknown_workspace, json={"confirm_unredacted_upload": True})).status_code, 403)
            self.assertEqual((await self.http.post(endpoint, json={"confirm_unredacted_upload": False})).status_code, 422)
            self.assertEqual((await self.http.post(endpoint, json={
                "confirm_unredacted_upload": True, "url": "https://input.example.invalid",
            })).status_code, 422)
            with patch.dict(os.environ, {"CRM_ASSIST_MEDIA_AUDIO_WORKSPACES": ""}):
                self.assertFalse((await self.http.get(endpoint)).json()["available"])
                self.assertEqual((await self.http.post(endpoint, json={"confirm_unredacted_upload": True})).status_code, 409)
            with patch.object(assist_media, "DAILY_MEDIA_LIMIT", 0):
                self.assertEqual((await self.http.post(endpoint, json={"confirm_unredacted_upload": True})).status_code, 429)
            storage.assert_not_called()
            provider.assert_not_called()

    async def test_bound_object_and_content_verified_before_provider(self):
        from io import BytesIO
        from unittest.mock import Mock, patch

        from sqlalchemy import select
        from app.models.assist import AssistRun
        from app.models.conversation import Message
        from app.services import assist_media

        async with self.sessions.begin() as db:
            message = await db.get(Message, self.message.id)
            message.attachments = [
                {**message.attachments[0], "key": f"{self.workspace.id}/{uuid4()}/0-someone-elses.wav"},
                *message.attachments[1:],
            ]
        oversized = BytesIO()
        invalid = BytesIO(b"Not an image")
        get_object = Mock(side_effect=[
            {"Body": oversized, "ContentLength": 6 * 1024**2, "ContentType": "image/png"},
            {"Body": invalid, "ContentLength": 12, "ContentType": "image/png"},
        ])
        with patch.object(assist_media, "get_minio_client", return_value=Mock(get_object=get_object)), patch.object(
            assist_media, "_provider_client",
        ) as provider:
            ready = {"confirm_unredacted_upload": True}
            self.assertEqual((await self.http.post(self.path + "/0/assist", json=ready)).status_code, 409)
            get_object.assert_not_called()
            self.assertEqual((await self.http.post(self.path + "/1/assist", json=ready)).status_code, 413)
            self.assertEqual((await self.http.post(self.path + "/1/assist", json=ready)).status_code, 415)
            provider.assert_not_called()
        self.assertTrue(oversized.closed and invalid.closed)
        async with self.sessions() as db:
            statuses = (await db.scalars(select(AssistRun.status).where(
                AssistRun.workspace_id == self.workspace.id,
            ))).all()
            self.assertEqual(statuses, ["failed", "failed"])

    async def test_parallel_calls_reserve_quota_before_reading(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        from app.services import assist_media

        with patch.object(assist_media, "MINUTE_MEDIA_LIMIT", 1), patch.object(
            assist_media, "read_object", AsyncMock(return_value=b"synthetic"),
        ) as storage, patch.object(assist_media, "analyze", AsyncMock(return_value=("Texto", {}))) as provider:
            results = await asyncio.gather(*(
                self.http.post(self.path + "/0/assist", json={"confirm_unredacted_upload": True}) for _ in range(2)
            ))
            self.assertEqual(sorted(result.status_code for result in results), [200, 429])
            storage.assert_awaited_once()
            provider.assert_awaited_once()

    async def test_privacy_blocks_availability_and_rechecks_before_upload(self):
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock, patch

        from app.models.privacy import PrivacySubject
        from app.services import assist_media

        scope = (self.workspace.id, self.conversation.contact_id)
        endpoint = self.path + "/0/assist"
        ready = {"confirm_unredacted_upload": True}
        async with self.sessions.begin() as db:
            db.add(PrivacySubject(workspace_id=scope[0], contact_id=scope[1], consent="withdrawn"))

        with patch.object(assist_media, "read_object", AsyncMock()) as storage, patch.object(
            assist_media, "analyze", AsyncMock(),
        ) as provider:
            self.assertEqual((await self.http.get(endpoint)).status_code, 409)
            self.assertEqual((await self.http.post(endpoint, json=ready)).status_code, 409)
            async with self.sessions.begin() as db:
                subject = await db.get(PrivacySubject, scope)
                subject.consent = "granted"
                subject.anonymized_at = datetime.now(timezone.utc)
            self.assertEqual((await self.http.post(endpoint, json=ready)).status_code, 409)
            storage.assert_not_awaited()
            async with self.sessions.begin() as db:
                (await db.get(PrivacySubject, scope)).anonymized_at = None

            async def withdraw_during_read(_media):
                async with self.sessions.begin() as db:
                    (await db.get(PrivacySubject, scope)).consent = "withdrawn"
                return b"synthetic"

            storage.side_effect = withdraw_during_read
            self.assertEqual((await self.http.post(endpoint, json=ready)).status_code, 409)
            storage.assert_awaited_once()
            provider.assert_not_awaited()
