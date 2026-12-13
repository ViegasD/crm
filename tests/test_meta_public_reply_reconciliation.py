"""Public reply reconciliation with synthetic Graph responses and disposable PostgreSQL."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import test_whatsapp_crm_integration as integration


@unittest.skipUnless(os.getenv("RUN_CRM_META_REPLY_PG") == "1", "Set RUN_CRM_META_REPLY_PG=1 in a separate test process")
class MetaPublicReplyReconciliationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        integration.CRMIntegrationTest.setUpClass.__func__(cls)

    async def asyncSetUp(self):
        await integration.CRMIntegrationTest.asyncSetUp(self)
        from app.core.security import create_access_token

        self.headers = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        self.outside_headers = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.confirmed = {"confirmed_publication": True}
        self.content = "Resposta pública sintética."
        self.graph = AsyncMock()
        graphs = patch("app.services.meta_social.graph", self.graph)
        graphs.start()
        self.addCleanup(graphs.stop)

    async def thread(self, kind, account, source, *, existing=None):
        from app.core.encryption import encrypt_payload
        from app.models import ChannelAccount, ChannelType, Contact, Conversation
        from app.models.meta_social import MetaSocialBinding

        thread_id = uuid4()
        async with self.AsyncSessionLocal() as db:
            if existing:
                original = await db.get(Conversation, existing)
                channel, contact = original.channel_account_id, original.contact_id
            else:
                channel, contact = uuid4(), uuid4()
                db.add_all([
                    ChannelAccount(id=channel, workspace_id=self.org, display_name="Synthetic account",
                                   channel_type=ChannelType.facebook if kind == "page" else ChannelType.instagram),
                    Contact(id=contact, workspace_id=self.org, name="Synthetic source",
                            integration_id=f"meta-social:{channel}:public:{source}"),
                ])
                await db.flush()
                db.add(MetaSocialBinding(channel_account_id=channel, workspace_id=self.org,
                                         app_alias="fixture", object_type=kind, provider_id=account,
                                         encrypted_token=encrypt_payload({"access_token": "synthetic-token"})))
            db.add(Conversation(id=thread_id, workspace_id=self.org, channel_account_id=channel, contact_id=contact,
                                channel_meta={"meta_social_mode": "public", "meta_social_source_id": source}))
            await db.commit()
        return thread_id, f"/api/v1/workspaces/{self.org}/conversations/{thread_id}/public-replies"

    async def draft(self, path):
        response = await self.client.post(path, headers=self.headers, json={"content": self.content})
        self.assertEqual(response.status_code, 201, response.text)
        return f"{path}/{response.json()['id']}"

    async def publish(self, draft):
        return await self.client.post(draft + "/publish", headers=self.headers, json=self.confirmed)

    async def reconcile(self, draft, reply_id, *, headers=None):
        return await self.client.post(draft + "/reconcile", headers=headers or self.headers,
                                      json={**self.confirmed, "provider_reply_id": reply_id})

    async def test_facebook_ambiguous_results_stay_pending_and_exact_reply_is_recorded_once(self):
        from fastapi import HTTPException
        from sqlalchemy import select
        from app.models import Message
        from app.models.audit import SecurityAuditLog
        from app.models.conversation import ConversationEvent

        thread_id, path = await self.thread("page", "500", "500_431")
        _, reopened_path = await self.thread("page", "500", "500_431", existing=thread_id)
        draft = await self.draft(path)
        second_draft = await self.draft(reopened_path)
        self.graph.side_effect = HTTPException(502)
        sent = await self.publish(draft)
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual(sent.json()["status"], "unknown")
        self.assertTrue(sent.json()["can_reconcile"])
        self.assertEqual((await self.publish(draft)).json()["status"], "unknown")
        self.assertEqual((await self.publish(second_draft)).status_code, 409)
        self.assertTrue((await self.client.get(reopened_path, headers=self.headers)).json()[0]["publish_blocked"])
        self.graph.assert_awaited_once_with("page", "synthetic-token", "POST", "500_431/comments",
                                            payload={"message": self.content})

        self.assertEqual((await self.reconcile(draft, "500_777", headers=self.outside_headers)).status_code, 403)
        self.assertEqual((await self.reconcile(draft, "500_777/replies")).status_code, 422)
        unconfirmed = await self.client.post(draft + "/reconcile", headers=self.headers,
                                             json={"confirmed_publication": False, "provider_reply_id": "500_777"})
        self.assertEqual(unconfirmed.status_code, 422)
        wrong_thread = f"{reopened_path}/{draft.rsplit('/', 1)[-1]}"
        self.assertEqual((await self.reconcile(wrong_thread, "500_777")).status_code, 404)
        self.assertEqual(self.graph.await_count, 1)
        self.assertEqual((await self.reconcile(draft, "500_777")).status_code, 503)
        self.graph.side_effect = None
        now = datetime.now(timezone.utc)
        verified = {"id": "500_777", "parent": {"id": "500_431"}, "from": {"id": "500"},
                    "message": self.content, "created_time": now.isoformat(), "is_private": False}
        for bad in (
            {"id": "500_999"}, {"parent": {"id": "500_999"}}, {"from": {"id": "999"}},
            {"from": None}, {"message": self.content + " "}, {"is_private": True}, {"is_private": None},
            {"is_hidden": True}, {"created_time": (now - timedelta(days=1)).isoformat()},
        ):
            with self.subTest(bad=bad):
                self.graph.return_value = {**verified, **bad}
                self.assertEqual((await self.reconcile(draft, "500_777")).status_code, 409)
        self.assertEqual((await self.client.get(path, headers=self.headers)).json()[0]["status"], "unknown")
        async with self.AsyncSessionLocal() as db:
            self.assertIsNone(await db.scalar(select(Message.id).where(Message.conversation_id == thread_id)))

        self.graph.return_value = verified
        count = self.graph.await_count
        results = await asyncio.gather(self.reconcile(draft, "500_777"), self.reconcile(draft, "500_777"))
        for result in results:
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["status"], "published")
        self.assertEqual(self.graph.await_count, count + 1)
        self.graph.assert_awaited_with("page", "synthetic-token", "GET", "500_777",
                                       params={"fields": "id,parent,from,message,created_time,is_private,is_hidden"})
        self.assertEqual((await self.reconcile(draft, "500_999")).status_code, 409)
        async with self.AsyncSessionLocal() as db:
            message = (await db.scalars(select(Message).where(Message.conversation_id == thread_id))).one()
            self.assertEqual(message.metadata_["public_reply_id"], "500_777")
            self.assertEqual(message.created_at, now)
            self.assertEqual(message.sender_id, self.user)
            self.assertIsNotNone((await db.scalars(select(ConversationEvent.id).where(
                ConversationEvent.conversation_id == thread_id,
            ))).one_or_none())
            audit = (await db.scalars(select(SecurityAuditLog).where(
                SecurityAuditLog.target_id == UUID(draft.rsplit("/", 1)[-1]),
                SecurityAuditLog.action == "social.public_reply_reconciled",
            ))).one()
            self.assertEqual(audit.new_value["provider_reply_id"], "500_777")

        self.graph.return_value = {}
        self.assertEqual((await self.publish(second_draft)).json()["status"], "unknown")
        count = self.graph.await_count
        self.assertEqual((await self.reconcile(second_draft, "500_777")).status_code, 409)
        self.assertEqual(self.graph.await_count, count)

    async def test_instagram_resolves_interrupted_send_with_professional_account_identity(self):
        from sqlalchemy import select
        from app.models import UserWorkspaceMembership, WorkspaceRole
        from app.models.audit import SecurityAuditLog
        from app.models.meta_social import MetaPublicReply

        _, path = await self.thread("instagram", "600", "431")
        draft = await self.draft(path)
        self.graph.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.publish(draft)
        self.graph.side_effect = None
        self.assertEqual((await self.publish(draft)).json()["status"], "publishing")
        self.assertEqual((await self.reconcile(draft, "777")).status_code, 409)
        self.graph.assert_awaited_once_with("instagram", "synthetic-token", "POST", "431/replies",
                                            payload={"message": self.content})
        async with self.AsyncSessionLocal() as db:
            row = await db.get(MetaPublicReply, UUID(draft.rsplit("/", 1)[-1]))
            audit = await db.scalar(select(SecurityAuditLog).where(SecurityAuditLog.target_id == row.id))
            audit.created_at -= timedelta(minutes=2)
            # Previously sent rows have an approval record without the source stamp.
            audit.new_value = None
            db.add(UserWorkspaceMembership(workspace_id=self.org, user_id=self.outsider,
                                           role=WorkspaceRole.supervisor))
            await db.commit()

        verified = {"id": "777", "parent_id": "431", "text": self.content,
                    "timestamp": datetime.now(timezone.utc).isoformat(), "from": {"id": "600"}}
        self.graph.return_value = verified
        self.assertTrue((await self.client.get(path, headers=self.outside_headers)).json()[0]["can_reconcile"])
        self.assertEqual((await self.reconcile(draft, "777", headers=self.outside_headers)).status_code, 409)
        self.graph.return_value = {**verified, "user": {"id": "600"}, "from": {"id": "999"}}
        result = await self.reconcile(draft, "777", headers=self.outside_headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "published")
        self.graph.assert_awaited_with("instagram", "synthetic-token", "GET", "777",
                                       params={"fields": "id,parent_id,user,text,timestamp,hidden"})
