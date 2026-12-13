"""Exercise guided document intake on the actual router and Webchat endpoints."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import test_whatsapp_crm_integration as integration


@unittest.skipUnless(os.getenv("RUN_CRM_DOCUMENT_REQUESTS_PG") == "1", "requires disposable PostgreSQL")
class GuidedDocumentsTest(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(integration.CRMIntegrationTest.setUpClass.__func__)
    envelope = integration.CRMIntegrationTest.envelope
    webhook = integration.CRMIntegrationTest.webhook
    relay = integration.CRMIntegrationTest.relay
    sample = b"%PDF-1.4\nSynthetic fixture"

    async def asyncSetUp(self):
        await integration.CRMIntegrationTest.asyncSetUp(self)
        from app.core.security import create_access_token
        from app.models import ChannelAccount, ChannelType
        from app.models.webchat import WebchatSite

        self.site = uuid4()
        self.webchat_channel = uuid4()
        async with self.AsyncSessionLocal.begin() as db:
            official = await db.get(ChannelAccount, self.account)
            official.is_official = True
            official.auto_assignment = False
            db.add(ChannelAccount(id=self.webchat_channel, channel_type=ChannelType.live_chat,
                                  workspace_id=self.org, display_name="Chat de teste"))
            await db.flush()
            db.add(WebchatSite(id=self.site, workspace_id=self.org, channel_account_id=self.webchat_channel,
                               display_name="Chat de teste", allowed_origins=["https://crm.example.invalid"]))
        config = patch.dict(os.environ, {"CRM_PUBLIC_WEB_URL": "https://crm.example.invalid"})
        config.start()
        self.addCleanup(config.stop)
        self.admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        self.outside = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.workspace = f"/api/v1/workspaces/{self.org}"
        self.public = f"/api/v1/public/webchat/sites/{self.site}"
        self.sent = []

    async def publish(self, title="Comprovante de endereço"):
        graph = {"version": 1, "nodes": [
            {"id":"trigger","type":"trigger","position":{},"parameters":{"keyword":"documento"}},
            {"id":"document","type":"request_followup","position":{},
             "parameters":{"request":"documents","document_title":title}},
        ],"edges":[{"id":"connect","source":"trigger","target":"document"}]}
        created = await self.client.post(self.workspace + "/flows", headers=self.admin, json={
            "name":"Enviar comprovante", "channel_account_id":str(self.account), "trigger_type":"keyword_match", "graph":graph,
        })
        self.assertEqual(created.status_code, 201, created.text)
        detail = self.workspace + "/flows/" + created.json()["id"]
        active = await self.client.post(detail + "/activate", headers=self.admin)
        self.assertEqual(active.status_code, 200, active.text)
        return detail

    async def inbound(self):
        payload = self.webhook(messages=[{
            "type":"text","id":"wamid.document-request-fixture","from":"5511000000000",
            "timestamp":str(int(datetime.now(timezone.utc).timestamp())),
            "text":{"body":"Quero enviar o documento"},
        }])
        self.assertEqual((await self.relay({**payload, "automation_allowed":True})).status_code, 200)
        self.assertEqual((await self.relay({**payload, "automation_allowed":True})).status_code, 200)
        from sqlalchemy import select
        from app.models import Conversation

        async with self.AsyncSessionLocal() as db:
            source = await db.scalar(select(Conversation).where(
                Conversation.workspace_id == self.org, Conversation.channel_account_id == self.account,
            ))
        return source

    async def dispatch(self):
        from app.services.shared_whatsapp import send_pending_once

        def broker(request):
            body = json.loads(request.content)
            self.sent.append(body)
            return httpx.Response(200, json={"messages":[{"id": f"wamid.document.{self.org}.{len(self.sent)}"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
            await send_pending_once(client)

    async def redeemed(self):
        await self.dispatch()
        (event,) = self.sent
        self.assertTrue(event["origin_only"])
        outbound = event["payload"]["text"]["body"]
        self.assertNotIn("Comprovante de endereço", outbound)
        token = outbound.rsplit("#", 1)[1]
        result = await self.client.post(self.public + "/continuity/redeem", json={"token":token})
        self.assertEqual(result.status_code, 201, result.text)
        return result.json()["resume_token"]

    @staticmethod
    def bearer(token):
        return {"Authorization":f"Bearer {token}"}

    async def upload(self, token, request_id=None, message_id=None, content=None):
        params = {"filename":"comprovante.pdf"}
        if request_id is not None:
            params["document_request_id"] = str(request_id)
        return await self.client.post(self.public + "/attachments/" + str(message_id or uuid4()),
                                      params=params, headers={**self.bearer(token), "Content-Type":"application/pdf"},
                                      content=self.sample if content is None else content)

    async def test_verified_exact_upload_receipt_and_retry(self):
        from sqlalchemy import select
        from app.models import Message
        from app.models.document_request import DocumentRequest
        from app.models.service_operations import ServiceOperationEvent

        flow = await self.publish()
        preview = await self.client.post(flow + "/preview", headers=self.admin, json={"message":"documento"})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["steps"][-1]["document_title"], "Comprovante de endereço")
        async with self.AsyncSessionLocal() as db:
            self.assertIsNone(await db.scalar(select(DocumentRequest.id).where(DocumentRequest.workspace_id == self.org)))
        source = await self.inbound()
        view = f"{self.workspace}/conversations/{source.id}/document-requests"
        status = await self.client.get(view, headers=self.admin)
        self.assertEqual(status.status_code, 200, status.text)
        (record,) = status.json()["items"]
        self.assertEqual(record["status"], "pending")
        history = await self.client.get(flow + "/executions", headers=self.admin)
        self.assertEqual(history.json()[0]["followup"]["document_request_id"], record["id"])
        self.assertEqual((await self.client.get(view, headers=self.outside)).status_code, 403)
        verified = await self.redeemed()
        open_visitor = await self.client.post(self.public + "/sessions", json={"content":"Olá, sou outro visitante."})
        self.assertEqual(open_visitor.status_code, 201, open_visitor.text)
        visitor = open_visitor.json()["resume_token"]
        listed = await self.client.get(self.public + "/document-requests", headers=self.bearer(visitor))
        self.assertEqual(listed.json(), {"items":[]})
        listing = await self.client.get(self.public + "/document-requests", headers=self.bearer(verified))
        self.assertEqual(listing.json()["items"], [{k:record[k] for k in ("id","title","status")}])
        with patch("app.services.webchat.upload_file") as storage:
            self.assertEqual((await self.upload(visitor, record["id"])).status_code, 404)
            self.assertEqual((await self.upload(verified, record["id"], content=b"<html>test</html>")).status_code, 415)
            storage.assert_not_called()
            generic = await self.upload(verified)
            self.assertEqual(generic.status_code, 201, generic.text)
            still_pending = await self.client.get(self.public + "/document-requests", headers=self.bearer(verified))
            self.assertEqual(still_pending.json()["items"][0]["status"], "pending")
            request_message = uuid4()
            result, duplicate = await asyncio.gather(
                self.upload(verified, record["id"], request_message), self.upload(verified, record["id"], request_message),
            )
            self.assertEqual(sorted([result.status_code, duplicate.status_code]), [200, 201], (result.text, duplicate.text))
            self.assertEqual(result.json()["id"], duplicate.json()["id"])
            self.assertEqual((await self.upload(verified, None, request_message)).status_code, 409)
            self.assertEqual((await self.upload(verified, record["id"])).status_code, 409)
            self.assertEqual(storage.call_count, 2)

        confirmed = (await self.client.get(view, headers=self.admin)).json()["items"][0]
        self.assertEqual(confirmed["status"], "received")
        self.assertEqual(confirmed["received_message_id"], result.json()["id"])
        self.assertEqual(confirmed["demand_id"], record["demand_id"])
        self.assertNotEqual(confirmed["received_conversation_id"], str(source.id))
        async with self.AsyncSessionLocal() as db:
            db_row = await db.get(DocumentRequest, UUID(record["id"]))
            stored = await db.get(Message, db_row.message_id)
            self.assertEqual(stored.metadata_["document_request_id"], record["id"])
            events = (await db.scalars(select(ServiceOperationEvent).where(
                ServiceOperationEvent.workspace_id == self.org, ServiceOperationEvent.action == "flow_document_received",
            ))).all()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].result["demand_id"], record["demand_id"])

    async def test_withdrawal_stops_request_and_queued_invite(self):
        from sqlalchemy import select
        from app.models.document_request import DocumentRequest

        await self.publish()
        thread = await self.inbound()
        result = await self.client.patch(self.workspace + f"/privacy/subjects/{thread.contact_id}",
                                         headers=self.admin, json={"consent":"withdrawn"})
        self.assertEqual(result.status_code, 200, result.text)
        await self.dispatch()
        self.assertEqual(self.sent, [])
        async with self.AsyncSessionLocal() as db:
            row = await db.scalar(select(DocumentRequest).where(DocumentRequest.workspace_id == self.org))
            self.assertIsNotNone(row.revoked_at)

    async def test_two_sites_hold_for_agent_choice(self):
        from app.models.webchat import WebchatSite

        async with self.AsyncSessionLocal.begin() as db:
            from app.models import ChannelAccount, ChannelType

            channel = ChannelAccount(workspace_id=self.org, channel_type=ChannelType.live_chat, display_name="Outro chat")
            db.add(channel)
            await db.flush()
            db.add(WebchatSite(workspace_id=self.org, channel_account_id=channel.id,
                               display_name="Segundo chat", allowed_origins=["https://second.example.invalid"]))
        await self.publish()
        source = await self.inbound()
        await self.dispatch()
        self.assertEqual(self.sent, [])
        view = f"{self.workspace}/conversations/{source.id}"
        details = await self.client.get(view + "/document-requests", headers=self.admin)
        self.assertEqual(details.json()["items"][0]["status"], "pending")
        selected = await self.client.post(view + "/webchat-continuity", headers=self.admin,
                                          json={"site_id":str(self.site)})
        self.assertEqual(selected.status_code, 202, selected.text)
        token = await self.redeemed()
        listed = await self.client.get(self.public + "/document-requests", headers=self.bearer(token))
        self.assertEqual(listed.json()["items"][0]["id"], details.json()["items"][0]["id"])

    async def test_reissuing_expired_invite_keeps_document_on_same_protocol(self):
        from sqlalchemy import select
        from app.models.webchat_continuity import WebchatContinuity
        from app.models.document_request import DocumentRequest

        await self.publish()
        source = await self.inbound()
        async with self.AsyncSessionLocal.begin() as db:
            invite = await db.scalar(select(WebchatContinuity).where(WebchatContinuity.workspace_id == self.org))
            request_id = await db.scalar(select(DocumentRequest.id).where(DocumentRequest.workspace_id == self.org))
            point = datetime.now(timezone.utc)
            invite.created_at = point - timedelta(minutes=20)
            invite.expires_at = point - timedelta(minutes=5)
        await self.dispatch()
        self.assertEqual(self.sent, [])
        selected = await self.client.post(f"{self.workspace}/conversations/{source.id}/webchat-continuity",
                                          headers=self.admin, json={"site_id":str(self.site)})
        self.assertEqual(selected.status_code, 202, selected.text)
        token = await self.redeemed()
        listed = await self.client.get(self.public + "/document-requests", headers=self.bearer(token))
        self.assertEqual(listed.json()["items"][0]["id"], str(request_id))
