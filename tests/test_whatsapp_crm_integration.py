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
        from time import time

        return self.webhook(messages=[{
            "id": "wamid.incoming", "from": "5511000000000", "timestamp": str(int(time())),
            "type": "text", "text": {"body": "Olá, preciso de ajuda"},
        }])

    async def test_flow_draft_scope_preview_and_handoff(self):
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation
        from app.models.flow import FlowExecution

        path = f"/api/v1/workspaces/{self.org}/flows"
        manager = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.assertEqual((await self.client.get(path, headers=outsider)).status_code, 403)
        created = await self.client.post(path, headers=manager, json={
            "name": "Triagem", "description": "Atender solicitações de suporte",
        })
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["description"], "Atender solicitações de suporte")
        initial = created.json()["graph"]
        self.assertEqual(initial["nodes"][0]["type"], "trigger")
        detail = f"{path}/{created.json()['id']}"
        self.assertEqual((await self.client.post(f"{detail}/activate", headers=manager)).status_code, 422)
        graph = {
            "version": 1,
            "nodes": [
                {"id": "start", "type": "trigger", "position": {}, "parameters": {"keyword": "ajuda"}},
                {"id": "handoff", "type": "assign_agent", "position": {}, "parameters": {"reason": "Suporte"}},
            ],
            "edges": [{"id": "edge", "source": "start", "target": "handoff"}],
        }
        saved = await self.client.patch(detail, headers=manager, json={
            "nodes_data": graph, "trigger_type": "keyword_match", "channel_account_id": str(self.account),
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual((await self.client.get(detail, headers=manager)).json()["graph"]["edges"][0]["target"], "handoff")
        preview = await self.client.post(f"{detail}/preview", json={"message": "Preciso de AJUDA"}, headers=manager)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["steps"][-1]["type"], "assign_agent")
        async with self.AsyncSessionLocal() as db:
            self.assertIsNone(await db.scalar(select(FlowExecution).where(FlowExecution.workspace_id == self.org)))
        activated = await self.client.post(f"{detail}/activate", headers=manager)
        self.assertEqual(activated.status_code, 200, activated.text)
        event = {**self.inbound(), "automation_allowed": True}
        for _ in range(2):
            self.assertEqual((await self.relay(event)).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            runs = (await db.scalars(select(FlowExecution).where(FlowExecution.workspace_id == self.org))).all()
            conversation = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0].conversation_id, conversation.id)
            self.assertEqual(runs[0].status.value, "completed")
            self.assertEqual(runs[0].variables["outcome"], "awaiting_agent")
        history = await self.client.get(f"{detail}/executions", headers=manager)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()[0]["outcome"], "awaiting_agent")

    async def test_flow_followup_simulates_without_writes_and_records_request_once(self):
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models.commercial import Demand
        from app.models.flow import FlowExecution
        from app.models.service_operations import ServiceOperationEvent

        path = f"/api/v1/workspaces/{self.org}/flows"
        manager = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        created = await self.client.post(path, headers=manager, json={"name": "Triagem de agendamento"})
        self.assertEqual(created.status_code, 201, created.text)
        detail = f"{path}/{created.json()['id']}"
        graph = {
            "version": 1,
            "nodes": [
                {"id": "start", "type": "trigger", "position": {}, "parameters": {"keyword": "ajuda"}},
                {"id": "request", "type": "request_followup", "position": {}, "parameters": {"request": "appointment"}},
            ],
            "edges": [{"id": "edge", "source": "start", "target": "request"}],
        }
        settings = {"nodes_data": graph, "trigger_type": "keyword_match", "channel_account_id": str(self.account)}
        self.assertEqual((await self.client.patch(detail, headers=manager, json=settings)).status_code, 200)
        preview = await self.client.post(f"{detail}/preview", json={"message": "Preciso de ajuda"}, headers=manager)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["steps"][-1]["reason"], "Solicitação de agendamento")
        async with self.AsyncSessionLocal() as db:
            self.assertIsNone(await db.scalar(select(Demand.id).where(Demand.workspace_id == self.org)))
            self.assertIsNone(await db.scalar(select(ServiceOperationEvent.id).where(ServiceOperationEvent.workspace_id == self.org)))

        self.assertEqual((await self.relay({**self.inbound(), "automation_allowed": False})).status_code, 200)
        from app.models import Conversation

        async with self.AsyncSessionLocal() as db:
            thread = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        demands_path = f"/api/v1/workspaces/{self.org}/conversations/{thread}"
        primary = await self.client.post(f"{demands_path}/demand", headers=manager, json={"title": "Demanda anterior"})
        self.assertEqual(primary.status_code, 201, primary.text)

        activated = await self.client.post(f"{detail}/activate", headers=manager)
        self.assertEqual(activated.status_code, 200, activated.text)
        event = {**self.inbound(), "automation_allowed": True}
        event["payload"]["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = "wamid.request-followup"
        for _ in range(2):
            self.assertEqual((await self.relay(event)).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            rows = (await db.scalars(select(Demand).where(Demand.workspace_id == self.org))).all()
            self.assertEqual(len(rows), 2)
            demand = next(row for row in rows if not row.is_primary)
            audit = (await db.scalars(select(ServiceOperationEvent).where(ServiceOperationEvent.workspace_id == self.org))).one()
            run = (await db.scalars(select(FlowExecution).where(FlowExecution.workspace_id == self.org))).one()
            self.assertEqual(audit.resource_id, demand.id)
            self.assertEqual(demand.title, "Solicitação de agendamento")
            self.assertEqual(audit.result["status"], "demand_created")
            self.assertEqual(audit.source, "flow_request")
            self.assertEqual(audit.result["source_message_id"], run.variables["last_message_id"])
            self.assertEqual(run.variables["outcome"], "awaiting_agent")
        history = await self.client.get(f"{detail}/executions", headers=manager)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()[0]["followup"]["status"], "demand_created")
        listed = await self.client.get(f"{demands_path}/demands", headers=manager)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()[0]["id"], primary.json()["id"])
        self.assertEqual(listed.json()[1]["id"], history.json()[0]["followup"]["demand_id"])

    async def test_internal_schedule_and_flow_consultation_use_authorized_context(self):
        import asyncio
        import httpx
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Contact
        from app.services.shared_whatsapp import send_pending_once

        base = f"/api/v1/workspaces/{self.org}"
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        other = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            source = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            contact = Contact(workspace_id=self.org, name="Second fixture contact")
            db.add(contact)
            await db.flush()
            second = Conversation(workspace_id=self.org, channel_account_id=self.account, contact_id=contact.id)
            db.add(second)
            await db.commit()
        route = f"{base}/conversations/{source.id}/service-operations"
        second_route = f"{base}/conversations/{second.id}/service-operations"
        self.assertEqual((await self.client.get(route, headers=other)).status_code, 403)
        booking = {"agent_id": str(self.user), "title": "Retorno", "publish_to_flow": True}
        start = datetime.now(timezone.utc) + timedelta(days=1)
        booking.update(starts_at=start.isoformat(), ends_at=(start + timedelta(hours=1)).isoformat())
        result = await asyncio.gather(*[self.client.post(candidate + "/appointments", headers=admin, json=booking)
                                        for candidate in (route, second_route)])
        self.assertEqual(sorted(item.status_code for item in result), [201, 409], [item.text for item in result])
        winner, entry = next((candidate, item.json()) for candidate, item in zip((route, second_route), result, strict=True)
                             if item.status_code == 201)
        target = f"{winner}/appointments/{entry['id']}"
        edited = await self.client.patch(target, json={"revision": 1, "title": "Retorno confirmado"}, headers=admin)
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertTrue(edited.json()["publish_to_flow"])
        self.assertEqual((await self.client.delete(target + "?revision=1", headers=admin)).status_code, 409)
        self.assertEqual((await self.client.delete(target + "?revision=2", headers=admin)).json()["status"], "cancelled")
        self.assertEqual(len((await self.client.get(winner + "/history", headers=admin)).json()), 3)

        status = {"service_name": "Portal de teste", "status": "operational", "publish_to_flow": True}
        saved = await self.client.put(route + "/status", json=status, headers=admin)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertFalse(saved.json()["provider_confirmed"])
        graph = {"version": 1, "nodes": [
            {"id": "start", "type": "trigger", "position": {}, "parameters": {"keyword": "status"}},
            {"id": "check", "type": "context_check", "position": {}, "parameters": {"field": "service_operational"}},
            {"id": "report", "type": "message", "position": {}, "parameters": {"text": "O registro interno indica normalidade."}},
            {"id": "finish", "type": "end", "position": {}, "parameters": {}},
            {"id": "handoff", "type": "assign_agent", "position": {}, "parameters": {"reason": "Confirmar status"}},
        ], "edges": [
            {"id": "1", "source": "start", "target": "check"},
            {"id": "2", "source": "check", "sourceHandle": "yes", "target": "report"},
            {"id": "3", "source": "check", "sourceHandle": "no", "target": "handoff"},
            {"id": "4", "source": "check", "sourceHandle": "unknown", "target": "handoff"},
            {"id": "5", "source": "report", "target": "finish"},
        ]}
        created = await self.client.post(base + "/flows", headers=admin, json={
            "name": "Consultar serviço", "graph": graph, "trigger_type": "keyword_match", "channel_account_id": str(self.account),
        })
        self.assertEqual(created.status_code, 201, created.text)
        flow = f"{base}/flows/{created.json()['id']}"
        for observed, expected in [(None, "unknown"), (False, "no"), (True, "yes")]:
            preview = await self.client.post(flow + "/preview", headers=admin, json={
                "message": "status", "context": {"service_operational": observed},
            })
            self.assertEqual(preview.json()["steps"][1]["branch"], expected, preview.text)
        self.assertEqual((await self.client.post(flow + "/activate", headers=admin)).status_code, 200)
        event = self.inbound()
        event["automation_allowed"] = True
        inbound = event["payload"]["entry"][0]["changes"][0]["value"]["messages"][0]
        inbound.update(id="wamid.service-status", text={"body": "status"})
        self.assertEqual((await self.relay(event)).status_code, 200)
        self.assertEqual((await self.client.put(route + "/status", headers=admin, json={
            **status, "publish_to_flow": False,
        })).status_code, 200)

        def unexpected(_request):
            self.fail("A queued answer must not be sent after the status stops being available.")

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            await send_pending_once(client)
        history = (await self.client.get(flow + "/executions", headers=admin)).json()
        self.assertEqual(history[0]["status"], "error")
        self.assertEqual(history[0]["outcome"], "awaiting_agent")

    async def test_whatsapp_webchat_invite_is_bound_redacted_and_single_use(self):
        import asyncio
        import json
        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import ChannelAccount, ChannelType, Conversation, Message, PrivacySubject
        from app.models.webchat import WebchatSite
        from app.services.shared_whatsapp import send_pending_once

        base = f"/api/v1/workspaces/{self.org}"
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        event = {**self.inbound(), "automation_allowed": True}
        self.assertEqual((await self.relay(event)).status_code, 200)
        site_id, other_site_id = uuid4(), uuid4()
        async with self.AsyncSessionLocal() as db:
            source = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            account = await db.get(ChannelAccount, self.account)
            account.is_official = True
            for ws, site in ((self.org, site_id), (self.other, other_site_id)):
                chat = ChannelAccount(id=uuid4(), channel_type=ChannelType.live_chat, workspace_id=ws, display_name="Chat")
                db.add(chat)
                await db.flush()
                db.add(WebchatSite(id=site, workspace_id=ws, channel_account_id=chat.id,
                                   display_name="Chat de teste", allowed_origins=["https://crm.example.invalid"]))
            await db.commit()
        path = f"{base}/conversations/{source.id}/webchat-continuity"
        self.assertEqual((await self.client.get(path + "/sites", headers=admin)).json(), [])
        with patch.dict(os.environ, {"CRM_PUBLIC_WEB_URL": "https://crm.example.invalid"}):
            available = await self.client.get(path + "/sites", headers=admin)
            self.assertEqual([site["id"] for site in available.json()], [str(site_id)], available.text)
            self.assertEqual((await self.client.post(path, json={"site_id": str(other_site_id)}, headers=admin)).status_code, 404)
            queued = await self.client.post(path, json={"site_id": str(site_id)}, headers=admin)
            self.assertEqual(queued.status_code, 202, queued.text)
            self.assertNotIn("token", queued.json())
            self.assertEqual((await self.client.post(path, json={"site_id": str(site_id)}, headers=admin)).status_code, 409)
            received = []

            def broker(request):
                send = json.loads(request.content)
                self.assertEqual(send["payload"]["to"], "5511000000000")
                self.assertTrue(send["origin_only"])
                received.append(send["payload"]["text"]["body"].rsplit("#", 1)[1])
                return httpx.Response(200, json={"messages": [{"id": "wamid.invite-confirmed"}]})

            async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
                await send_pending_once(client)
                await send_pending_once(client)
            token, = received
            attempts = await asyncio.gather(*[self.client.post(
                f"/api/v1/public/webchat/sites/{site_id}/continuity/redeem", json={"token": token},
            ) for _ in range(2)])
            self.assertEqual(sorted(item.status_code for item in attempts), [201, 404], [item.status_code for item in attempts])
            answer = next(item.json() for item in attempts if item.status_code == 201)
            self.assertEqual(answer["messages"], [])
            public = f"/api/v1/public/webchat/sites/{site_id}/messages"
            visitor = {"Authorization": f"Bearer {answer['resume_token']}"}
            self.assertEqual((await self.client.get(public, headers=visitor)).json()["messages"], [])
            self.assertEqual((await self.client.post(public, headers=visitor, json={
                "content": "Continuação de teste", "client_message_id": str(uuid4()),
            })).status_code, 201)
            linked = await self.client.get(path + "/linked", headers=admin)
            self.assertEqual(linked.json()["channel"], "live_chat")
            async with self.AsyncSessionLocal() as db:
                history = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
                self.assertTrue(all(token not in (item.content or "") and token not in str(item.metadata_) for item in history))
                db.add(PrivacySubject(workspace_id=self.org, contact_id=source.contact_id, consent="withdrawn"))
                await db.commit()
            self.assertEqual((await self.client.get(public, headers=visitor)).status_code, 404)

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

    async def test_assist_uses_only_approved_redacted_workspace_context(self):
        from decimal import Decimal
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message

        event = self.inbound()
        event["payload"]["entry"][0]["changes"][0]["value"]["messages"][0]["text"]["body"] = (
            "Preciso cancelar meu plano. Meu CPF é 123.456.789-09 e e-mail cliente@example.invalid."
        )
        self.assertEqual((await self.relay(event)).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        api = f"/api/v1/workspaces/{self.org}"
        headers = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        path = f"{api}/conversations/{conversation}/assist/draft"
        self.assertEqual((await self.client.post(path, json={"kind": "reply"}, headers=headers)).status_code, 409)
        self.assertEqual((await self.client.post(path, json={"kind": "reply"}, headers=outsider)).status_code, 403)
        with patch("app.services.assist.models", return_value=["gpt-6-luna"]):
            self.assertEqual((await self.client.put(f"{api}/assist", json={"enabled": True, "model": "gpt-5-mini"},
                                                    headers=headers)).status_code, 200)
            approved = await self.client.post(f"{api}/assist/knowledge", json={
                "title": "Cancelar plano", "content": "O cancelamento é solicitado ao suporte.", "approved": True,
            }, headers=headers)
            pending = await self.client.post(f"{api}/assist/knowledge", json={
                "title": "Cancelar plano interno", "content": "Texto em preparação", "approved": False,
            }, headers=headers)
            self.assertEqual(approved.status_code, 201, approved.text)
            self.assertEqual(pending.status_code, 201, pending.text)
            with patch("app.services.assist.generate", return_value=(
                "Posso encaminhar seu pedido ao suporte.", [approved.json()["id"], pending.json()["id"]],
                {"input_tokens": 200, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 100}},
            )) as generation:
                result = await self.client.post(path, json={"kind": "reply"}, headers=headers)
                self.assertEqual(result.status_code, 200, result.text)
            model, _, conversation_context, sources = generation.call_args.args
            self.assertEqual(model, "gpt-6-luna")
            self.assertNotIn("123.456.789-09", conversation_context[-1]["text"])
            self.assertNotIn("cliente@example.invalid", conversation_context[-1]["text"])
            self.assertEqual([row["id"] for row in sources], [approved.json()["id"]])
            self.assertEqual([row["id"] for row in result.json()["sources"]], [approved.json()["id"]])
            feedback_path = f"{api}/conversations/{conversation}/assist/{result.json()['id']}/feedback"
            self.assertEqual((await self.client.post(feedback_path, json={"feedback": "used"}, headers=headers)).status_code, 204)
            usage = await self.client.get(f"{api}/assist/usage", headers=headers)
            self.assertEqual(usage.json()[0]["input_tokens"], 200)
            self.assertEqual(usage.json()[0]["used"], 1)
            self.assertEqual(usage.json()[0]["cached_input_tokens"], 100)
            self.assertEqual(usage.json()[0]["estimated_requests"], 1)
            self.assertEqual(Decimal(usage.json()[0]["estimated_cost_usd"]), Decimal("0.000021"))
        async with self.AsyncSessionLocal() as db:
            self.assertEqual(len((await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()), 1)

    async def test_billing_requires_verified_customer_and_checks_payment_before_second_copy(self):
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Contact, Conversation

        await self.relay(self.inbound())
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            contact = await db.get(Contact, conversation.contact_id)
            contact.document = "123.456.789-09"
            await db.commit()
        path = f"/api/v1/workspaces/{self.org}/conversations/{conversation.id}/customer-billing"
        manager = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.assertEqual((await self.client.get(path, headers=outsider)).status_code, 403)
        invoice = {"id": "pay_test", "customer": "cus_test", "billingType": "BOLETO", "status": "PENDING",
                   "value": 35.91, "dueDate": "2026-12-20", "invoiceUrl": "https://www.asaas.com/i/fixture"}
        invalid_customer = True

        async def provider(connection, endpoint):
            if endpoint == "/customers?limit=1":
                return {"data": []}
            if endpoint == "/customers/cus_test":
                return {"id": "cus_test", "cpfCnpj": "11111111111" if invalid_customer else "12345678909"}
            if endpoint == "/payments/pay_test":
                return invoice
            if endpoint.endswith("/pixQrCode"):
                return {"payload": "synthetic-pix-payload"}
            if endpoint.endswith("/identificationField"):
                return {"identificationField": "1" * 47}
            raise AssertionError(endpoint)

        with patch("app.api.v1.customer_billing.asaas_query", side_effect=provider):
            setup = await self.client.put(f"/api/v1/workspaces/{self.org}/customer-billing",
                                          json={"mode": "sandbox", "token": "fixture-billing-provider-key"}, headers=manager)
            self.assertEqual(setup.status_code, 200, setup.text)
            self.assertNotIn("token", setup.json())
            denied = await self.client.put(path + "/customer", json={"id": "cus_test"}, headers=manager)
            self.assertEqual(denied.status_code, 409)
            invalid_customer = False
            linked = await self.client.put(path + "/customer", json={"id": "cus_test"}, headers=manager)
            self.assertEqual(linked.status_code, 200, linked.text)
            loaded = await self.client.put(path + "/invoices", json={"id": "pay_test"}, headers=manager)
            self.assertEqual(loaded.status_code, 200, loaded.text)
            self.assertEqual(loaded.json()["amount_cents"], 3591)
            payment = f"{path}/invoices/{loaded.json()['id']}/payment"
            second_copy = await self.client.get(payment, headers=manager)
            self.assertEqual(second_copy.json()["pix"], "synthetic-pix-payload")
            self.assertEqual(second_copy.json()["boleto_line"], "1" * 47)
            invoice["status"] = "RECEIVED"
            paid = await self.client.get(payment, headers=manager)
            self.assertEqual(paid.status_code, 200, paid.text)
            self.assertIsNone(paid.json()["pix"])
            self.assertIsNone(paid.json()["invoice_url"])

    async def _reconciliation_fixture(self, names):
        from datetime import date
        from uuid import UUID

        from app.core.encryption import encrypt_payload
        from app.core.security import create_access_token
        from app.models import Contact, Conversation, UserWorkspaceMembership, WorkspaceRole
        from app.models.customer_billing import BillingCustomer, CustomerBillingConnection, CustomerInvoice, InvoiceCadence

        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        supervisor = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        due = date(2026, 12, 20)
        seed = uuid4().int & ~255
        invoices, conversations = {}, {}
        async with self.AsyncSessionLocal.begin() as db:
            db.add(CustomerBillingConnection(workspace_id=self.org, mode="production",
                encrypted_credential=encrypt_payload({"token": "synthetic-reconciliation-key"})))
            db.add(UserWorkspaceMembership(user_id=self.outsider, workspace_id=self.org, role=WorkspaceRole.supervisor))
            for index, name in enumerate(names):
                contact = Contact(id=uuid4(), workspace_id=self.org, name="Synthetic contact", document="12345678909")
                conversation = Conversation(id=uuid4(), workspace_id=self.org, contact_id=contact.id,
                    channel_account_id=self.account, is_private=name in {"private", "cadence_private"},
                    assignee_id=self.user if name in {"private", "cadence_private"} else None,
                    channel_meta={"is_group": name == "group"})
                db.add(contact)
                await db.flush()
                db.add_all([conversation, BillingCustomer(contact_id=contact.id, workspace_id=self.org, mode="production",
                           provider_id=f"cus_{name}")])
                if name == "cadence_private":
                    db.add(Conversation(workspace_id=self.org, contact_id=contact.id, channel_account_id=self.account))
                await db.flush()
                invoice_id = UUID(int=seed + index)
                invoices[name], conversations[name] = invoice_id, conversation.id
                db.add(CustomerInvoice(id=invoice_id, workspace_id=self.org, contact_id=contact.id,
                    mode="sandbox" if name == "sandbox" else "production", provider_id=f"pay_{name}",
                    status="PENDING", method="BOLETO", amount_cents=1490, due_on=due))
                await db.flush()
                if name in {"paid", "cadence_private", "deleted"}:
                    db.add(InvoiceCadence(invoice_id=invoice_id, workspace_id=self.org, conversation_id=conversation.id,
                        recipient="5511000000000", template={}, days=[0], next_on=due))
        return f"/api/v1/workspaces/{self.org}/customer-billing", auth, supervisor, invoices, conversations, due

    async def test_billing_reconciliation_is_bounded_and_returns_only_visible_partial_results(self):
        import asyncio

        from fastapi import HTTPException
        from sqlalchemy import func, select, update

        from app.models import Message, UserWorkspaceMembership, WorkspaceRole
        from app.models.customer_billing import CustomerInvoice, InvoiceCadence, InvoiceNotice

        names = ["private", "group", "cadence_private", "sandbox", "paid", "identity", "missing", "offline", "same", "deleted", "slow"]
        path, admin, supervisor, ids, _, due = await self._reconciliation_fixture(names)
        calls = []

        async def provider(connection, endpoint):
            calls.append(endpoint)
            provider_id = endpoint.rsplit("/", 1)[-1]
            name = provider_id[4:]
            self.assertIn(name, {"paid", "identity", "missing", "offline", "same", "deleted", "slow"})
            if endpoint.startswith("/customers/"):
                return {"id": provider_id, "cpfCnpj": "11111111111" if name == "identity" else "12345678909"}
            if name in {"missing", "offline"}:
                raise HTTPException(404 if name == "missing" else 502, f"private provider data {provider_id}")
            if name == "slow":
                await asyncio.Event().wait()
            return {"id": provider_id, "customer": f"cus_{name}", "billingType": "BOLETO", "value": 14.90,
                    "status": {"paid": "RECEIVED", "deleted": "DELETED"}.get(name, "PENDING"), "dueDate": due.isoformat()}

        with patch("app.services.invoice_cadence.asaas_query", side_effect=provider), patch(
            "app.services.invoice_cadence.queue_message", side_effect=AssertionError("Reconciliation must not queue messages"),
        ):
            denied = await self.client.post(path.replace(str(self.org), str(self.other)) + "/reconcile", headers=admin)
            self.assertEqual(denied.status_code, 403)
            first = await self.client.post(path + "/reconcile", headers=supervisor)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.headers["cache-control"], "no-store")
            self.assertEqual(len(calls), 9)
            self.assertEqual(first.json(), {"items": [
                {"invoice_id": str(ids[name]), "outcome": outcome, "reason": reason}
                for name, outcome, reason in [("paid", "updated", None), ("identity", "failed", "identity_mismatch"),
                    ("missing", "failed", "not_found"), ("offline", "failed", "provider_unavailable"), ("same", "unchanged", None)]
            ], "has_more": True, "next_after": str(ids["same"])})
            with patch("app.services.invoice_cadence.RECONCILIATION_LOOKUP_SECONDS", 0.4):
                next_batch = await self.client.post(path + "/reconcile", headers=supervisor, params={"after": first.json()["next_after"]})
            self.assertEqual(next_batch.json(), {"items": [
                {"invoice_id": str(ids["deleted"]), "outcome": "updated", "reason": None},
                {"invoice_id": str(ids["slow"]), "outcome": "failed", "reason": "timeout"},
            ], "has_more": False, "next_after": None})
            async with self.AsyncSessionLocal.begin() as db:
                await db.execute(update(UserWorkspaceMembership).where(UserWorkspaceMembership.workspace_id == self.org,
                    UserWorkspaceMembership.user_id == self.outsider).values(role=WorkspaceRole.agent))
            denied = await self.client.post(path + "/reconcile", headers=supervisor)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(len(calls), 13)
        async with self.AsyncSessionLocal() as db:
            for name, status, stop_reason in [("paid", "RECEIVED", "payment_recorded"), ("deleted", "DELETED", "invoice_removed")]:
                self.assertEqual((await db.get(CustomerInvoice, ids[name])).status, status)
                cadence = await db.get(InvoiceCadence, ids[name])
                self.assertEqual(cadence.stop_reason, stop_reason)
                self.assertIsNone(cadence.next_on)
            for name in {"private", "group", "cadence_private", "sandbox", "missing", "offline", "identity", "slow"}:
                self.assertEqual((await db.get(CustomerInvoice, ids[name])).status, "PENDING")
            for model in (Message, InvoiceNotice):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model).where(model.workspace_id == self.org)), 0)

    async def test_billing_reconciliation_rechecks_visibility_and_serializes_webhook_and_retries(self):
        import asyncio

        from app.models import Conversation
        from app.models.customer_billing import CustomerInvoice, InvoiceCadence

        path, admin, supervisor, ids, threads, due = await self._reconciliation_fixture(["paid"])
        webhook_token = await self.client.post(path + "/webhook-token", headers=admin)
        self.assertEqual(webhook_token.status_code, 200, webhook_token.text)
        webhook = webhook_token.json()
        started, release = asyncio.Event(), asyncio.Event()
        provider_status = "PENDING"

        async def provider(connection, endpoint):
            if endpoint == "/customers/cus_paid":
                return {"id": "cus_paid", "cpfCnpj": "12345678909"}
            self.assertEqual(endpoint, "/payments/pay_paid")
            started.set()
            await release.wait()
            return {"id": "pay_paid", "customer": "cus_paid", "billingType": "BOLETO",
                    "value": 15.90 if provider_status == "OVERDUE" else 14.90,
                    "status": provider_status, "dueDate": due.isoformat()}

        with patch("app.services.invoice_cadence.asaas_query", side_effect=provider):
            first = asyncio.create_task(self.client.post(path + "/reconcile", headers=supervisor))
            await asyncio.wait_for(started.wait(), timeout=2)
            duplicate = await self.client.post(path + "/reconcile", headers=supervisor)
            self.assertEqual(duplicate.json()["items"], [{"invoice_id": str(ids["paid"]), "outcome": "failed", "reason": "busy"}])
            async with self.AsyncSessionLocal.begin() as db:
                conversation = await db.get(Conversation, threads["paid"])
                conversation.is_private = True
                conversation.assignee_id = self.user
            event = asyncio.create_task(self.client.post(webhook["path"], headers={"asaas-access-token": webhook["token"]},
                json={"id": "evt_reconcile_fixture", "event": "PAYMENT_RECEIVED", "payment": {"id": "pay_paid", "customer": "cus_paid"}}))
            provider_status = "OVERDUE"
            release.set()
            result = await first
            self.assertEqual(result.json(), {"items": [], "has_more": False, "next_after": None})
            self.assertEqual((await event).status_code, 200)
            async with self.AsyncSessionLocal() as db:
                revision = (await db.get(InvoiceCadence, ids["paid"])).revision
            for provider_status in ("PENDING", "CONFIRMED", "RECEIVED"):
                result = await self.client.post(path + "/reconcile", headers=admin)
                self.assertEqual(result.json()["items"], [{"invoice_id": str(ids["paid"]), "outcome": "unchanged", "reason": None}])
            async with self.AsyncSessionLocal() as db:
                invoice = await db.get(CustomerInvoice, ids["paid"])
                self.assertEqual((invoice.status, invoice.amount_cents), ("RECEIVED", 1490))
                self.assertEqual((await db.get(InvoiceCadence, ids["paid"])).revision, revision)

    async def test_invoice_cadence_honors_payment_webhook_and_idempotent_schedule(self):
        from datetime import datetime, time, timedelta

        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Contact, Conversation, Message
        from app.models.customer_billing import InvoiceNotice, InvoiceProviderEvent
        from app.services.invoice_cadence import ZONE, schedule_once
        from app.services.shared_whatsapp import send_pending_once

        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            thread = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            contact = await db.get(Contact, thread.contact_id)
            contact.document = "123.456.789-09"
            await db.commit()
        ws = f"/api/v1/workspaces/{self.org}"
        path = f"{ws}/conversations/{thread.id}/customer-billing"
        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        due = datetime.now(ZONE).date() + timedelta(days=1)
        now = datetime.combine(due, time(10), ZONE)
        template = {"id": "123", "name": "lembrete", "language": "pt_BR", "parameters": 3, "category": "UTILITY",
                    "body": "Lembrete sobre a cobrança de {{1}}, com vencimento em {{2}}. Consulte {{3}}.",
                    "header": None, "footer": None}
        named = {**template, "id": "456", "name": "lembrete_nomeado", "parameter_format": "NAMED",
                 "body": "Consulte {{rota_pagamento}}. Vencimento {{dia_limite}}, valor {{valor_aberto}}.",
                 "named_variables": [{"component": "body", "name": field} for field in
                                     ("rota_pagamento", "dia_limite", "valor_aberto")]}
        catalog = {"items": [template, named]}
        amount_changed = False

        async def provider(connection, endpoint):
            if endpoint == "/customers?limit=1":
                return {"data": []}
            if endpoint == "/customers/cus_test":
                return {"id": "cus_test", "cpfCnpj": "12345678909"}
            if endpoint.startswith("/payments/pay_"):
                return {"id": endpoint.split("/")[-1], "customer": "cus_test", "billingType": "BOLETO",
                        "status": "PENDING",
                        "value": 30.15 if amount_changed and endpoint.endswith("/pay_changed") else 14.01,
                        "dueDate": due.isoformat(),
                        "invoiceUrl": "https://www.asaas.com/i/fixture"}
            raise AssertionError(endpoint)

        with patch("app.api.v1.customer_billing.asaas_query", side_effect=provider), patch(
            "app.services.invoice_cadence.asaas_query", side_effect=provider,
        ), patch("app.api.v1.customer_billing.list_approved_templates", return_value=catalog), patch(
            "app.services.whatsapp_templates.list_approved_templates", return_value=catalog,
        ):
            self.assertEqual((await self.client.put(ws + "/customer-billing", headers=auth, json={
                "mode": "production", "token": "synthetic-production-shaped-key",
            })).status_code, 200)
            self.assertEqual((await self.client.put(path + "/customer", json={"id": "cus_test"}, headers=auth)).status_code, 200)
            credentials = await self.client.post(ws + "/customer-billing/webhook-token", headers=auth)
            self.assertEqual(credentials.status_code, 200, credentials.text)
            webhook = credentials.json()["path"]
            webhook_auth = {"asaas-access-token": credentials.json()["token"]}
            for fixture_id in ("pay_not_paid", "pay_paid", "pay_changed"):
                imported = await self.client.put(path + "/invoices", json={"id": fixture_id}, headers=auth)
                self.assertEqual(imported.status_code, 200, imported.text)
                route = path + f"/invoices/{imported.json()['id']}/cadence"
                chosen = template if fixture_id == "pay_paid" else named
                body = {"days": [0, 3], "recipient": "5511000000000", "permission_confirmed": True,
                        "template": {field: chosen[field] for field in ("id", "name", "language")}}
                if chosen is named:
                    no_binding = await self.client.put(route, json=body, headers=auth)
                    self.assertEqual(no_binding.status_code, 422)
                    fields = ("invoice_url", "due_date", "amount")
                    bindings = [{**variable, "field": field} for variable, field in zip(named["named_variables"], fields)]
                    wrong = await self.client.put(route, json={**body, "bindings": [
                        *bindings[:2], {**bindings[2], "field": "invoice_url"},
                    ]}, headers=auth)
                    self.assertEqual(wrong.status_code, 422)
                    body["bindings"] = bindings
                chosen["automation_eligible"] = False
                rejected = await self.client.put(route, json=body, headers=auth)
                self.assertEqual(rejected.status_code, 422, rejected.text)
                del chosen["automation_eligible"]
                response = await self.client.put(route, json=body, headers=auth)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["next_on"], due.isoformat())
                self.assertEqual(response.json()["bindings"], body.get("bindings", []))
            await schedule_once(now)
            await schedule_once(now)
            amount_changed = True
            event = {"id": "evt_fixture_billing", "event": "PAYMENT_RECEIVED",
                     "payment": {"id": "pay_paid", "customer": "cus_test"}}
            self.assertEqual((await self.client.post(webhook, json=event)).status_code, 403)
            for _ in range(2):
                self.assertEqual((await self.client.post(webhook, json=event, headers=webhook_auth)).status_code, 200)
            requests = []

            def broker(request):
                import json
                data = json.loads(request.content)
                self.assertTrue(data["automated"])
                self.assertEqual(data["payload"]["template"]["name"], "lembrete_nomeado")
                self.assertEqual(data["payload"]["template"]["components"], [{"type": "body", "parameters": [
                    {"type": "text", "parameter_name": "rota_pagamento", "text": "https://www.asaas.com/i/fixture"},
                    {"type": "text", "parameter_name": "dia_limite", "text": due.strftime("%d/%m/%Y")},
                    {"type": "text", "parameter_name": "valor_aberto", "text": "R$ 14,01"},
                ]}])
                requests.append(data)
                return httpx.Response(200, json={"messages": [{"id": "wamid.billing_notice_fixture"}]})

            async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
                await send_pending_once(client, now=int(now.timestamp()))
                await send_pending_once(client, now=int(now.timestamp()))
            self.assertEqual(len(requests), 1)
            self.assertEqual((await self.client.get(ws + "/customer-billing/notices", headers=outsider)).status_code, 403)
        async with self.AsyncSessionLocal() as db:
            notices = (await db.scalars(select(InvoiceNotice).where(InvoiceNotice.workspace_id == self.org))).all()
            received = (await db.scalars(select(InvoiceProviderEvent).where(InvoiceProviderEvent.workspace_id == self.org))).all()
            statuses = [(notice.status, (await db.get(Message, notice.message_id)).provider_status) for notice in notices]
            self.assertIn("invoice_changed", {notice.reason for notice in notices})
        self.assertCountEqual(statuses, [("queued", "sent"), ("cancelled", "failed"), ("cancelled", "failed")])
        self.assertEqual(len(received), 1)

    async def test_telegram_private_message_and_reply_use_channel_identity(self):
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message

        base = f"/api/v1/workspaces/{self.org}"
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outside = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        created = await self.client.post(base + "/channels", json={
            "channel_type": "telegram", "display_name": "Canal de teste",
        }, headers=admin)
        self.assertEqual(created.status_code, 201, created.text)
        channel_id = created.json()["id"]
        self.assertFalse(created.json()["enabled"])
        route = base + f"/channels/{channel_id}/telegram/connect"
        webhook_auth = {}
        chat = 1800000001
        for identity in (f"telegram:{channel_id}:{chat}", f"meta-social:{channel_id}:direct:{chat}"):
            reserved = await self.client.post(base + "/contacts", json={
                "name": "Cadastro de teste", "integration_id": identity,
            }, headers=admin)
            self.assertEqual(reserved.status_code, 422)
        imported = await self.client.post(base + "/contacts", json={
            "name": "Cadastro de teste", "integration_id": "erp-reference:synthetic",
        }, headers=admin)
        self.assertEqual(imported.status_code, 201, imported.text)

        async def bot_request(token, method, parameters=None):
            self.assertTrue(token.startswith("123456:"))
            if method == "getMe":
                return {"id": 123456, "is_bot": True, "username": "test_fixture_bot"}
            if method == "getWebhookInfo":
                return {"url": ""}
            if method == "setWebhook":
                webhook_auth["X-Telegram-Bot-Api-Secret-Token"] = parameters["secret_token"]
                self.assertEqual(parameters["url"], f"https://crm.example.invalid/api/v1/public/telegram/{channel_id}")
                return True
            self.assertEqual(method, "sendMessage")
            self.assertEqual(parameters, {"chat_id": chat, "text": "Resposta sintética"})
            return {"message_id": 4}

        with patch.dict(os.environ, {"CRM_PUBLIC_API_URL": "https://crm.example.invalid"}), patch(
            "app.services.telegram.bot_request", side_effect=bot_request,
        ):
            bot = {"token": "123456:fake_bot_key_for_local_fixture"}
            self.assertEqual((await self.client.post(route, json=bot, headers=outside)).status_code, 403)
            connected = await self.client.post(route, json=bot, headers=admin)
            self.assertEqual(connected.status_code, 200, connected.text)
            event = {"update_id": 31, "message": {"message_id": 3, "chat": {"type": "private", "id": chat},
                     "from": {"id": chat, "first_name": "Contato de teste"}, "text": "Mensagem sintética"}}
            webhook = f"/api/v1/public/telegram/{channel_id}"
            self.assertEqual((await self.client.post(webhook, json=event)).status_code, 403)
            for _ in range(2):
                self.assertEqual((await self.client.post(webhook, json=event, headers=webhook_auth)).status_code, 200)
            async with self.AsyncSessionLocal() as db:
                conv = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
            result = await self.client.post(f"{base}/conversations/{conv}/messages", json={
                "content": "Resposta sintética",
            }, headers=admin)
            self.assertEqual(result.status_code, 201, result.text)
            self.assertEqual(result.json()["provider_status"], "sent")
        async with self.AsyncSessionLocal() as db:
            messages = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
            self.assertEqual(len(messages), 2)

    async def test_telegram_attachment_persists_download_retry_and_sends_same_upload_once(self):
        from datetime import datetime, timedelta, timezone
        from io import BytesIO

        from fastapi import HTTPException
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import ChannelAccount, Conversation, SocialMediaDownload
        from app.models.enums import ChannelType
        from app.services.social_media import process_next_download

        channel_id = uuid4()
        async with self.AsyncSessionLocal.begin() as db:
            db.add(ChannelAccount(id=channel_id, workspace_id=self.org, channel_type=ChannelType.telegram,
                                  external_account_id="123457", display_name="Fixture", auto_assignment=False))
        event = {"message": {"message_id": 42, "chat": {"id": 456789, "type": "private"},
                             "from": {"id": 456789, "first_name": "Pessoa fixture"}, "caption": "Recibo",
                             "document": {"file_id": "fixture_pdf_1", "file_name": "../recibo.pdf", "file_size": 100}}}
        path = f"/api/v1/public/telegram/{channel_id}"
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        external = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        auth = {"X-Telegram-Bot-Api-Secret-Token": "fixture-inbound"}
        credentials = {"token": "123457:fixture-only", "webhook_secret": auth["X-Telegram-Bot-Api-Secret-Token"]}
        pdf = b"%PDF-1.4\n% fake file fixture\n%%EOF"
        provider_ops = []

        async def telegram_method(token, method, params, **data):
            self.assertEqual(token, credentials["token"])
            provider_ops.append(method)
            if method == "getFile":
                self.assertEqual(params, {"file_id": "fixture_pdf_1"})
                return {"file_path": "documents/file.pdf", "file_size": len(pdf)}
            self.assertEqual((method, params), ("sendDocument", {"chat_id": "456789", "caption": "Resposta"}))
            self.assertEqual(data["files"]["document"], ("recibo.pdf", pdf, "application/pdf"))
            return {"message_id": 212}

        with patch("app.services.telegram.channel_credentials", return_value=credentials), patch(
            "app.services.telegram.bot_request", side_effect=telegram_method,
        ), patch("app.services.social_media.upload_file") as upload, patch(
            "app.services.social_media._download", side_effect=[HTTPException(502), pdf],
        ) as download, patch("app.services.social_media.manager.broadcast"), patch(
            "app.schemas.message.generate_presigned_url", return_value="https://media.example.invalid/fixture",
        ):
            self.assertEqual((await self.client.post(path, json=event)).status_code, 403)
            for _ in range(2):
                self.assertEqual((await self.client.post(path, json=event, headers=auth)).status_code, 200)
            async with self.AsyncSessionLocal() as db:
                thread = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
                pending = (await db.scalars(select(SocialMediaDownload).where(SocialMediaDownload.workspace_id == self.org))).all()
            self.assertEqual(len(pending), 1)
            messages = f"/api/v1/workspaces/{self.org}/conversations/{thread.id}/messages"
            before = await self.client.get(messages, headers=admin)
            self.assertEqual(before.json()["items"][0]["attachments"][0]["downloadStatus"], "pending")
            self.assertNotIn("fixture_pdf_1", before.text)
            self.assertEqual((await self.client.get(messages, headers=external)).status_code, 403)

            now = datetime.now(timezone.utc)
            self.assertTrue(await process_next_download(now))
            self.assertFalse(await process_next_download(now))
            self.assertTrue(await process_next_download(now + timedelta(seconds=20)))
            self.assertFalse(await process_next_download(now + timedelta(seconds=20)))
            self.assertEqual(download.await_count, 2)
            self.assertEqual(upload.call_count, 1)
            self.assertEqual(upload.call_args.args[2], pdf)
            after = (await self.client.get(messages, headers=admin)).json()["items"][0]["attachments"][0]
            self.assertTrue(after["ready"])
            self.assertEqual(after["name"], "recibo.pdf")
            self.assertTrue(after["key"].startswith(f"{self.org}/{pending[0].message_id}/"))

            key = f"{self.org}/uploads/{uuid4()}/recibo.pdf"
            missing_scope = f"{self.other}/uploads/{uuid4()}/recibo.pdf"
            body = {"content": "Resposta", "type": "file", "attachments": [{"key": key}]}
            with patch("app.services.social_media.get_minio_client") as storage:
                storage.return_value.get_object.return_value = {"ContentType": "application/pdf",
                                                                 "ContentLength": len(pdf), "Body": BytesIO(pdf)}
                self.assertEqual((await self.client.post(messages, headers=admin, json={
                    **body, "attachments": [{"key": missing_scope}],
                })).status_code, 422)
                storage.return_value.get_object.assert_not_called()
                req = {**admin, "Idempotency-Key": str(uuid4())}
                first = await self.client.post(messages, headers=req, json=body)
                self.assertEqual(first.status_code, 201, first.text)
                replay = await self.client.post(messages, headers=req, json=body)
                self.assertEqual(replay.json()["id"], first.json()["id"])
                edited = await self.client.post(messages, headers=req, json={**body, "content": "Outro texto"})
                self.assertEqual(edited.status_code, 409)
            self.assertEqual(provider_ops, ["getFile", "getFile", "sendDocument"])

    async def test_meta_attachment_uses_channel_scope_and_reports_terminal_failure(self):
        from datetime import datetime, timezone
        from hashlib import sha256
        import hmac
        from io import BytesIO
        import json

        from sqlalchemy import select
        from app.core.encryption import encrypt_payload
        from app.core.security import create_access_token
        from app.models import ChannelAccount, Conversation, SocialMediaDownload
        from app.models.enums import ChannelType
        from app.models.meta_social import MetaSocialBinding
        from app.services.social_media import process_next_download

        alias = "media-fixture"
        secret = "fixture-meta-signing-secret"
        config = {alias: {"app_secret": secret, "verify_token": "fixture-meta-verify-token"}}
        actor = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        fixtures = [("instagram", ChannelType.instagram, "611"), ("page", ChannelType.facebook, "611")]
        accounts = [uuid4(), uuid4()]
        async with self.AsyncSessionLocal.begin() as db:
            for channel_id, (kind, channel_type, account) in zip(accounts, fixtures, strict=True):
                db.add(ChannelAccount(id=channel_id, workspace_id=self.org, channel_type=channel_type,
                                      external_account_id=account, display_name=kind))
            await db.flush()
            for channel_id, (kind, _, account) in zip(accounts, fixtures, strict=True):
                db.add(MetaSocialBinding(channel_account_id=channel_id, workspace_id=self.org, object_type=kind,
                                         provider_id=account, app_alias=alias,
                                         encrypted_token=encrypt_payload({"access_token": f"fixture-{kind}"})))

        stamp = int(datetime.now(timezone.utc).timestamp() * 1000)
        picture = b"\xff\xd8\xffsynthetic-jpeg"
        sent_link = "https://media.example.invalid/validated"
        provider_ops = []
        async def graph(kind, token, method, path, *, payload=None):
            provider_ops.append((kind, token, method, path, payload))
            return {"message_id": f"mid.payload:{kind}"}

        async def receive(kind, *, valid=True):
            body = {"object": kind, "entry": [{"id": "611", "messaging": [{"sender": {"id": "710"},
                "recipient": {"id": "611"}, "timestamp": stamp,
                "message": {"mid": "mid.media.fixture", "attachments": [
                    {"type": "image", "payload": {"url": "https://scontent.foo.fbcdn.net/photo.jpg?token=fixture_private"}},
                    {"type": "file", "payload": {"url": "https://fbcdn.net.evil.example.invalid/private"}},
                ]}}]}]}
            data = json.dumps(body).encode()
            sig = "sha256=" + hmac.new(secret.encode(), data, sha256).hexdigest()
            return await self.client.post(f"/api/v1/public/meta-social/{alias}", content=data,
                                          headers={"X-Hub-Signature-256": sig if valid else "invalid"})

        with patch.dict(os.environ, {"CRM_META_SOCIAL_APPS": json.dumps(config)}), patch(
            "app.services.meta_social.graph", side_effect=graph,
        ), patch("app.services.social_media._download", side_effect=[picture, b"<html>fixture</html>"]) as download, patch(
            "app.services.social_media.manager.broadcast",
        ), patch("app.services.social_media.upload_file") as upload, patch(
            "app.services.social_media.generate_presigned_url", return_value=sent_link,
        ), patch("app.schemas.message.generate_presigned_url", return_value=sent_link):
            self.assertEqual((await receive("page", valid=False)).status_code, 403)
            for kind, _, _ in fixtures:
                self.assertEqual((await receive(kind)).json(), {"accepted": 1})
                self.assertEqual((await receive(kind)).json(), {"accepted": 0})
            self.assertTrue(await process_next_download())
            self.assertTrue(await process_next_download())
            self.assertFalse(await process_next_download())
            self.assertEqual(download.await_count, 2)
            self.assertEqual(upload.call_count, 1)
            async with self.AsyncSessionLocal() as db:
                convs = (await db.scalars(select(Conversation).where(Conversation.workspace_id == self.org))).all()
                self.assertIsNone(await db.scalar(select(SocialMediaDownload.message_id).where(SocialMediaDownload.workspace_id == self.org)))

            seen = []
            for thread in convs:
                messages = f"/api/v1/workspaces/{self.org}/conversations/{thread.id}/messages"
                got = await self.client.get(messages, headers=actor)
                self.assertNotIn("fixture_private", got.text)
                self.assertNotIn("evil.example", got.text)
                file, blocked = got.json()["items"][0]["attachments"]
                self.assertEqual(blocked["downloadStatus"], "failed")
                seen.append(file["ready"])
                key = f"{self.org}/uploads/{uuid4()}/foto.jpg"
                body = {"type": "image", "attachments": [{"key": key, "url": "https://untrusted.example.invalid"}]}
                with patch("app.services.social_media.get_minio_client") as storage:
                    storage.return_value.get_object.return_value = {"ContentType": "image/jpeg",
                                                                     "ContentLength": len(picture), "Body": BytesIO(picture)}
                    self.assertEqual((await self.client.post(messages, headers=actor, json={**body, "content": "Legenda"})).status_code, 422)
                    sent = await self.client.post(messages, headers=actor, json=body)
                    self.assertEqual(sent.status_code, 201, sent.text)
                    self.assertEqual(sent.json()["attachments"][0]["key"], key)
            self.assertEqual(sorted(seen), [False, True])
            self.assertEqual({item[0] for item in provider_ops}, {"page", "instagram"})
            for kind, token, method, path, data in provider_ops:
                self.assertEqual((token, method, path), (f"fixture-{kind}", "POST", "611/messages"))
                self.assertEqual(data["recipient"], {"id": "710"})
                self.assertEqual(data["message"]["attachment"], {"type": "image", "payload": {"url": sent_link}})

    async def test_official_human_reply_expires_while_waiting_in_queue(self):
        import httpx
        from sqlalchemy import select
        from time import time
        from app.core.security import create_access_token
        from app.models import Conversation, Message
        from app.services.shared_whatsapp import send_pending_once

        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        event = self.inbound()
        inbound = event["payload"]["entry"][0]["changes"][0]["value"]["messages"][0]
        inbound["timestamp"] = str(int(time()) - 86_400 - 30)
        self.assertEqual((await self.relay(event)).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        route = f"/api/v1/workspaces/{self.org}/conversations/{conversation}"
        self.assertTrue((await self.client.get(route, headers=admin)).json()["whatsapp_shared"])
        denied = await self.client.post(route + "/messages", json={"content": "Resposta fora da janela"}, headers=admin)
        self.assertEqual(denied.status_code, 409)
        inbound.update(id="wamid.window-renewed", timestamp=str(int(time()) - 86_400 + 60))
        self.assertEqual((await self.relay(event)).status_code, 200)
        response = await self.client.post(route + "/messages", json={"content": "Resposta autorizada"}, headers=admin)
        self.assertEqual(response.status_code, 201, response.text)
        from uuid import UUID

        def unexpected(_request):
            self.fail("Provider must not receive a reply after the window has expired")

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            await send_pending_once(client, now=int(time()) + 61)
        async with self.AsyncSessionLocal() as db:
            stored = await db.get(Message, UUID(response.json()["id"]))
            self.assertEqual(stored.provider_status, "failed")

    async def test_csat_requires_explicit_choice_and_projects_actual_router_delivery(self):
        import httpx
        from sqlalchemy import select
        from time import time
        from app.core.security import create_access_token
        from app.models import CsatSurvey, Conversation, Message
        from app.services.shared_whatsapp import send_pending_once

        base = f"/api/v1/workspaces/{self.org}"
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        timestamp = str(int(time()))
        body = self.webhook(messages=[{
            "id": "wamid.fixture-csat", "from": "5511000000000", "timestamp": timestamp,
            "type": "text", "text": {"body": "Obrigado pelo atendimento"},
        }])
        body["automation_allowed"] = True
        attempt = await self.relay(body)
        self.assertEqual(attempt.status_code, 200, attempt.text)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        route = f"{base}/conversations/{conversation}"
        with patch.dict(os.environ, {"CRM_PUBLIC_WEB_URL": "https://crm.example.invalid"}):
            before = await self.client.get(route, headers=admin)
            self.assertTrue(before.json()["csat_available"])
            close = await self.client.patch(route, headers=admin, json={"status": "resolved"})
            self.assertEqual(close.status_code, 200, close.text)
            async with self.AsyncSessionLocal() as db:
                self.assertIsNone(await db.scalar(select(CsatSurvey).where(CsatSurvey.conversation_id == conversation)))
            self.assertEqual((await self.client.patch(route, headers=admin, json={"status": "open"})).status_code, 200)
            for _ in range(2):
                close = await self.client.patch(route, headers=admin, json={"status": "resolved", "send_csat": True})
                self.assertEqual(close.status_code, 200, close.text)
            async with self.AsyncSessionLocal() as db:
                survey, = (await db.scalars(select(CsatSurvey).where(CsatSurvey.conversation_id == conversation))).all()
                self.assertEqual(survey.delivery_status, "queued")
                token, survey_id = survey.token, survey.id
            review_link = f"/api/v1/public/csat/{token}"
            self.assertEqual((await self.client.get(review_link)).status_code, 404)
            broker_calls = []

            def broker(request):
                import json

                queued = json.loads(request.content)
                broker_calls.append(queued)
                self.assertEqual(queued["payload"]["to"], "5511000000000")
                self.assertTrue(queued["automated"])
                self.assertIn(f"https://crm.example.invalid/avaliar/{token}", queued["payload"]["text"]["body"])
                return httpx.Response(200, json={"messages": [{"id": "wamid.sent-fixture-csat"}]})

            async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
                await send_pending_once(client)
                await send_pending_once(client)
            self.assertEqual(len(broker_calls), 1)
            sent = await self.client.get(review_link)
            self.assertEqual(sent.status_code, 200, sent.text)
            self.assertFalse(sent.json()["already_responded"])
            with patch("app.services.csat_service.dispatch") as notice:
                for score in (5, 1):
                    response = await self.client.post(review_link, json={"score": score})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["score"], 5)
                notice.assert_awaited_once()
            async with self.AsyncSessionLocal() as db:
                stored = await db.get(CsatSurvey, survey_id)
                self.assertEqual(stored.delivery_status, "responded")
                outbound = await db.scalar(select(Message).where(
                    Message.conversation_id == conversation, Message.metadata_["shared_whatsapp"].is_not(None),
                    Message.sender_type == "bot",
                ))
                self.assertEqual(outbound.sender_id, self.user)
                self.assertEqual(outbound.provider_status, "sent")

    async def test_meta_social_isolates_verified_accounts_and_reviews_public_replies(self):
        from hashlib import sha256
        import hmac
        import json
        from time import time

        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message

        base = f"/api/v1/workspaces/{self.org}"
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        webhook = "/api/v1/public/meta-social/fixture"
        secret = "synthetic-app-signing-secret"
        verify = "synthetic-challenge-token"
        config = {"fixture": {"app_secret": secret, "verify_token": verify}}
        sends = []

        async def graph(object_type, token, method, path, *, params=None, payload=None):
            account = "600" if object_type == "instagram" else "500"
            self.assertEqual(token, "synthetic-social-token")
            if path == "me":
                return {"user_id": account, "username": "fixture"} if object_type == "instagram" else {
                    "id": account, "name": "Fixture", "category": "Business",
                }
            if path.endswith("/subscribed_apps"):
                field = "comments" if object_type == "instagram" else "feed"
                self.assertEqual((path, method, params), (f"{account}/subscribed_apps", "POST", {"subscribed_fields": f"messages,{field}"}))
                return {"success": True}
            sends.append((object_type, path, payload))
            return {"message_id": "mid.crm.reply"} if path.endswith("/messages") else {"id": "597"}

        async def send_event(body):
            data = json.dumps(body).encode()
            signature = "sha256=" + hmac.new(secret.encode(), data, sha256).hexdigest()
            return await self.client.post(webhook, content=data, headers={"X-Hub-Signature-256": signature})

        with patch.dict(os.environ, {"CRM_META_SOCIAL_APPS": json.dumps(config)}), patch(
            "app.services.meta_social.graph", side_effect=graph,
        ):
            self.assertEqual((await self.client.get(webhook, params={
                "hub.mode": "subscribe", "hub.verify_token": verify, "hub.challenge": "309",
            })).text, "309")
            self.assertEqual((await self.client.post(webhook, json={})).status_code, 403)
            for social_type, channel_type, account in (("page", "facebook", "500"), ("instagram", "instagram", "600")):
                channel = await self.client.post(base + "/channels", headers=admin, json={
                    "display_name": "Canal social de teste", "channel_type": channel_type,
                })
                self.assertEqual(channel.status_code, 201, channel.text)
                self.assertFalse(channel.json()["enabled"])
                channel_id = channel.json()["id"]
                route = base + f"/channels/{channel_id}/meta-social"
                auth = {"object_type": social_type, "app_alias": "fixture", "account_id": account,
                        "token": "synthetic-social-token"}
                self.assertEqual((await self.client.post(route, json=auth, headers=outsider)).status_code, 403)
                self.assertEqual((await self.client.post(route, json={**auth, "account_id": "999"}, headers=admin)).status_code, 409)
                response = await self.client.post(route, json=auth, headers=admin)
                self.assertEqual(response.status_code, 200, response.text)
                direct = {"sender": {"id": "711"}, "recipient": {"id": account}, "timestamp": int(time()*1000),
                          "message": {"mid": "mid.fixture", "text": "Quero conhecer o serviço."}}
                change = ({"field": "comments", "value": {"id": "431", "text": "Qual o horário?"}}
                          if social_type == "instagram" else {"field": "feed", "value": {
                              "item": "comment", "verb": "add", "comment_id": "500_431", "message": "Qual o horário?",
                          }})
                bad_entry = {"id": "001", "messaging": [{**direct, "recipient": {"id": "001"}}]}
                event = {"object": social_type, "entry": [bad_entry, {
                    "id": account, "messaging": [direct, {**direct, "recipient": {"id": "001"}}], "changes": [change],
                }]}
                self.assertEqual((await send_event(event)).json(), {"accepted": 2})
                self.assertEqual((await send_event(event)).json(), {"accepted": 0})
                async with self.AsyncSessionLocal() as db:
                    threads = (await db.scalars(select(Conversation).where(
                        Conversation.channel_account_id == channel_id,
                    ))).all()
                paths = {item.channel_meta["meta_social_mode"]: f"{base}/conversations/{item.id}" for item in threads}
                self.assertEqual(set(paths), {"direct", "public"})
                public = paths["public"]
                reply = {"content": "Atendemos no horário comercial."}
                self.assertEqual((await self.client.get(public, headers=admin)).json()["meta_social_mode"], "public")
                self.assertEqual((await self.client.post(public + "/messages", json=reply, headers=admin)).status_code, 409)
                sent = await self.client.post(paths["direct"] + "/messages", json=reply, headers=admin)
                self.assertEqual(sent.status_code, 201, sent.text)
                self.assertEqual(sent.json()["provider_status"], "sent")
                payload = {"recipient": {"id": "711"}, "message": {"text": reply["content"]}}
                if social_type == "page":
                    payload["messaging_type"] = "RESPONSE"
                self.assertEqual(sends[-1], (social_type, f"{account}/messages", payload))
                replies = public + "/public-replies"
                self.assertEqual((await self.client.get(replies, headers=outsider)).status_code, 403)
                draft = await self.client.post(replies, json=reply, headers=admin)
                self.assertEqual(draft.status_code, 201, draft.text)
                self.assertTrue(draft.json()["can_publish"])
                publish = f"{replies}/{draft.json()['id']}/publish"
                before = len(sends)
                rejected = await self.client.post(publish, json={"confirmed_publication": False}, headers=admin)
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(len(sends), before)
                for _ in range(2):
                    result = await self.client.post(publish, json={"confirmed_publication": True}, headers=admin)
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()["status"], "published")
                self.assertEqual(len(sends), before + 1)
                edge = "431/replies" if social_type == "instagram" else "500_431/comments"
                self.assertEqual(sends[-1], (social_type, edge, {"message": reply["content"]}))
        async with self.AsyncSessionLocal() as db:
            rows = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
            self.assertEqual(len(rows), 8)

    async def test_reports_count_human_response_and_scope(self):
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message
        from app.models.conversation import ConversationEvent
        from app.models.enums import ConvEventType, MessageOrigin, SenderType
        from app.models.enums import WebhookEventStatus
        from app.models.stage9_extras import CsatSurvey
        from app.models.webhook import WebhookEvent

        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            for sender, origin, metadata in [
                (SenderType.bot, MessageOrigin.bot, {}),
                (SenderType.agent, MessageOrigin.crm_agent, {"shared_whatsapp": {}, "delivery_status": "queued"}),
            ]:
                db.add(Message(workspace_id=self.org, conversation_id=conversation.id, sender_id=self.user,
                               sender_type=sender, origin=origin, content="Fixture", metadata_=metadata))
            db.add(ConversationEvent(workspace_id=self.org, conversation_id=conversation.id,
                                     type=ConvEventType.auto_reopened, actor_type="system"))
            db.add(CsatSurvey(workspace_id=self.org, conversation_id=conversation.id,
                              score=5, token=str(uuid4()), responded_at=conversation.created_at))
            db.add_all([
                WebhookEvent(workspace_id=self.org, provider="evolution", status=WebhookEventStatus.failed, error_message="fixture detail"),
                WebhookEvent(workspace_id=self.org, provider="evolution", status=WebhookEventStatus.dead_letter),
                WebhookEvent(workspace_id=self.org, provider="telegram", status=WebhookEventStatus.processed),
                WebhookEvent(workspace_id=self.other, provider="telegram", status=WebhookEventStatus.failed),
            ])
            await db.commit()
        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        path = f"/api/v1/workspaces/{self.org}/reports/attendance"
        self.assertEqual((await self.client.get(path, headers=outsider)).status_code, 403)
        result = await self.client.get(path, headers=auth)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["human_responses"], 0)
        self.assertEqual(result.json()["reopen_events"], 1)
        self.assertEqual(result.json()["csat"]["average"], 5)
        self.assertEqual(result.json()["channels"][0]["count"], 1)
        self.assertEqual(result.json()["connector_issues"], [{"provider": "evolution", "failed": 1, "dead_letter": 1}])
        self.assertNotIn("fixture detail", result.text)
        async with self.AsyncSessionLocal() as db:
            message = await db.scalar(select(Message).where(
                Message.workspace_id == self.org, Message.sender_type == SenderType.agent,
            ))
            message.metadata_ = {"shared_whatsapp": {"state": "confirmed"}, "delivery_status": "sent"}
            await db.commit()
        result = await self.client.get(path, headers=auth)
        self.assertEqual(result.json()["human_responses"], 1)

    async def test_private_history_requires_assignment_or_participation(self):
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, UserWorkspaceMembership
        from app.models.conversation import ConversationParticipant

        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            conversation.is_private = True
            conversation.assignee_id = self.user
            db.add(UserWorkspaceMembership(user_id=self.outsider, workspace_id=self.org))
            await db.commit()
        root = f"/api/v1/workspaces/{self.org}"
        thread = f"{root}/conversations/{conversation.id}"
        timeline = f"{root}/contacts/{conversation.contact_id}/timeline"
        peer = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.assertEqual((await self.client.get(thread + "/messages", headers=peer)).status_code, 404)
        self.assertEqual((await self.client.get(thread + "/events", headers=peer)).status_code, 404)
        self.assertEqual((await self.client.get(thread + "/participants", headers=peer)).status_code, 404)
        denied = await self.client.post(thread + "/participants", headers=peer, json={"user_id": str(self.outsider)})
        self.assertEqual(denied.status_code, 404)
        admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        with patch("app.websocket.manager.manager.broadcast") as workspace_broadcast:
            changed = await self.client.patch(thread, headers=admin, json={"priority": "high"})
            self.assertEqual(changed.status_code, 200, changed.text)
            workspace_broadcast.assert_not_awaited()
        self.assertEqual((await self.client.get(timeline, headers=peer)).json()["conversations"], [])
        async with self.AsyncSessionLocal() as db:
            db.add(ConversationParticipant(workspace_id=self.org, conversation_id=conversation.id, user_id=self.outsider))
            await db.commit()
        authorized = await self.client.get(timeline, headers=peer)
        self.assertEqual(authorized.status_code, 200, authorized.text)
        self.assertEqual((await self.client.get(thread + "/events", headers=peer)).status_code, 200)
        events = authorized.json()["conversations"][0]["items"]
        self.assertEqual(next(event for event in events if event["kind"] == "message")["direction"], "inbound")

    async def test_deactivation_cancels_queued_bot_message(self):
        from time import time

        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Message, SenderType
        from app.models.flow import FlowExecution
        from app.services.shared_whatsapp import send_pending_once

        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        path = f"/api/v1/workspaces/{self.org}/flows"
        graph = {
            "version": 1,
            "nodes": [
                {"id": "a", "type": "trigger", "position": {}, "parameters": {}},
                {"id": "b", "type": "question", "position": {}, "parameters": {"prompt": "Qual o assunto?", "variable": "assunto"}},
                {"id": "c", "type": "end", "position": {}, "parameters": {}},
            ],
            "edges": [{"id": "ab", "source": "a", "target": "b"}, {"id": "bc", "source": "b", "target": "c"}],
        }
        draft = await self.client.post(path, json={
            "name": "Triagem com pergunta", "channel_account_id": str(self.account), "graph": graph,
        }, headers=auth)
        self.assertEqual(draft.status_code, 201, draft.text)
        resource = f"{path}/{draft.json()['id']}"
        self.assertEqual((await self.client.post(f"{resource}/activate", headers=auth)).status_code, 200)
        event = {**self.inbound(), "automation_allowed": True}
        event["payload"]["entry"][0]["changes"][0]["value"]["messages"][0]["timestamp"] = str(int(time()))
        self.assertEqual((await self.relay(event)).status_code, 200)
        self.assertEqual((await self.client.post(f"{resource}/deactivate", headers=auth)).status_code, 200)
        self.assertEqual((await self.client.post(f"{resource}/activate", headers=auth)).status_code, 200)

        class NoProviderSend:
            async def post(self, *args, **kwargs):
                raise AssertionError("A cancelled run must not send to the broker")

        await send_pending_once(NoProviderSend())
        async with self.AsyncSessionLocal() as db:
            run = await db.scalar(select(FlowExecution).where(FlowExecution.workspace_id == self.org))
            message = await db.scalar(select(Message).where(
                Message.workspace_id == self.org, Message.sender_type == SenderType.bot,
            ))
            self.assertEqual(run.status.value, "cancelled")
            self.assertEqual(message.provider_status, "failed")

    async def test_shared_upload_and_send_are_workspace_scoped(self):
        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation
        from app.services.shared_whatsapp import send_pending_once

        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        upload_url = f"/api/v1/media/upload?workspace_id={self.org}"
        files = {"file": ("fixture.pdf", b"%PDF-fixture", "application/pdf")}
        self.assertEqual((await self.client.post(upload_url, files=files, headers=outsider)).status_code, 403)
        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            convo = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
        path = f"/api/v1/workspaces/{self.org}/conversations/{convo.id}/messages"
        link = "https://media.example.invalid/example-fixture"
        with patch("app.api.v1.media.upload_file") as upload, patch("app.api.v1.media.generate_presigned_url", return_value=link):
            uploaded = await self.client.post(upload_url, files=files, headers=auth)
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            self.assertEqual(upload.call_count, 1)
        key = uploaded.json()["key"]
        self.assertEqual((await self.client.get("/api/v1/media/presign", params={"key": key}, headers=outsider)).status_code, 403)
        body = {"type": "file", "attachments": [{"key": key, "url": "https://untrusted.example.invalid"}]}
        with patch("app.services.shared_whatsapp.get_minio_client") as storage, patch(
            "app.services.shared_whatsapp.generate_presigned_url", return_value=link,
        ), patch("app.schemas.message.generate_presigned_url", return_value=link):
            storage.return_value.head_object.return_value = {"ContentType": "application/pdf", "ContentLength": 12}
            wrong_key = key.replace(str(self.org), str(self.other), 1)
            denied = await self.client.post(path, json={**body, "attachments": [{"key": wrong_key}]}, headers=auth)
            self.assertEqual(denied.status_code, 422)
            self.assertFalse(storage.return_value.head_object.called)
            sent = await self.client.post(path, json=body, headers=auth)
        self.assertEqual(sent.status_code, 201, sent.text)
        self.assertEqual(sent.json()["attachments"][0]["key"], key)

        def broker(request):
            import json
            payload = json.loads(request.content)
            self.assertEqual(payload["payload"]["document"], {"link": link, "filename": "fixture.pdf"})
            return httpx.Response(200, json={"messages": [{"id": "wamid.file"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
            await send_pending_once(client)
        with patch("app.schemas.message.generate_presigned_url", return_value=link):
            delivered = await self.client.get(f"{path}/{sent.json()['id']}", headers=auth)
        self.assertEqual(delivered.json()["provider_status"], "sent")

    async def test_approved_template_is_queued_once_with_auditable_content(self):
        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation
        from app.services.shared_whatsapp import send_pending_once

        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        path = f"/api/v1/workspaces/{self.org}/conversations/{conversation}/messages"
        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}", "Idempotency-Key": str(uuid4())}
        template = {"id": "123", "name": "lembrete", "language": "pt_BR", "parameters": ["Cliente de teste"]}
        catalog = {"items": [{
            "id": "123", "name": "lembrete", "language": "pt_BR", "body": "Olá, {{1}}.",
            "header": None, "footer": None, "parameters": 1,
        }]}
        with patch("app.services.whatsapp_templates.list_approved_templates", return_value=catalog) as lookup:
            sent = await self.client.post(path, json={"template": template}, headers=auth)
            self.assertEqual(sent.status_code, 201, sent.text)
            repeated = await self.client.post(path, json={"template": template}, headers=auth)
            self.assertEqual(repeated.json()["id"], sent.json()["id"])
            self.assertEqual(lookup.await_count, 1)
            denied = await self.client.post(path, json={"template": {**template, "id": "789"}}, headers={
                **auth, "Idempotency-Key": str(uuid4()),
            })
            self.assertEqual(denied.status_code, 422)
        self.assertEqual(sent.json()["content"], "Olá, Cliente de teste.")

        def broker(request):
            import json
            data = json.loads(request.content)["payload"]
            self.assertEqual(data["type"], "template")
            self.assertEqual(data["template"]["components"][0]["parameters"], [
                {"type": "text", "text": "Cliente de teste"},
            ])
            return httpx.Response(200, json={"messages": [{"id": "wamid.template"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
            await send_pending_once(client)
        confirmed = await self.client.get(f"{path}/{sent.json()['id']}", headers=auth)
        self.assertEqual(confirmed.json()["provider_status"], "sent")

    async def test_named_template_keeps_exact_header_and_body_bindings_in_the_queue(self):
        import json

        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation
        from app.services.shared_whatsapp import send_pending_once
        from app.services.whatsapp_templates import approved_template

        await self.relay(self.inbound())
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        path = f"/api/v1/workspaces/{self.org}/conversations/{conversation}/messages"
        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        headers = {**auth, "Idempotency-Key": str(uuid4())}
        template = {
            "id": "543", "name": "resumo_pedido", "language": "pt_BR", "status": "APPROVED",
            "category": "UTILITY", "parameter_format": "NAMED", "components": [
                {"type": "HEADER", "format": "TEXT", "text": "Pedido {{codigo_pedido}}"},
                {"type": "BODY", "text": "Olá, {{nome_cliente}}. Situação do pedido: {{etapa_pedido}}."},
            ],
        }
        approved = approved_template(template)
        self.assertEqual(approved["parameters"], 3)
        self.assertEqual(approved["named_variables"], [
            {"component": "header", "name": "codigo_pedido"},
            {"component": "body", "name": "nome_cliente"},
            {"component": "body", "name": "etapa_pedido"},
        ])
        identity = {field: template[field] for field in ("id", "name", "language")}
        variables = [
            {"component": "body", "name": "etapa_pedido", "value": "confirmado"},
            {"component": "header", "name": "codigo_pedido", "value": "BR-42"},
            {"component": "body", "name": "nome_cliente", "value": "Cliente de teste"},
        ]
        with patch("app.services.whatsapp_templates.list_approved_templates", return_value={"items": [approved]}):
            for bad in (
                {"parameters": ["confirmado", "BR-42", "Cliente de teste"]},
                {"named_parameters": variables[:-1]},
                {"named_parameters": [*variables, variables[0]]},
                {"named_parameters": [*variables[:2], {**variables[2], "component": "header"}]},
                {"named_parameters": [*variables[:2], {**variables[2], "name": "nome_incorreto"}]},
            ):
                denied = await self.client.post(path, json={"template": {**identity, **bad}}, headers=headers)
                self.assertEqual(denied.status_code, 422, denied.text)
            sent = await self.client.post(path, json={"template": {**identity, "named_parameters": variables}}, headers=headers)
            self.assertEqual(sent.status_code, 201, sent.text)
            self.assertEqual(sent.json()["content"], "Pedido BR-42\n\nOlá, Cliente de teste. Situação do pedido: confirmado.")
            repeated = await self.client.post(path, json={"template": {**identity, "named_parameters": variables[::-1]}}, headers=headers)
            self.assertEqual(repeated.json()["id"], sent.json()["id"])
            different = await self.client.post(path, json={"template": {**identity, "named_parameters": [
                {**variables[0], "value": "entregue"}, *variables[1:],
            ]}}, headers=headers)
            self.assertEqual(different.status_code, 409)

        calls = []

        def broker(request):
            data = json.loads(request.content)["payload"]
            calls.append(data)
            self.assertEqual(data["template"]["components"], [
                {"type": "header", "parameters": [{"type": "text", "parameter_name": "codigo_pedido", "text": "BR-42"}]},
                {"type": "body", "parameters": [
                    {"type": "text", "parameter_name": "nome_cliente", "text": "Cliente de teste"},
                    {"type": "text", "parameter_name": "etapa_pedido", "text": "confirmado"},
                ]},
            ])
            return httpx.Response(200, json={"messages": [{"id": "wamid.named_template"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
            await send_pending_once(client)
        self.assertEqual(len(calls), 1)

    async def test_approved_template_media_and_buttons_are_scoped_and_rendered(self):
        from time import time

        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message
        from app.services.shared_whatsapp import send_pending_once
        from app.services.whatsapp_templates import approved_template

        self.assertEqual((await self.relay(self.inbound())).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            conversation = await db.scalar(select(Conversation.id).where(Conversation.workspace_id == self.org))
        path = f"/api/v1/workspaces/{self.org}/conversations/{conversation}/messages"
        auth = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        headers = {**auth, "Idempotency-Key": str(uuid4())}
        key = f"{self.org}/uploads/{uuid4()}/fixture.pdf"
        invalid_key = f"{self.other}/uploads/{uuid4()}/other.pdf"
        link = "https://media.example.invalid/fixture.pdf"
        raw = {
            "status": "APPROVED", "category": "UTILITY", "id": "123", "name": "recibo", "language": "pt_BR",
            "components": [
                {"type": "HEADER", "format": "DOCUMENT"},
                {"type": "BODY", "text": "Segue o recibo de {{1}}."},
                {"type": "BUTTONS", "buttons": [
                    {"type": "URL", "text": "Consultar", "url": "https://example.invalid/recibo/{{1}}"},
                    {"type": "QUICK_REPLY", "text": "Recebi"},
                    {"type": "PHONE_NUMBER", "text": "Ligar", "phone_number": "+556300000000"},
                ]},
            ],
        }
        catalog = approved_template(raw)
        self.assertIsNotNone(catalog)
        self.assertFalse(catalog["automation_eligible"])
        self.assertEqual(catalog["media_header"], "document")
        self.assertIsNone(approved_template({**raw, "parameter_format": "NAMED"}))
        body = {"id": "123", "name": "recibo", "language": "pt_BR", "parameters": ["dezembro"],
                "media_key": key, "url_suffixes": ["pedido-15"]}

        with patch("app.services.whatsapp_templates.list_approved_templates", return_value={"items": [catalog]}), patch(
            "app.services.shared_whatsapp.get_minio_client",
        ) as storage, patch("app.services.shared_whatsapp.generate_presigned_url", return_value=link), patch(
            "app.schemas.message.generate_presigned_url", return_value=link,
        ):
            storage.return_value.head_object.return_value = {"ContentType": "application/pdf", "ContentLength": 12}
            wrong_scope = await self.client.post(path, json={"template": {**body, "media_key": invalid_key}}, headers=headers)
            self.assertEqual(wrong_scope.status_code, 422)
            self.assertFalse(storage.return_value.head_object.called)
            missing_suffix = await self.client.post(path, json={"template": {**body, "url_suffixes": []}}, headers=headers)
            self.assertEqual(missing_suffix.status_code, 422)
            wrong_suffix = await self.client.post(path, json={"template": {**body, "url_suffixes": ["https://example.invalid"]}}, headers=headers)
            self.assertEqual(wrong_suffix.status_code, 422)
            sent = await self.client.post(path, json={"template": body}, headers=headers)
            self.assertEqual(sent.status_code, 201, sent.text)
            replay = await self.client.post(path, json={"template": body}, headers=headers)
            self.assertEqual(replay.json()["id"], sent.json()["id"])
            self.assertEqual(storage.return_value.head_object.call_count, 1)
            edited = await self.client.post(path, json={"template": {**body, "url_suffixes": ["pedido-17"]}}, headers=headers)
            self.assertEqual(edited.status_code, 409)
            self.assertEqual(sent.json()["attachments"][0]["name"], "fixture.pdf")

        calls = []
        def broker(request):
            import json
            data = json.loads(request.content)["payload"]
            calls.append(data)
            parts = data["template"]["components"]
            self.assertEqual(parts, [
                {"type": "header", "parameters": [{"type": "document", "document": {"link": link, "filename": "fixture.pdf"}}]},
                {"type": "body", "parameters": [{"type": "text", "text": "dezembro"}]},
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": "pedido-15"}]},
                {"type": "button", "sub_type": "quick_reply", "index": "1",
                 "parameters": [{"type": "payload", "payload": "crm-template:123:1"}]},
            ])
            return httpx.Response(200, json={"messages": [{"id": "wamid.rich_template"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
            await send_pending_once(client)
        self.assertEqual(len(calls), 1)

        incoming = self.inbound()
        value = incoming["payload"]["entry"][0]["changes"][0]["value"]
        value["messages"] = [{
            "id": "wamid.fixture_button", "from": "5511000000000", "timestamp": str(int(time())),
            "type": "button", "button": {"text": "Recebi", "payload": "crm-template:123:1"},
        }]
        self.assertEqual((await self.relay(incoming)).status_code, 200)
        async with self.AsyncSessionLocal() as db:
            response = await db.scalar(select(Message).where(Message.workspace_id == self.org, Message.content == "Recebi"))
            self.assertIsNotNone(response)
            self.assertEqual(str(response.conversation_id), str(conversation))

    async def test_campaign_draft_checks_permission_and_rechecks_opt_out_at_dispatch(self):
        import asyncio
        import json
        from time import time

        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message
        from app.models.enums import MessageOrigin
        from app.services.shared_whatsapp import send_pending_once

        owner = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        outsider = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        base = f"/api/v1/workspaces/{self.org}/campaigns"
        self.assertEqual((await self.client.get(base, headers=outsider)).status_code, 403)
        first_number = "5511000000000"
        second_number = "5511000000001"

        async def inbound(number, content="Olá"):
            event = self.inbound()
            value = event["payload"]["entry"][0]["changes"][0]["value"]
            value["messages"] = [{
                "id": f"wamid.campaign.{uuid4()}", "from": number, "timestamp": str(int(time())),
                "type": "text", "text": {"body": content},
            }]
            result = await self.relay(event)
            self.assertEqual(result.status_code, 200, result.text)

        for number in (first_number, second_number):
            await inbound(number)

        async with self.AsyncSessionLocal() as db:
            conversations = (await db.scalars(select(Conversation).where(Conversation.workspace_id == self.org))).all()
        identifiers = {row.channel_meta["shared_whatsapp_inbound"]["recipient"]: str(row.id) for row in conversations}
        self.assertEqual(set(identifiers), {first_number, second_number})
        participant_ids = list(identifiers.values())
        audience = await self.client.get(base + "/audience", params={"channel_id": str(self.account)}, headers=owner)
        self.assertEqual(audience.status_code, 200, audience.text)
        self.assertEqual({row["permission"] for row in audience.json()["items"]}, {"unrecorded"})
        self.assertNotIn(first_number, audience.text)
        catalog = {"items": [{
            "id": "123", "name": "atualizacoes", "language": "pt_BR", "category": "MARKETING",
            "body": "Novidades de {{periodo}}. Se preferir, responda SAIR.", "parameters": 1, "automation_eligible": True,
            "parameter_format": "NAMED", "named_variables": [{"component": "body", "name": "periodo"}],
            "header": None, "footer": None,
        }]}
        payload = {"name": "Dezembro", "channel_id": str(self.account), "conversation_ids": participant_ids,
                   "template": {"id": "123", "name": "atualizacoes", "language": "pt_BR", "named_parameters": [
                       {"component": "body", "name": "periodo", "value": "dezembro"},
                   ]}}

        with patch("app.services.whatsapp_templates.list_approved_templates", return_value=catalog):
            missing = await self.client.post(base, json=payload, headers=owner)
            self.assertEqual(missing.status_code, 422, missing.text)
            for conversation in participant_ids:
                response = await self.client.put(base + "/permission", headers=owner, json={
                    "channel_id": str(self.account), "conversation_id": conversation, "source": "form",
                    "granted": True, "confirmed": True,
                })
                self.assertEqual(response.status_code, 200, response.text)
            draft = await self.client.post(base, headers=owner, json=payload)
            self.assertEqual(draft.status_code, 201, draft.text)
            detail = base + "/" + draft.json()["id"]
            stored = await self.client.get(detail, headers=owner)
            self.assertEqual(stored.json()["recipient_count"], 2)
            self.assertEqual({row["status"] for row in stored.json()["recipients"]}, {"draft"})
            async with self.AsyncSessionLocal() as db:
                self.assertIsNone(await db.scalar(select(Message.id).where(Message.origin == MessageOrigin.campaign,
                                                                            Message.workspace_id == self.org)))
            launch_a, launch_b = await asyncio.gather(*[
                self.client.post(detail + "/launch", headers=owner, json={"confirmed": True}) for _ in range(2)
            ])
            self.assertEqual([row.status_code for row in (launch_a, launch_b)], [200, 200], (launch_a.text, launch_b.text))

        await inbound(second_number, "SAIR!")
        broker_calls = []

        def broker(request):
            body = json.loads(request.content)
            broker_calls.append(body)
            return httpx.Response(200, json={"messages": [{"id": "wamid.campaign.sent"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
            await send_pending_once(client, int(time()) + 20)
        self.assertEqual([item["payload"]["to"] for item in broker_calls], [first_number])
        self.assertTrue(broker_calls[0]["automated"])
        self.assertEqual(broker_calls[0]["payload"]["template"]["components"], [{
            "type": "body", "parameters": [{"type": "text", "parameter_name": "periodo", "text": "dezembro"}],
        }])
        detail_response = await self.client.get(detail, headers=owner)
        self.assertEqual({row["last_four"]: row["status"] for row in detail_response.json()["recipients"]},
                         {"0000": "sent", "0001": "failed"})
        audience = (await self.client.get(base + "/audience", params={"channel_id": str(self.account)}, headers=owner)).json()
        self.assertEqual({row["last_four"]: row["permission"] for row in audience["items"]},
                         {"0000": "granted", "0001": "withdrawn"})
        cancelled = await self.client.post(detail + "/cancel", headers=owner, json={"confirmed": True})
        self.assertEqual(cancelled.json()["status"], "cancelled")
        self.assertEqual((await self.client.post(detail + "/launch", headers=owner, json={"confirmed": True})).status_code, 409)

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
        from time import time

        import httpx
        from sqlalchemy import select
        from app.core.security import create_access_token
        from app.models import Conversation, Message
        from app.models.flow import FlowExecution
        from app.services.shared_whatsapp import send_pending_once
        from services.whatsapp_router.service import create_app
        from services.whatsapp_router.settings import Settings
        from services.whatsapp_router.store import Store

        store = Store(f"postgresql+psycopg2://router_fixture@127.0.0.1:{self.pg_port}/postgres")
        self.addCleanup(store.close)
        messages_sent, received_by_guto = [], []
        auth = {"Authorization": "Bearer " + create_access_token(str(self.user))}
        flows_path = f"/api/v1/workspaces/{self.org}/flows"
        graph = {
            "version": 1,
            "nodes": [
                {"id": "start", "type": "trigger", "position": {}, "parameters": {}},
                {"id": "menu", "type": "menu", "position": {},
                 "parameters": {"prompt": "Como podemos ajudar?", "options": ["Financeiro", "Suporte"]}},
                {"id": "finance", "type": "assign_agent", "position": {}, "parameters": {"reason": "Financeiro"}},
                {"id": "support", "type": "assign_agent", "position": {}, "parameters": {"reason": "Suporte"}},
                {"id": "other", "type": "assign_agent", "position": {}, "parameters": {"reason": "Outra opção"}},
            ],
            "edges": [
                {"id": "a", "source": "start", "target": "menu"},
                {"id": "b", "source": "menu", "sourceHandle": "1", "target": "finance"},
                {"id": "c", "source": "menu", "sourceHandle": "2", "target": "support"},
                {"id": "d", "source": "menu", "sourceHandle": "fallback", "target": "other"},
            ],
        }
        draft = await self.client.post(flows_path, json={
            "name": "Menu de atendimento", "channel_account_id": str(self.account), "graph": graph,
        }, headers=auth)
        self.assertEqual(draft.status_code, 201, draft.text)
        activated = await self.client.post(f"{flows_path}/{draft.json()['id']}/activate", headers=auth)
        self.assertEqual(activated.status_code, 200, activated.text)
        menu_text = "Como podemos ajudar?\n\n1. Financeiro\n2. Suporte"
        settings = Settings.model_validate({
            "apps": {"pilot": {"id": "11", "secret": "test-provider-secret", "verify_token": "test-verification"}},
            "products": {
                "guto": {"token": "fixture-guto-out", "delivery_token": "fixture-guto-in", "delivery_url": "http://guto/deliver"},
                "crm": {"token": "fixture-crm-to-router", "delivery_token": "fixture-delivery-to-crm",
                        "delivery_url": "http://crm/api/v1/internal/whatsapp-shared/deliveries"},
            },
            "numbers": [{"app": "pilot", "waba_id": "21", "phone_number_id": "31", "access_token": "fake-graph",
                         "automation_product": "crm",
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
            async def webhook(message):
                event = self.inbound()["payload"]
                event["entry"][0]["changes"][0]["value"]["messages"][0].update({"timestamp": str(int(time())), **message})
                raw = json.dumps(event).encode()
                received = await client.post("/webhooks/meta/pilot", content=raw, headers={
                    "X-Hub-Signature-256": "sha256=" + hmac.new(b"test-provider-secret", raw, hashlib.sha256).hexdigest(),
                })
                self.assertEqual(received.status_code, 200)
                await router.state.service.tick()

            await webhook({})
            await webhook({"id": "wamid.too-early", "text": {"body": "1"}})
            async with self.AsyncSessionLocal() as db:
                run = await db.scalar(select(FlowExecution).where(FlowExecution.workspace_id == self.org))
                self.assertEqual(run.status.value, "waiting_input")
                self.assertEqual(run.current_node_id, "menu")
            await send_pending_once(client)
            self.assertEqual(messages_sent, [menu_text])
            reply = {"id": "wamid.reply", "text": {"body": "2"}, "timestamp": str(int(time()))}
            await webhook(reply)
            await webhook(reply)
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
        self.assertEqual(messages_sent, [menu_text, "Resposta CRM", "Resposta GUTO"])
        self.assertEqual([event["kind"] for event in received_by_guto].count("webhook"), 3)
        self.assertTrue(all(not event["automation_allowed"] for event in received_by_guto if event["kind"] == "webhook"))
        async with self.AsyncSessionLocal() as db:
            inbox = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
            self.assertCountEqual([msg.content for msg in inbox], [
                "Olá, preciso de ajuda", menu_text, "1", "2", "Resposta CRM", "Resposta GUTO",
            ])
            self.assertEqual(next(msg for msg in inbox if msg.content == menu_text).sender_type.value, "bot")
            runs = (await db.scalars(select(FlowExecution).where(FlowExecution.workspace_id == self.org))).all()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0].current_node_id, "support")
            self.assertEqual(runs[0].variables["outcome"], "awaiting_agent")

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
