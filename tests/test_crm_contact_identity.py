"""Verify cross-channel contact proof using synthetic provider deliveries and fresh PostgreSQL."""

import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import test_whatsapp_crm_integration as integration


@unittest.skipUnless(os.getenv("RUN_CRM_CONTACT_IDENTITY_PG") == "1", "Set RUN_CRM_CONTACT_IDENTITY_PG=1")
class ContactIdentityTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        integration.CRMIntegrationTest.setUpClass.__func__(cls)

    async def asyncSetUp(self):
        await integration.CRMIntegrationTest.asyncSetUp(self)
        from app.core.encryption import encrypt_payload
        from app.core.security import create_access_token
        from app.models import ChannelAccount, ChannelType
        from app.models.meta_social import MetaSocialBinding

        self.root = f"/api/v1/workspaces/{self.org}"
        self.admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        self.outside = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.tg, self.ig = uuid4(), uuid4()
        self.alias = "identity-fixture"
        self.secret = "fixture-ig-signing"
        self.ig_provider = str(self.ig.int % 10**12)
        tg_auth = patch("app.services.telegram.channel_credentials", return_value={
            "token": "3456:fixture", "webhook_secret": "fixture-telegram",
        })
        meta_auth = patch.dict(os.environ, {"CRM_META_SOCIAL_APPS": json.dumps({
            self.alias: {"app_secret": self.secret, "verify_token": "fixture-verify-identity"},
        })})
        for config in (tg_auth, meta_auth):
            config.start()
            self.addCleanup(config.stop)
        async with self.AsyncSessionLocal.begin() as db:
            db.add_all([
                ChannelAccount(id=self.tg, workspace_id=self.org, channel_type=ChannelType.telegram,
                               external_account_id="3456", display_name="Equipe Telegram"),
                ChannelAccount(id=self.ig, workspace_id=self.org, channel_type=ChannelType.instagram,
                               external_account_id=self.ig_provider, display_name="Equipe Instagram"),
            ])
            await db.flush()
            db.add(MetaSocialBinding(channel_account_id=self.ig, workspace_id=self.org, object_type="instagram",
                                     provider_id=self.ig_provider, app_alias=self.alias,
                                     encrypted_token=encrypt_payload({"access_token": "fixture"})))

    async def telegram(self, number, body, peer=710, *, signed=True):
        response = await self.client.post(f"/api/v1/public/telegram/{self.tg}", json={"message": {
            "message_id": number, "chat": {"id": peer, "type": "private"},
            "from": {"id": peer, "first_name": "Rita"}, "text": body,
        }}, headers={"X-Telegram-Bot-Api-Secret-Token": "fixture-telegram"} if signed else {})
        self.assertEqual(response.status_code, 200 if signed else 403, response.text)

    async def instagram(self, number, body, *, signed=True):
        data = json.dumps({"object": "instagram", "entry": [{"id": self.ig_provider, "messaging": [{
            "sender": {"id": "810"}, "recipient": {"id": self.ig_provider},
            "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
            "message": {"mid": f"mid.identity:{number}", "text": body},
        }]}]}).encode()
        signature = "sha256=" + hmac.new(self.secret.encode(), data, sha256).hexdigest()
        response = await self.client.post(f"/api/v1/public/meta-social/{self.alias}", content=data,
                                          headers={"X-Hub-Signature-256": signature} if signed else {})
        self.assertEqual(response.status_code, 200 if signed else 403, response.text)

    async def whatsapp(self, number, body):
        envelope = integration.CRMIntegrationTest.webhook(self, messages=[{
            "id": f"wamid.identity.{number}", "from": "5511000000011",
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "type": "text", "text": {"body": body},
        }])
        response = await integration.CRMIntegrationTest.relay(self, envelope)
        self.assertEqual(response.status_code, 200, response.text)

    envelope = integration.CRMIntegrationTest.envelope

    async def conversations(self):
        from sqlalchemy import select
        from app.models import Conversation

        async with self.AsyncSessionLocal() as db:
            rows = (await db.scalars(select(Conversation).where(Conversation.workspace_id == self.org))).all()
            return {row.channel_account_id: row for row in rows}

    async def status(self, path, *, headers=None):
        response = await self.client.get(path, headers=headers or self.admin)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("command", response.text)
        return response.json()

    async def timeline(self, contact_id):
        result = await self.client.get(f"{self.root}/contacts/{contact_id}/timeline", headers=self.admin)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["conversations"]

    async def issue(self, path, other):
        result = await self.client.post(path, headers=self.admin, json={"target_conversation_id": str(other)})
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertRegex(result.json()["command"], r"^VINCULAR [A-Z2-7]{20}$")
        return result.json()

    async def test_two_proofs_are_required_and_wrong_chat_or_replay_cannot_link_histories(self):
        from sqlalchemy import select
        from app.models import Conversation, Message, ContactIdentityLink

        await self.instagram(1, "Histórico Instagram")
        await self.telegram(1, "Histórico Telegram")
        conversations = await self.conversations()
        ig, tg = conversations[self.ig], conversations[self.tg]
        path = f"{self.root}/conversations/{ig.id}/identity-links"
        self.assertEqual((await self.client.get(path, headers=self.outside)).status_code, 403)
        self.assertEqual((await self.client.post(path, headers=self.admin, json={"target_conversation_id": str(ig.id)})).status_code, 422)

        await self.telegram(1, "Conversa de outro contato", peer=711)
        candidates = await self.client.get(path + "/candidates", params={"query": "Rit"}, headers=self.admin)
        self.assertEqual(candidates.status_code, 200, candidates.text)
        self.assertEqual(len(candidates.json()), 2)
        self.assertTrue(any(row["conversation_id"] == str(tg.id) for row in candidates.json()))
        issued = await self.issue(path, tg.id)
        command = issued["command"]

        await self.instagram(2, command, signed=False)
        await self.telegram(2, command, peer=711)
        self.assertFalse((await self.status(path))[0]["target_confirmed"])
        await self.instagram(2, command.lower())
        await self.instagram(2, command.lower())
        partial = (await self.status(path))[0]
        self.assertTrue(partial["source_confirmed"])
        self.assertFalse(partial["target_confirmed"])
        self.assertEqual([row["id"] for row in await self.timeline(ig.contact_id)], [str(ig.id)])

        await self.telegram(2, command)
        async with self.AsyncSessionLocal.begin() as db:
            db.add(Conversation(workspace_id=self.org, contact_id=tg.contact_id, channel_account_id=self.tg,
                                is_private=True, assignee_id=self.user))

        verified = (await self.status(path))[0]
        self.assertEqual(verified["status"], "verified")
        timeline = await self.timeline(ig.contact_id)
        self.assertEqual({(row["id"], row["channel_type"], row["verified_link"]) for row in timeline},
                         {(str(ig.id), "instagram", False), (str(tg.id), "telegram", True)})
        async with self.AsyncSessionLocal() as db:
            rows = (await db.scalars(select(Message).where(Message.workspace_id == self.org))).all()
            self.assertFalse(any("VINCULAR" in str(row.content).upper() for row in rows))
            proof = await db.get(ContactIdentityLink, UUID(issued["id"]))
            self.assertIsNotNone(proof.left_proof_id)
            self.assertIsNotNone(proof.right_proof_id)
        self.assertEqual((await self.client.delete(f"{path}/{issued['id']}", headers=self.admin)).status_code, 204)
        self.assertEqual(await self.status(path), [])
        self.assertEqual([row["id"] for row in await self.timeline(ig.contact_id)], [str(ig.id)])

    async def test_reissue_expiration_concurrent_proof_and_consent_withdrawal(self):
        from app.models import ContactIdentityLink

        await self.telegram(1, "Atendimento no Telegram")
        await self.whatsapp(1, "Atendimento no WhatsApp")
        conversations = await self.conversations()
        wa, tg = conversations[self.account], conversations[self.tg]
        path = f"{self.root}/conversations/{wa.id}/identity-links"

        first = await self.issue(path, tg.id)
        second = await self.issue(path, tg.id)
        await self.whatsapp(2, first["command"])
        self.assertFalse((await self.status(path))[0]["source_confirmed"])
        async with self.AsyncSessionLocal.begin() as db:
            current = await db.get(ContactIdentityLink, UUID(second["id"]))
            current.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        await self.whatsapp(3, second["command"])
        await self.telegram(2, second["command"])
        self.assertEqual((await self.status(path))[0]["status"], "expired")
        self.assertEqual(len(await self.timeline(wa.contact_id)), 1)

        third = await self.issue(path, tg.id)
        await asyncio.gather(self.whatsapp(4, third["command"]), self.telegram(3, third["command"]))
        self.assertEqual((await self.status(path))[0]["status"], "verified")
        self.assertEqual(len(await self.timeline(wa.contact_id)), 2)
        privacy = await self.client.patch(f"{self.root}/privacy/subjects/{tg.contact_id}", headers=self.admin,
                                          json={"consent": "withdrawn"})
        self.assertEqual(privacy.status_code, 200, privacy.text)
        self.assertEqual(len(await self.timeline(wa.contact_id)), 1)
        self.assertEqual(await self.status(path), [])
