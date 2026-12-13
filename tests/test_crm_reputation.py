"""Synthetic reputation API checks using an isolated database and MockTransport."""

import asyncio
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import UUID, uuid4


BACKEND = Path(__file__).resolve().parents[1] / "backend"
FIXTURE_LOCATION = "100010"
FIXTURE_ACCOUNT = "900090"
FIXTURE_REVIEW = "SyntheticReview"
REVIEWS_PATH = f"/v4/accounts/{FIXTURE_ACCOUNT}/locations/{FIXTURE_LOCATION}/reviews"
GOOGLE_CONNECT = {
    "account_id": FIXTURE_ACCOUNT,
    "client_id": "synthetic-client-id",
    "client_secret": "synthetic-client-secret",
    "refresh_token": "synthetic-refresh-token",
    "confirmed": True,
}


@unittest.skipUnless(os.getenv("RUN_CRM_REPUTATION_PG") == "1", "requires disposable local PostgreSQL")
class ReputationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        pg_bin = Path(os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin"))
        initdb = shutil.which("initdb") or pg_bin / "initdb.exe"
        pg_ctl = shutil.which("pg_ctl") or pg_bin / "pg_ctl.exe"
        if not Path(initdb).is_file() or not Path(pg_ctl).is_file():
            raise unittest.SkipTest("PostgreSQL initdb and pg_ctl are required")
        temp = TemporaryDirectory(prefix="crm-reputation-pg-")
        cls.addClassCleanup(temp.cleanup)
        cluster = Path(temp.name) / "pgdata"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subprocess.run(
            [initdb, "-D", cluster, "-U", "fixture", "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True, stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [pg_ctl, "-D", cluster, "-l", Path(temp.name) / "pg.log",
             "-o", f"-h 127.0.0.1 -p {port}", "-w", "start"],
            check=True, stdout=subprocess.DEVNULL,
        )
        cls.addClassCleanup(
            subprocess.run, [pg_ctl, "-D", cluster, "-m", "fast", "-w", "stop"],
            check=True, stdout=subprocess.DEVNULL,
        )
        cls.url = f"postgresql+asyncpg://fixture@127.0.0.1:{port}/postgres"
        sys.path.insert(0, str(BACKEND))
        cls.addClassCleanup(sys.path.remove, str(BACKEND))

    async def asyncSetUp(self):
        from fastapi import FastAPI
        import httpx
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.api.v1.reputation import router
        from app.core.config import settings
        from app.core.database import get_db
        from app.core.security import create_access_token
        from app.models.assist import AssistSettings
        from app.models.audit import SecurityAuditLog
        from app.models.base import Base
        from app.models.enums import WorkspaceRole
        from app.models.reputation import (
            ReputationGoogleLocation, ReputationModerationRequest, ReputationReclameAquiCompany, ReputationReply, ReputationReview,
        )
        from app.models.workspace import User, UserWorkspaceMembership, Workspace
        from app.services import assist, reputation

        for name, value in {
            "secret_key": secrets.token_hex(32),
            "credential_encryption_key": base64.b64encode(secrets.token_bytes(32)).decode(),
            "openai_api_key": "synthetic-assist-key",
        }.items():
            override = patch.object(settings, name, value)
            override.start()
            self.addCleanup(override.stop)
        engine = create_async_engine(self.url)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        models = (
            Workspace, User, UserWorkspaceMembership, SecurityAuditLog,
            ReputationGoogleLocation, ReputationReclameAquiCompany, ReputationReview, ReputationReply,
            ReputationModerationRequest, AssistSettings,
        )
        async with engine.begin() as conn:
            def reset_schema(sync_conn):
                tables = [model.__table__ for model in models]
                Base.metadata.drop_all(sync_conn, tables=tables)
                Base.metadata.create_all(sync_conn, tables=tables)

            await conn.run_sync(reset_schema)
        self.org, self.other = uuid4(), uuid4()
        self.user_ids = {name: uuid4() for name in ("admin", "agent", "supervisor", "outsider")}
        async with self.sessions.begin() as db:
            db.add_all([Workspace(id=id_, name="Synthetic workspace", slug=id_.hex) for id_ in (self.org, self.other)])
            db.add_all([
                User(id=id_, name=role, email=f"{id_.hex}@example.invalid", password_hash="fixture")
                for role, id_ in self.user_ids.items()
            ])
            await db.flush()
            db.add_all([
                UserWorkspaceMembership(
                    workspace_id=self.other if role == "outsider" else self.org, user_id=id_,
                    role=WorkspaceRole.admin if role == "outsider" else WorkspaceRole(role),
                )
                for role, id_ in self.user_ids.items()
            ])
        self.auth = {
            name: {"Authorization": f"Bearer {create_access_token(str(id_))}"}
            for name, id_ in self.user_ids.items()
        }
        self.root = f"/api/v1/workspaces/{self.org}/reputation"
        self.foreign_root = f"/api/v1/workspaces/{self.other}/reputation"
        self.location_route = f"/google/locations/{FIXTURE_LOCATION}"
        self.provider_requests = []
        self.provider_reply = None
        self.write_status = None
        self.write_started = None
        self.release_write = None
        self.write_mode = None
        self.bad_resource = False
        self.serve_reviews = True
        self.google_comment = "Synthetic Google review"
        self.assist_requests = []
        self.assist_text = "Agradecemos o relato. Sentimos muito pela experiência."
        self.assist_status = 200
        self.assist_started = self.release_assist = None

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
        app.dependency_overrides[get_db] = fixture_db
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid")
        self.addAsyncCleanup(self.client.aclose)
        mocked_http = patch.object(
            reputation, "google_http_client",
            side_effect=lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(self.google_response), follow_redirects=False, trust_env=False,
            ),
        )
        mocked_http.start()
        self.addCleanup(mocked_http.stop)
        assist_transport = patch.object(assist, "httpx", SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(self.assist_response), **kwargs),
            HTTPError=httpx.HTTPError,
        ))
        assist_transport.start()
        self.addCleanup(assist_transport.stop)
        assist_models = patch.dict(os.environ, {"CRM_ASSIST_MODELS": assist.DEFAULT_MODEL, "CRM_ASSIST_PRICE_USD": "{}"})
        assist_models.start()
        self.addCleanup(assist_models.stop)

    async def assist_response(self, request):
        import httpx

        self.assertEqual((request.method, str(request.url)), ("POST", "https://api.openai.com/v1/responses"))
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic-assist-key")
        self.assist_requests.append(json.loads(request.content))
        if self.assist_started is not None:
            self.assist_started.set()
            await self.release_assist.wait()
        return httpx.Response(self.assist_status, json={
            "status": "completed",
            "output": [{"type": "message", "content": [{
                "type": "output_text", "text": json.dumps({"text": self.assist_text, "source_ids": []}),
            }]}],
            "usage": {"input_tokens": 200, "output_tokens": 50, "input_tokens_details": {"cached_tokens": 20}},
        })

    async def set_assist_policy(self, *, enabled=True, model=None, workspace_id=None):
        from app.models.assist import AssistSettings
        from app.services import assist

        async with self.sessions.begin() as db:
            await db.merge(AssistSettings(workspace_id=workspace_id or self.org, enabled=enabled,
                                          model=model or assist.DEFAULT_MODEL))

    async def assist_events(self):
        from sqlalchemy import select
        from app.models.audit import SecurityAuditLog
        from app.services.reputation import ASSIST_ACTION

        async with self.sessions() as db:
            return (await db.scalars(select(SecurityAuditLog).where(
                SecurityAuditLog.workspace_id == self.org, SecurityAuditLog.action == ASSIST_ACTION,
            ).order_by(SecurityAuditLog.created_at))).all()

    async def google_response(self, request):
        import httpx

        self.provider_requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            self.assertEqual((request.method, request.url.path), ("POST", "/token"))
            self.assertEqual(parse_qs(request.content.decode()), {
                "client_id": [GOOGLE_CONNECT["client_id"]],
                "client_secret": [GOOGLE_CONNECT["client_secret"]],
                "refresh_token": [GOOGLE_CONNECT["refresh_token"]],
                "grant_type": ["refresh_token"],
            })
            return httpx.Response(200, json={
                "token_type": "Bearer", "access_token": "synthetic-access-token",
                "scope": "https://www.googleapis.com/auth/business.manage",
            })
        self.assertEqual(request.url.host, "mybusiness.googleapis.com")
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic-access-token")

        def review(review_id):
            document = {
                "name": f"{REVIEWS_PATH.removeprefix('/v4/')}/{review_id}",
                "reviewId": review_id,
                "reviewer": {"displayName": "Synthetic reviewer"},
                "starRating": "FIVE",
                "comment": self.google_comment,
                "createTime": "2026-12-01T12:00:00Z",
            }
            if self.provider_reply is not None:
                document["reviewReply"] = self.provider_reply
            return document

        if request.method == "GET" and request.url.path == REVIEWS_PATH:
            if not self.serve_reviews:
                return httpx.Response(200, json={})
            if request.url.params.get("pageToken") == "fixture-next-token":
                return httpx.Response(200, json={"reviews": [review("SyntheticReviewSecond")]})
            self.assertIn(request.url.params.get("pageSize"), {"1", "50"})
            return httpx.Response(200, json={"reviews": [review(FIXTURE_REVIEW)], "nextPageToken": "fixture-next-token"})
        if request.method == "GET" and request.url.path == f"{REVIEWS_PATH}/{FIXTURE_REVIEW}":
            return httpx.Response(200, json=review("UnrequestedReview" if self.bad_resource else FIXTURE_REVIEW))
        self.assertEqual((request.method, request.url.path), ("PUT", f"{REVIEWS_PATH}/{FIXTURE_REVIEW}/reply"))
        if self.write_started is not None:
            self.write_started.set()
            await self.release_write.wait()
        if self.write_mode == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if self.write_mode == "malformed":
            return httpx.Response(200, json={"unexpected": True})
        if self.write_status:
            return httpx.Response(self.write_status, json={"error": {"message": "unused details"}})
        self.provider_reply = {
            "comment": "Approved synthetic answer",
            "updateTime": "2026-12-01T12:05:00Z",
            "reviewReplyState": "PENDING",
        }
        self.assertEqual(json.loads(request.content), {"comment": "Approved synthetic answer"})
        return httpx.Response(200, json=self.provider_reply)

    async def call(self, method, path, role="agent", *, expected=200, root=None, **kwargs):
        response = await self.client.request(
            method, (root or self.root) + path, headers=self.auth[role], **kwargs,
        )
        self.assertEqual(response.status_code, expected, response.text)
        return response.json() if response.content else None

    async def manual(self, **overrides):
        return await self.call("POST", "/reviews/import", expected=201, json={
            "provider": "reclame_aqui", "source_account": "synthetic-business", "external_id": "RA-1",
            "source_url": "https://www.reclameaqui.com.br/synthetic-business/synthetic-complaint/",
            "title": "Synthetic complaint", "content": "Synthetic feedback", "rating": 8, **overrides,
        })

    async def connect(self):
        return await self.call("PUT", self.location_route, "admin", json=GOOGLE_CONNECT)

    async def official(self):
        await self.connect()
        page = await self.call("POST", self.location_route + "/sync", "supervisor", json={})
        return "/reviews/" + page["items"][0]["id"]

    async def approved(self, path):
        draft = await self.call("PUT", path + "/reply", json={"content": "Approved synthetic answer"})
        confirmed = {"revision": draft["revision"], "confirmed": True}
        approved = await self.call("POST", path + "/reply/approve", "supervisor", json=confirmed)
        self.assertEqual(approved["status"], "approved")
        return confirmed

    def provider_writes(self):
        return [request for request in self.provider_requests if request.method == "PUT"]

    async def test_assist_is_explicit_scoped_and_requires_workspace_policy(self):
        path = await self.official() + "/reply/suggest"
        self.provider_requests.clear()
        explicit = {"confirmed": True}
        for body in ({}, {"confirmed": False}, {"confirmed": 1}, {**explicit, "text": "Injected fixture"}):
            await self.call("POST", path, expected=422, json=body)
        await self.call("POST", path, "outsider", expected=403, json=explicit)
        await self.call("POST", path, "outsider", root=self.foreign_root, expected=404, json=explicit)
        await self.call("POST", path, expected=409, json=explicit)
        await self.set_assist_policy(enabled=False)
        await self.call("POST", path, expected=409, json=explicit)
        await self.set_assist_policy(model="synthetic-unavailable-model")
        await self.call("POST", path, expected=409, json=explicit)
        self.assertEqual(self.provider_requests, [])
        self.assertEqual(self.assist_requests, [])
        self.assertEqual(await self.assist_events(), [])

    async def test_manual_assist_masks_minimizes_and_leaves_approval_to_staff(self):
        from decimal import Decimal
        from app.services import reputation

        await self.set_assist_policy()
        raw = "Synthetic Reviewer relatou atraso. Contato fake@example.invalid e (11) 91234-5678. "
        review = await self.manual(content=raw + "x" * 1300 + " END-MARKER", author_name="Synthetic Reviewer")
        path = "/reviews/" + review["id"]
        self.assist_text = "Synthetic Reviewer, recebemos o relato. fake@example.invalid"
        response = await self.client.post(self.root + path + "/reply/suggest", headers=self.auth["agent"],
                                          json={"confirmed": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {"text": "[nome], recebemos o relato. [dado pessoal]"})
        sent, = self.assist_requests
        self.assertIs(sent["store"], False)
        self.assertEqual(sent["max_output_tokens"], 450)
        self.assertIn("resposta pública", sent["instructions"])
        context = json.loads(sent["input"])
        excerpt = context["messages"][0]["text"]
        self.assertEqual(context, {"messages": [{"role": "review", "text": excerpt}], "articles": []})
        self.assertEqual(len(excerpt), reputation.ASSIST_REVIEW_LIMIT)
        self.assertTrue(excerpt.startswith("[nome] relatou atraso. Contato [dado pessoal] e [dado pessoal]."))
        for omitted in ("END-MARKER", "Synthetic complaint", "RA-1", "fake@example.invalid", "91234-5678"):
            self.assertNotIn(omitted, sent["input"])
        event, = await self.assist_events()
        self.assertEqual(event.user_id, self.user_ids["agent"])
        self.assertEqual(event.target_id, UUID(review["id"]))
        actual = event.new_value
        self.assertEqual(Decimal(actual.pop("estimated_cost_usd")), Decimal("0.0000432"))
        self.assertEqual(actual, {"kind": "reputation_reply", "model": sent["model"], "status": "completed",
                                  "input_tokens": 200, "output_tokens": 50, "cached_input_tokens": 20})
        self.assertIsNone((await self.call("GET", path))["reply"])
        draft = await self.call("PUT", path + "/reply", json={"content": "Obrigado pelo relato. Vamos conversar em privado."})
        confirm = {"revision": draft["revision"], "confirmed": True}
        await self.call("POST", path + "/reply/approve", expected=403, json=confirm)
        approved = await self.call("POST", path + "/reply/approve", "supervisor", json=confirm)
        await self.call("POST", path + "/reply/suggest", json={"confirmed": True})
        self.assertEqual((await self.call("GET", path))["reply"], approved)
        self.assertEqual(self.provider_requests, [])

    async def test_google_assist_uses_only_scoped_live_review_text(self):
        await self.set_assist_policy()
        path = await self.official()
        self.google_comment = "Synthetic reviewer reports a late delivery."
        route = path + "/reply/suggest"
        explicit = {"confirmed": True}
        self.provider_requests.clear()
        await self.call("POST", route, json=explicit)
        self.assertEqual([(r.method, r.url.path) for r in self.provider_requests], [
            ("POST", "/token"), ("GET", f"{REVIEWS_PATH}/{FIXTURE_REVIEW}"),
        ])
        self.assertEqual(json.loads(self.assist_requests[0]["input"]), {
            "messages": [{"role": "review", "text": "[nome] reports a late delivery."}], "articles": [],
        })
        local, = (await self.call("GET", "/reviews"))["items"]
        self.assertIsNone(local["content"])
        self.assertIsNone(local["reply"])
        self.bad_resource = True
        await self.call("POST", route, expected=502, json=explicit)
        self.bad_resource = False
        self.google_comment = "  "
        await self.call("POST", route, expected=422, json=explicit)
        self.provider_reply = {"comment": "An existing reply", "reviewReplyState": "APPROVED"}
        await self.call("POST", route, expected=409, json=explicit)
        await self.call("DELETE", self.location_route, "admin", expected=204)
        await self.call("POST", route, expected=502, json=explicit)
        self.assertEqual(len(self.assist_requests), 1)
        self.assertEqual(self.provider_writes(), [])

    async def test_assist_bounds_and_counts_in_flight_requests_per_workspace(self):
        from app.services import reputation

        await self.set_assist_policy()
        await self.set_assist_policy(workspace_id=self.other)
        no_text = await self.manual(content=None, title=None, external_id="RA-empty")
        await self.call("POST", f"/reviews/{no_text['id']}/reply/suggest", expected=422, json={"confirmed": True})
        title_only = await self.manual(content=None)
        route = f"/reviews/{title_only['id']}/reply/suggest"
        foreign = await self.call("POST", "/reviews/import", "outsider", root=self.foreign_root, expected=201, json={
            "provider": "reclame_aqui", "external_id": "Foreign", "content": "Other workspace fixture",
            "source_url": "https://www.reclameaqui.com.br/synthetic-business/synthetic-complaint/",
        })
        self.assist_started, self.release_assist = asyncio.Event(), asyncio.Event()
        self.assist_text = "x" * (reputation.ASSIST_REPLY_LIMIT + 1)
        with patch.object(reputation, "ASSIST_REQUESTS_PER_MINUTE", 1):
            first = asyncio.create_task(self.call("POST", route, expected=502, json={"confirmed": True}))
            try:
                await asyncio.wait_for(self.assist_started.wait(), timeout=5)
                await self.call("POST", route, expected=429, json={"confirmed": True})
                started, = await self.assist_events()
                self.assertEqual(started.new_value["status"], "started")
            finally:
                self.release_assist.set()
                await first
            self.assist_text = "Agradecemos o relato."
            await self.call("POST", f"/reviews/{foreign['id']}/reply/suggest", "outsider", root=self.foreign_root,
                            json={"confirmed": True})
        failed, = await self.assist_events()
        self.assertEqual((failed.new_value["status"], failed.new_value["output_tokens"]), ("failed", 50))
        self.assertEqual(json.loads(self.assist_requests[0]["input"])["messages"][0]["text"], "Synthetic complaint")
        self.assist_status = 503
        await self.call("POST", route, expected=502, json={"confirmed": True})
        _, unavailable = await self.assist_events()
        self.assertEqual(unavailable.new_value["status"], "failed")
        self.assertNotIn("input_tokens", unavailable.new_value)

    async def test_manual_import_roles_revision_and_external_confirmation(self):
        review = await self.manual()
        path = "/reviews/" + review["id"]
        self.assertEqual((review["source"], review["rating_scale"]), ("manual", 10))
        self.assertEqual(review["provider"], "reclame_aqui")
        repeat = await self.call("POST", "/reviews/import", json={
            "provider": "reclame_aqui", "source_account": "synthetic-business", "external_id": "RA-1",
            "source_url": review["source_url"], "content": "Duplicate payload",
        })
        self.assertEqual((repeat["id"], repeat["content"]), (review["id"], review["content"]))
        await self.call("GET", path, "outsider", expected=403)
        await self.call("GET", path, "outsider", expected=404, root=self.foreign_root)
        await self.call("PUT", path + "/reply", "outsider", expected=404, root=self.foreign_root, json={
            "content": "Foreign draft",
        })
        draft = await self.call("PUT", path + "/reply", json={"content": "Synthetic draft"})
        original = {"revision": draft["revision"], "confirmed": True}
        await self.call("POST", path + "/reply/approve", expected=403, json=original)
        await self.call("POST", path + "/reply/confirm-external", "admin", expected=409, json=original)
        await self.call("POST", path + "/reply/approve", "admin", expected=422, json={
            **original, "confirmed": False,
        })
        await self.call("POST", path + "/reply/approve", "admin", expected=422, json={
            **original, "confirmed": 1,
        })
        await self.call("POST", path + "/reply/approve", "admin", json=original)
        changed = await self.call("PUT", path + "/reply", json={
            "revision": draft["revision"], "content": "Changed synthetic draft",
        })
        self.assertEqual(changed["status"], "draft")
        self.assertIsNone(changed["approved_by"])
        await self.call("POST", path + "/reply/approve", "admin", expected=409, json=original)
        current = {"revision": changed["revision"], "confirmed": True}
        await self.call("POST", path + "/reply/approve", "supervisor", json=current)
        self.assertEqual((await self.call("GET", path))["reply"]["status"], "approved")
        await self.call("POST", path + "/reply/publish", "admin", expected=409, json=current)
        first = await self.call("POST", path + "/reply/confirm-external", "admin", json=current)
        second = await self.call("POST", path + "/reply/confirm-external", "admin", json=current)
        self.assertEqual(first, second)
        self.assertEqual((first["status"], first["publication_mode"]), ("published_manually", "manual"))
        self.assertIsNone(first["publication_requested_by"])
        self.assertEqual(review["provider_console_url"], "https://www.reclameaqui.com.br/login/empresa/")
        inbox = await self.call("GET", "/reviews", params={"provider": "reclame_aqui", "reply_status": "published_manually"})
        self.assertEqual([row["id"] for row in inbox["items"]], [review["id"]])
        self.assertEqual(self.provider_requests, [])

    async def test_manual_source_validation_and_inbox_pagination(self):
        for source_url in (
            "http://www.reclameaqui.com.br/complaint/",
            "https://www.reclameaqui.com.br@example.invalid/complaint/",
            "https://www.reclameaqui.com.br.example.invalid/complaint/",
        ):
            await self.call("POST", "/reviews/import", expected=422, json={
                "provider": "reclame_aqui", "external_id": "RA-2", "source_url": source_url,
            })
        await self.call("POST", "/reviews/import", expected=422, json={
            "provider": "reclame_aqui", "external_id": "RA-3",
            "source_url": "https://www.reclameaqui.com.br/synthetic-business/synthetic-complaint/",
            "content": "Synthetic data\x00",
        })
        await self.call("POST", "/reviews/import", expected=422, json={
            "provider": "google_business", "external_id": "GB-1",
            "source_url": "https://www.google.com/maps/place/Synthetic", "source": "official_api",
        })
        await self.manual()
        fallback = await self.manual(
            provider="google_business", source_url="https://www.google.com/maps/place/Synthetic", rating=5,
        )
        self.assertEqual(fallback["source"], "manual")
        first = await self.call("GET", "/reviews", params={"limit": 1})
        second = await self.call("GET", "/reviews", params={"limit": 1, "offset": first["next_offset"]})
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        self.assertIsNone(second["next_offset"])
        foreign = await self.call("POST", "/reviews/import", "outsider", root=self.foreign_root, expected=201, json={
            "provider": "reclame_aqui", "source_account": "synthetic-business", "external_id": "RA-1",
            "source_url": "https://www.reclameaqui.com.br/synthetic-business/synthetic-complaint/",
        })
        self.assertEqual([row["id"] for row in (await self.call(
            "GET", "/reviews", "outsider", root=self.foreign_root,
        ))["items"]], [foreign["id"]])
        self.assertEqual(self.provider_requests, [])

    async def test_google_location_scope_paging_and_live_content(self):
        from sqlalchemy import select
        from app.models.reputation import ReputationGoogleLocation, ReputationReview

        await self.call("PUT", self.location_route, expected=403, json=GOOGLE_CONNECT)
        self.assertEqual(self.provider_requests, [])
        self.assertEqual(await self.connect(), {
            "location_id": FIXTURE_LOCATION, "account_id": FIXTURE_ACCOUNT, "connected": True,
        })
        await self.call("PUT", self.location_route, "outsider", expected=409, root=self.foreign_root, json=GOOGLE_CONNECT)
        self.assertEqual(await self.call("GET", "/google/locations", "outsider", root=self.foreign_root), [])
        await self.call("POST", self.location_route + "/sync", expected=403, json={})
        await self.call("POST", self.location_route + "/sync", "outsider", expected=404, root=self.foreign_root, json={})
        page = await self.call("POST", self.location_route + "/sync", "supervisor", json={})
        first = page["items"][0]
        self.assertEqual((first["source"], first["content_state"]), ("official_api", "live"))
        self.assertEqual(first["content"], "Synthetic Google review")
        again = await self.call("POST", self.location_route + "/sync", "admin", json={})
        self.assertEqual(again["items"][0]["id"], first["id"])
        second = await self.call("POST", self.location_route + "/sync", "supervisor", json={
            "page_token": page["next_page_token"],
        })
        self.assertIsNone(second["next_page_token"])
        self.assertEqual(second["items"][0]["external_id"], "SyntheticReviewSecond")
        persisted = (await self.call("GET", "/reviews", params={"source": "official_api"}))["items"]
        self.assertEqual(len(persisted), 2)
        self.assertTrue(all(row["content_state"] == "live_required" and row["content"] is None for row in persisted))
        self.assertEqual((await self.call("GET", "/reviews/" + first["id"]))["content"], first["content"])
        async with self.sessions() as db:
            location = await db.get(ReputationGoogleLocation, FIXTURE_LOCATION)
            self.assertNotIn(GOOGLE_CONNECT["refresh_token"], location.encrypted_credentials)
            rows = (await db.scalars(select(ReputationReview))).all()
            self.assertTrue(all(row.content is None and row.author_name is None and row.rating is None for row in rows))
        await self.call("DELETE", self.location_route, "admin", expected=204)
        unavailable = await self.call("GET", "/reviews/" + first["id"])
        self.assertEqual((unavailable["content_state"], unavailable["provider_error"]), ("unavailable", "google_disconnected"))
        self.assertEqual(self.provider_writes(), [])

    async def test_concurrent_ambiguous_publish_and_read_only_reconciliation(self):
        from sqlalchemy import select
        from app.models.audit import SecurityAuditLog

        path = await self.official()
        draft = await self.call("PUT", path + "/reply", json={"content": "Approved synthetic answer"})
        confirmed = {"revision": draft["revision"], "confirmed": True}
        await self.call("POST", path + "/reply/publish", "admin", expected=409, json=confirmed)
        await self.call("POST", path + "/reply/approve", "admin", json=confirmed)
        self.assertEqual(self.provider_writes(), [])
        self.write_started, self.release_write = asyncio.Event(), asyncio.Event()
        self.write_mode = "timeout"
        publish = asyncio.create_task(self.call("POST", path + "/reply/publish", "admin", json=confirmed))
        try:
            await asyncio.wait_for(self.write_started.wait(), timeout=5)
            overlapping = await self.call("POST", path + "/reply/publish", "supervisor", json=confirmed)
            self.assertEqual(overlapping["status"], "publishing")
        finally:
            self.release_write.set()
            first = await publish
        self.assertEqual(first["status"], "unknown")
        again = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual(again, first)
        await self.call("PUT", path + "/reply", expected=409, json={
            "revision": draft["revision"], "content": "Unsafe second draft",
        })
        unknown = await self.call("POST", path + "/reply/reconcile", "supervisor", json=confirmed)
        self.assertEqual((unknown["status"], unknown["failure_code"]), ("unknown", "google_reply_not_observed"))
        self.provider_reply = {"comment": "Different provider reply", "reviewReplyState": "APPROVED"}
        mismatch = await self.call("POST", path + "/reply/reconcile", "supervisor", json=confirmed)
        self.assertEqual((mismatch["status"], mismatch["failure_code"]), ("unknown", "google_reply_mismatch"))
        self.provider_reply["comment"] = "Approved synthetic answer"
        published = await self.call("POST", path + "/reply/reconcile", "supervisor", json=confirmed)
        self.assertEqual(published["status"], "published")
        self.assertEqual(published["publication_requested_by"], str(self.user_ids["admin"]))
        self.assertEqual(len(self.provider_writes()), 1)
        async with self.sessions() as db:
            for action in ("publication_requested", "reconciled_published"):
                events = (await db.scalars(select(SecurityAuditLog).where(
                    SecurityAuditLog.action == f"reputation.{action}",
                ))).all()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].new_value, {"revision": draft["revision"]})

    async def test_google_submission_moderation_and_repeat(self):
        path = await self.official()
        confirmed = await self.approved(path)
        await self.call("POST", path + "/reply/confirm-external", "admin", expected=409, json=confirmed)
        submitted = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual(submitted["status"], "submitted")
        self.assertIsNone(submitted["published_at"])
        self.assertEqual((await self.call("GET", path))["provider_reply"]["moderation_state"], "PENDING")
        self.provider_reply["reviewReplyState"] = "APPROVED"
        result = await self.call("POST", path + "/reply/reconcile", "admin", json=confirmed)
        self.assertEqual(result["status"], "published")
        self.assertEqual(await self.call("POST", path + "/reply/publish", "admin", json=confirmed), result)
        self.assertEqual(len(self.provider_writes()), 1)

    async def test_cancelled_publisher_leaves_reconcilable_claim(self):
        from app.models.reputation import ReputationReply
        from app.services.reputation import PUBLISH_RECHECK_AFTER

        path = await self.official()
        confirmed = await self.approved(path)
        self.write_started, self.release_write = asyncio.Event(), asyncio.Event()
        publish = asyncio.create_task(self.call("POST", path + "/reply/publish", "admin", json=confirmed))
        try:
            await asyncio.wait_for(self.write_started.wait(), timeout=5)
        finally:
            publish.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await publish
        again = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual(again["status"], "publishing")
        self.assertEqual(await self.call("POST", path + "/reply/reconcile", "admin", json=confirmed), again)
        async with self.sessions.begin() as db:
            row = await db.get(ReputationReply, UUID(path.rsplit("/", 1)[1]))
            row.publication_requested_at = datetime.now(timezone.utc) - 2 * PUBLISH_RECHECK_AFTER
        unknown = await self.call("POST", path + "/reply/reconcile", "admin", json=confirmed)
        self.assertEqual((unknown["status"], unknown["failure_code"]), ("unknown", "google_reply_not_observed"))
        self.assertEqual(await self.call("POST", path + "/reply/publish", "admin", json=confirmed), unknown)
        self.assertEqual(len(self.provider_writes()), 1)

    async def test_definitive_failure_can_be_revised_and_existing_reply_is_preserved(self):
        path = await self.official()
        confirmed = await self.approved(path)
        self.write_status = 403
        failure = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual((failure["status"], failure["failure_code"]), ("failed", "google_access_denied"))
        revised = await self.call("PUT", path + "/reply", json={
            "revision": confirmed["revision"], "content": "Revised synthetic answer",
        })
        await self.call("POST", path + "/reply/publish", "admin", expected=409, json=confirmed)
        confirmed["revision"] = revised["revision"]
        await self.call("POST", path + "/reply/approve", "admin", json=confirmed)
        self.provider_reply = {"comment": "Already answered externally", "reviewReplyState": "APPROVED"}
        failure = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual((failure["status"], failure["failure_code"]), ("failed", "google_reply_exists"))
        self.assertEqual(len(self.provider_writes()), 1)

    async def test_unexpected_review_never_sends_and_unconfirmed_write_is_blocked(self):
        path = await self.official()
        confirmed = await self.approved(path)
        self.bad_resource = True
        failure = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual((failure["status"], failure["failure_code"]), ("failed", "google_unexpected_review"))
        self.assertEqual(self.provider_writes(), [])
        revised = await self.call("PUT", path + "/reply", json={
            "revision": confirmed["revision"], "content": "Approved synthetic answer",
        })
        confirmed["revision"] = revised["revision"]
        await self.call("POST", path + "/reply/approve", "admin", json=confirmed)
        self.bad_resource = False
        self.write_mode = "malformed"
        unknown = await self.call("POST", path + "/reply/publish", "admin", json=confirmed)
        self.assertEqual((unknown["status"], unknown["failure_code"]), ("unknown", "google_unconfirmed_reply"))
        self.assertEqual(await self.call("POST", path + "/reply/publish", "admin", json=confirmed), unknown)
        self.assertEqual(len(self.provider_writes()), 1)


if __name__ == "__main__":
    unittest.main()
