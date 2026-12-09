"""Run only against a fresh PostgreSQL database on the test workstation."""

import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4


@unittest.skipUnless(os.getenv("RUN_CRM_ROUTER_PG") == "1", "Set RUN_CRM_ROUTER_PG=1 for disposable PostgreSQL")
class CRMIntegrationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        directory = os.getenv("PG_TEST_BIN", r"C:\Program Files\PostgreSQL\16\bin")
        initdb = shutil.which("initdb") or str(Path(directory) / "initdb.exe")
        pg_ctl = shutil.which("pg_ctl") or str(Path(directory) / "pg_ctl.exe")
        if not Path(initdb).is_file() or not Path(pg_ctl).is_file():
            raise unittest.SkipTest("Local PostgreSQL binaries required")
        temp = TemporaryDirectory(prefix="crm-whatsapp-pg-")
        cls.addClassCleanup(temp.cleanup)
        cluster = str(Path(temp.name) / "data")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subprocess.run([initdb, "-D", cluster, "-U", "router_fixture", "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run([pg_ctl, "-D", cluster, "-l", str(Path(temp.name) / "pg.log"),
                        "-o", f"-h 127.0.0.1 -p {port}", "-w", "start"], check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(subprocess.run, [pg_ctl, "-D", cluster, "-m", "fast", "-w", "stop"],
                            check=True, stdout=subprocess.DEVNULL)
        cls.pg_port = port
        import base64
        env = patch.dict(os.environ, {
            "DATABASE_URL": f"postgresql+asyncpg://router_fixture@127.0.0.1:{port}/postgres",
            "SECRET_KEY": "fixture-local-account-authentication-only",
            "CREDENTIAL_ENCRYPTION_KEY": base64.b64encode(os.urandom(32)).decode(),
            "WHATSAPP_ROUTER_META_APP_ID": "11",
            "WHATSAPP_ROUTER_INBOUND_TOKEN": "fixture-delivery-to-crm",
            "WHATSAPP_ROUTER_TOKEN": "fixture-crm-to-router",
            "WHATSAPP_ROUTER_URL": "http://localhost",
        })
        env.start()
        cls.addClassCleanup(env.stop)

    async def asyncSetUp(self):
        import httpx
        from app.core.database import AsyncSessionLocal, engine
        from app.models import Base, ChannelAccount, ChannelType, User, UserWorkspaceMembership, WhatsAppProvider, Workspace, WorkspaceRole
        from app.main import app

        self.AsyncSessionLocal = AsyncSessionLocal
        self.addAsyncCleanup(engine.dispose)
        self.app = app
        self.org, self.other, self.account, self.user, self.outsider = (uuid4() for _ in range(5))
        await engine.dispose()
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.AsyncSessionLocal() as db:
            db.add_all([
                Workspace(id=self.org, name="Test new workspace", slug=str(self.org)),
                Workspace(id=self.other, name="Test unrelated workspace", slug=str(self.other)),
                User(id=self.user, name="Fixture user", email=f"{self.user}@example.invalid", password_hash="test-only"),
                User(id=self.outsider, name="Outside user", email=f"{self.outsider}@example.invalid", password_hash="test-only"),
            ])
            await db.flush()
            db.add_all([
                UserWorkspaceMembership(user_id=self.user, workspace_id=self.org, role=WorkspaceRole.admin),
                UserWorkspaceMembership(user_id=self.outsider, workspace_id=self.other),
                ChannelAccount(id=self.account, workspace_id=self.org, channel_type=ChannelType.whatsapp,
                               provider=WhatsAppProvider.meta_cloud, display_name="Fixture WhatsApp",
                               phone_number_id="31", waba_id="21"),
            ])
            await db.commit()
        enrollment = patch.dict(os.environ, {"WHATSAPP_ROUTER_CONNECTION_IDS": str(self.account)})
        enrollment.start()
        self.addCleanup(enrollment.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://crm.local")
        self.addAsyncCleanup(self.client.aclose)

    def envelope(self, kind, payload, *, org=None, number="31"):
        return {"id": "0" * 64, "workspace_id": str(org or self.org), "connection_id": str(self.account),
                "app_id": "11", "waba_id": "21", "phone_number_id": number, "kind": kind, "payload": payload}

    async def relay(self, envelope, credential="fixture-delivery-to-crm"):
        return await self.client.post("/api/v1/internal/whatsapp-shared/deliveries", json=envelope,
                                      headers={"Authorization": f"Bearer {credential}"})

    def webhook(self, **value):
        return self.envelope("webhook", {
            "object": "whatsapp_business_account", "entry": [{"id": "21", "changes": [{
                "field": "messages", "value": {"metadata": {"phone_number_id": "31"}, **value},
            }]}],
        })

    def inbound(self):
        return self.webhook(messages=[{
            "id": "wamid.incoming", "from": "5511000000000", "timestamp": "1700000000",
            "type": "text", "text": {"body": "Olá, preciso de ajuda"},
        }])

    async def test_authentication_scope_dedup_and_two_way_projection(self):
        from sqlalchemy import select
        from app.models import Conversation, Message

        event = self.inbound()
        self.assertEqual((await self.relay(event, "not-authorized")).status_code, 401)
        self.assertEqual((await self.relay({**event, "workspace_id": str(self.other)})).status_code, 403)
        self.assertEqual((await self.relay(event)).status_code, 200)
        self.assertEqual((await self.relay(event)).status_code, 200)
        graph = {"type": "text", "to": "5511000000000", "text": {"body": "Resposta no GUTO"}}
        observation = self.envelope("outbound", {
            "message_id": "wamid.out", "graph_payload": graph, "origin_product": "guto",
        })
        self.assertEqual((await self.relay(observation)).status_code, 200)
        self.assertEqual((await self.relay(observation)).status_code, 200)
        for state in ("read", "delivered"):
            self.assertEqual((await self.relay(self.webhook(statuses=[{"id": "wamid.out", "status": state}]))).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            rows = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
            self.assertEqual(len(rows), 2)
            outbound = next(msg for msg in rows if msg.sender_type.value == "agent")
            self.assertEqual(outbound.metadata_["shared_whatsapp_origin"], "guto")
            self.assertEqual(outbound.metadata_["delivery_status"], "read")
            self.assertEqual((await db.scalar(select(Conversation).where(
                Conversation.workspace_id == self.org))).unread_agent_count, 1)

    async def test_crm_send_uses_persisted_identity_and_reconciles(self):
        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message, MessageIdentity
        from app.services.shared_whatsapp import send_pending_once

        await self.relay(self.inbound())
        async with self.AsyncSessionLocal() as db:
            thread = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        path = f"/api/v1/workspaces/{self.org}/conversations/{thread}/messages"
        header = {"Authorization": "Bearer " + create_access_token(str(self.user)), "Idempotency-Key": str(uuid4())}
        def request():
            return self.client.post(path, json={"content": "Resposta no CRM"}, headers=header)
        first, replay = await request(), await request()
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["id"], replay.json()["id"])
        outbound_id = first.json()["id"]

        def graph(request):
            import json
            body = json.loads(request.content)
            self.assertEqual((body["workspace_id"], body["request_id"]), (str(self.org), outbound_id))
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-crm-to-router")
            return httpx.Response(200, json={"messages": [{"id": "wamid.out-crm"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(graph)) as broker:
            await send_pending_once(broker)
        async with self.AsyncSessionLocal() as db:
            row = await db.get(Message, outbound_id)
            self.assertEqual(row.metadata_["delivery_status"], "sent")
            identity = await db.scalar(select(MessageIdentity).where(MessageIdentity.wamid == "wamid.out-crm"))
            self.assertEqual(str(identity.message_id), outbound_id)

    async def test_websocket_checks_membership(self):
        from app.core.security import create_access_token
        from app.websocket.handlers import router

        async def attempt(user):
            from unittest.mock import AsyncMock
            route = next(route for route in router.routes if route.path.startswith("/ws/"))
            websocket = AsyncMock()
            websocket.query_params = {"token": create_access_token(str(user))}
            from fastapi import WebSocketDisconnect
            websocket.receive_text.side_effect = WebSocketDisconnect()
            with (
                patch("app.websocket.handlers.manager.connect", AsyncMock()) as connect,
                patch("app.websocket.handlers.mark_agent_active", AsyncMock(), create=True),
            ):
                await route.endpoint(websocket, str(self.org))
                return websocket, connect.await_count

        rejected, connects = await attempt(self.outsider)
        rejected.close.assert_awaited_once_with(code=4003)
        self.assertEqual(connects, 0)
        _, connects = await attempt(self.user)
        self.assertEqual(connects, 1)

    async def test_local_router_crm_and_provider_round_trip(self):
        import hashlib
        import hmac
        import json

        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message
        from app.services.shared_whatsapp import send_pending_once
        from services.whatsapp_router.service import create_app
        from services.whatsapp_router.settings import Settings
        from services.whatsapp_router.store import Store

        store = Store(f"postgresql+psycopg2://router_fixture@127.0.0.1:{self.pg_port}/postgres")
        self.addCleanup(store.close)
        messages_sent, received_by_guto = [], []
        settings = Settings.model_validate({
            "apps": {"pilot": {"id": "11", "secret": "test-provider-secret", "verify_token": "test-verification"}},
            "products": {
                "guto": {"token": "fixture-guto-out", "delivery_token": "fixture-guto-in", "delivery_url": "http://guto/deliver"},
                "crm": {"token": "fixture-crm-to-router", "delivery_token": "fixture-delivery-to-crm",
                        "delivery_url": "http://crm/api/v1/internal/whatsapp-shared/deliveries"},
            },
            "numbers": [{"app": "pilot", "waba_id": "21", "phone_number_id": "31", "access_token": "fake-graph",
                         "bindings": [
                             {"product": "guto", "workspace_id": "17", "connection_id": "guto-fixture", "can_send": True},
                             {"product": "crm", "workspace_id": str(self.org),
                              "connection_id": str(self.account), "can_send": True},
                         ]}],
        })

        async def destinations(request):
            payload = json.loads(request.content)
            if request.url.host == "crm":
                return await self.client.post(request.url.path, json=payload, headers={
                    "Authorization": request.headers["Authorization"],
                })
            if request.url.host == "guto":
                self.assertEqual(request.headers["Authorization"], "Bearer fixture-guto-in")
                received_by_guto.append(payload)
                return httpx.Response(200)
            self.assertEqual(request.url.host, "graph.facebook.com")
            self.assertEqual(request.headers["Authorization"], "Bearer fake-graph")
            messages_sent.append(payload["text"]["body"])
            return httpx.Response(200, json={"messages": [{"id": "wamid.out-" + str(len(messages_sent))}]})

        router = create_app(settings, store, httpx.MockTransport(destinations), run_worker=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=router), base_url="http://localhost") as client:
            raw = json.dumps(self.inbound()["payload"]).encode()
            received = await client.post("/webhooks/meta/pilot", content=raw, headers={
                "X-Hub-Signature-256": "sha256=" + hmac.new(b"test-provider-secret", raw, hashlib.sha256).hexdigest(),
            })
            self.assertEqual(received.status_code, 200)
            await router.state.service.tick()
            async with self.AsyncSessionLocal() as db:
                thread = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
            response = await self.client.post(f"/api/v1/workspaces/{self.org}/conversations/{thread}/messages",
                json={"content": "Resposta CRM"},
                headers={"Authorization": "Bearer " + create_access_token(str(self.user))})
            self.assertEqual(response.status_code, 201)
            await send_pending_once(client)
            sent = await client.post("/internal/v1/send", headers={"Authorization": "Bearer fixture-guto-out"}, json={
                "workspace_id": "17", "connection_id": "guto-fixture", "request_id": "job-1",
                "payload": {"messaging_product": "whatsapp", "to": "5511000000000",
                            "type": "text", "text": {"body": "Resposta GUTO"}},
            })
            self.assertEqual(sent.status_code, 200)
            await router.state.service.tick()
        self.assertEqual(messages_sent, ["Resposta CRM", "Resposta GUTO"])
        self.assertEqual([event["kind"] for event in received_by_guto], ["webhook", "outbound"])
        async with self.AsyncSessionLocal() as db:
            inbox = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
            self.assertCountEqual([msg.content for msg in inbox], ["Olá, preciso de ajuda", "Resposta CRM", "Resposta GUTO"])

    async def test_embedded_signup_activates_only_the_authorized_workspace(self):
        import hashlib
        import hmac
        import json
        from unittest.mock import AsyncMock

        import httpx
        from sqlalchemy import select
        from app.api.v1 import whatsapp_signup
        from app.core.security import create_access_token
        from app.models import ChannelAccount, ChannelCredential, Conversation, Message
        from app.services.shared_whatsapp import send_pending_once
        from services.whatsapp_router.service import create_app
        from services.whatsapp_router.settings import Settings
        from services.whatsapp_router.store import Store

        redis = AsyncMock()
        redis.eval.side_effect = [1, 1, 0]
        configuration = patch.dict(os.environ, {
            "CRM_META_SIGNUP_ENABLED": "1", "CRM_META_SIGNUP_CONFIG_ID": "44",
            "CRM_META_SIGNUP_APP_SECRET": "fixture-app-secret",
        })
        callback = None
        subscribed = False
        writes = []
        asked_to_send = []

        async def provider(request):
            nonlocal callback, subscribed
            path = request.url.path
            if request.url.host == "crm":
                return await self.client.post(path, content=request.content, headers={
                    "Authorization": request.headers["Authorization"], "Content-Type": "application/json",
                })
            if path.endswith("/oauth/access_token"):
                return httpx.Response(200, json={"access_token": "synthetic-access"})
            if path.endswith("/debug_token"):
                return httpx.Response(200, json={"data": {"app_id": "11", "is_valid": True,
                    "scopes": ["whatsapp_business_messaging", "whatsapp_business_management"]}})
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic-access")
            if path.endswith("/22/phone_numbers"):
                return httpx.Response(200, json={"data": [{"id": "32", "verified_name": "Empresa sintética",
                    "is_on_biz_app": True, "platform_type": "CLOUD_API"}]})
            if path.endswith("/22/subscribed_apps"):
                if request.method == "GET":
                    return httpx.Response(200, json={"data": [{"whatsapp_business_api_data": {"id": "11"}}] if subscribed else []})
                subscribed = True
                writes.append("subscribe")
                return httpx.Response(200, json={"success": True})
            if path.endswith("/32/messages"):
                asked_to_send.append(json.loads(request.content)["text"]["body"])
                return httpx.Response(200, json={"messages": [{"id": "wamid.new-crm-send"}]})
            self.assertTrue(path.endswith("/32"))
            if request.method == "GET":
                return httpx.Response(200, json={"id": "32", "webhook_configuration": {"phone_number": callback}})
            settings = json.loads(request.content)["webhook_configuration"]
            self.assertEqual(settings, {"override_callback_uri": "https://router.invalid/webhooks/meta/crm",
                                        "verify_token": "synthetic-verify"})
            callback = settings["override_callback_uri"]
            writes.append("override-phone")
            raise httpx.ReadTimeout("fixture: Meta accepted the callback before the response was lost", request=request)

        store = Store(f"postgresql+psycopg2://router_fixture@127.0.0.1:{self.pg_port}/postgres")
        self.addCleanup(store.close)
        router = create_app(Settings.model_validate({
            "public_base_url": "https://router.invalid",
            "apps": {"crm": {"id": "11", "secret": "fixture-app-secret", "verify_token": "synthetic-verify"}},
            "products": {"crm": {"token": "fixture-crm-to-router", "delivery_token": "fixture-delivery-to-crm",
                                 "delivery_url": "http://crm/api/v1/internal/whatsapp-shared/deliveries"}},
            "numbers": [],
        }), store, httpx.MockTransport(provider), run_worker=False)

        verify = whatsapp_signup.verify_meta
        async def verify_fixture(app_id, secret, body):
            return await verify(app_id, secret, body, transport=httpx.MockTransport(provider))

        provision = whatsapp_signup.provision_number
        async def provision_fixture(account, app_id, token):
            return await provision(account, app_id, token, transport=httpx.ASGITransport(app=router))

        base = f"/api/v1/workspaces/{self.org}/channels/whatsapp-signup"
        headers = {"Authorization": "Bearer " + create_access_token(str(self.user))}
        with (
            configuration,
            patch.object(whatsapp_signup, "get_redis", AsyncMock(return_value=redis)),
            patch.object(whatsapp_signup, "verify_meta", side_effect=verify_fixture),
            patch.object(whatsapp_signup, "provision_number", side_effect=provision_fixture),
        ):
            started = await self.client.post(base + "/start", headers=headers)
            self.assertEqual(started.status_code, 200, started.text)
            result = {"state": started.json()["state"], "code": "synthetic-code", "waba_id": "22"}
            first = await self.client.post(base + "/complete", headers=headers, json=result)
            self.assertEqual(first.status_code, 503, first.text)
            async with self.AsyncSessionLocal() as db:
                pending = await db.scalar(select(ChannelAccount).where(ChannelAccount.phone_number_id == "32"))
                self.assertFalse(pending.enabled)
            started = await self.client.post(base + "/start", headers=headers)
            result["state"] = started.json()["state"]
            completed = await self.client.post(base + "/complete", headers=headers, json=result)
            self.assertEqual(completed.status_code, 200, completed.text)
            self.assertTrue(completed.json()["enabled"])
            self.assertEqual(completed.json()["id"], str(pending.id))
            self.assertNotIn("synthetic-access", completed.text)
            replayed = await self.client.post(base + "/complete", headers=headers, json=result)
            self.assertEqual(replayed.status_code, 403)
        async with self.AsyncSessionLocal() as db:
            channel = await db.scalar(select(ChannelAccount).where(ChannelAccount.phone_number_id == "32"))
            self.assertEqual(channel.status.value, "active")
            credential = await db.scalar(select(ChannelCredential).where(ChannelCredential.channel_account_id == channel.id))
            self.assertNotIn("synthetic-access", credential.encrypted_payload)
        self.assertEqual(writes, ["subscribe", "override-phone"])

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=router), base_url="http://localhost") as client:
            provider_headers = {"Authorization": "Bearer fixture-crm-to-router"}
            reassign = await client.post("/internal/v1/crm-bindings", headers=provider_headers, json={
                "workspace_id": str(self.other), "connection_id": str(uuid4()), "app_id": "11",
                "waba_id": "22", "phone_number_id": "32", "access_token": "synthetic-access",
            })
            self.assertEqual(reassign.status_code, 409)
            webhook = self.inbound()["payload"]
            webhook["entry"][0]["id"] = "22"
            webhook["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "32"
            raw = json.dumps(webhook).encode()
            received = await client.post("/webhooks/meta/crm", content=raw, headers={
                "X-Hub-Signature-256": "sha256=" + hmac.new(b"fixture-app-secret", raw, hashlib.sha256).hexdigest(),
            })
            self.assertEqual(received.json(), {"accepted": 1, "unrouted": 0})
            await router.state.service.tick()
            async with self.AsyncSessionLocal() as db:
                thread = await db.scalar(select(Conversation.id).where(Conversation.channel_account_id == channel.id))
                self.assertIsNotNone(thread)
            sent = await self.client.post(f"/api/v1/workspaces/{self.org}/conversations/{thread}/messages",
                json={"content": "Resposta após conectar"}, headers=headers)
            self.assertEqual(sent.status_code, 201, sent.text)
            await send_pending_once(client)
            await router.state.service.tick()
        self.assertEqual(asked_to_send, ["Resposta após conectar"])
        async with self.AsyncSessionLocal() as db:
            message = await db.get(Message, sent.json()["id"])
            self.assertEqual(message.metadata_["delivery_status"], "sent")
