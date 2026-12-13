"""Device handoff HTTP fixtures using only disposable loopback PostgreSQL."""

import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from secrets import token_urlsafe
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_crm_webchat as webchat_fixture


@unittest.skipUnless(os.getenv("CRM_WEBCHAT_TEST_URL"), "requires disposable loopback PostgreSQL")
class WebchatDeviceHandoffTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the rollout's disposable database, migration round trip, and ASGI setup.
    setUpClass = classmethod(webchat_fixture.WebchatTests.setUpClass.__func__)
    asyncSetUp = webchat_fixture.WebchatTests.asyncSetUp
    site = webchat_fixture.WebchatTests.site
    conversation_for = webchat_fixture.WebchatTests.conversation_for

    @staticmethod
    def bearer(token):
        return {"Authorization": f"Bearer {token}"}

    async def verified_session(self):
        from app.models.channel import ChannelAccount
        from app.models.contact import ContactPhone
        from app.models.conversation import Conversation, Message
        from app.models.enums import ChannelType, SenderType, WhatsAppProvider
        from app.models.webchat_continuity import WebchatContinuity

        site = await self.site()
        site_id = site.rsplit("/", 1)[-1]
        from uuid import UUID

        invite_id, source_id, channel_id, message_id = (uuid4() for _ in range(4))
        invitation = token_urlsafe(32)
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=15)
        peer = "15550101234"
        async with self.sessions.begin() as db:
            db.add_all([
                ChannelAccount(
                    id=channel_id, workspace_id=self.workspace.id, channel_type=ChannelType.whatsapp,
                    provider=WhatsAppProvider.meta_cloud, display_name="WhatsApp fixture",
                    is_official=True, waba_id="synthetic-waba", phone_number_id="synthetic-phone-id",
                ),
                ContactPhone(workspace_id=self.workspace.id, contact_id=self.contact.id, phone=peer),
            ])
            await db.flush()
            db.add(Conversation(
                id=source_id, workspace_id=self.workspace.id, channel_account_id=channel_id,
                contact_id=self.contact.id, is_private=True,
                channel_meta={"shared_whatsapp_inbound": {
                    "recipient": peer, "at": int(now.timestamp()), "automation_allowed": True,
                }},
            ))
            await db.flush()
            db.add(Message(
                id=message_id, workspace_id=self.workspace.id, conversation_id=source_id,
                sender_type=SenderType.agent, sender_id=self.user.id, content="Synthetic WhatsApp-only transcript",
                metadata_={"shared_whatsapp": {
                    "webchat_continuity_id": str(invite_id), "automated": True, "state": "confirmed",
                    "to": peer, "window_until": int(expires.timestamp()),
                }},
            ))
            await db.flush()
            db.add(WebchatContinuity(
                id=invite_id, workspace_id=self.workspace.id, contact_id=self.contact.id, site_id=UUID(site_id),
                source_conversation_id=source_id, source_channel_id=channel_id, actor_id=self.user.id,
                message_id=message_id, token_hash=sha256(invitation.encode()).hexdigest(),
                created_at=now, expires_at=expires,
            ))
        with patch("app.services.shared_whatsapp.enrolled", return_value=True):
            response = await self.client.post(site + "/continuity/redeem", json={"token": invitation})
        self.assertEqual(response.status_code, 201, response.text)
        return site, response.json(), invitation, invite_id

    async def issue(self, site, token):
        return await self.client.post(site + "/continuity/handoff", headers=self.bearer(token))

    async def redeem(self, site, token):
        return await self.client.post(site + "/continuity/handoff/redeem", json={"token": token})

    async def test_transfer_keeps_case_and_webchat_history_without_a_new_message(self):
        from app.models.webchat_continuity import WebchatDeviceHandoff

        site, session, invitation, invite_id = await self.verified_session()
        original = session["resume_token"]
        case = await self.conversation_for(original)
        posted = await self.client.post(site + "/messages", headers=self.bearer(original), json={
            "content": "Synthetic webchat transcript", "client_message_id": str(uuid4()),
        })
        self.assertEqual(posted.status_code, 201, posted.text)
        issued = await self.issue(site, original)
        self.assertEqual(issued.status_code, 201, issued.text)
        self.assertEqual(issued.headers["cache-control"], "no-store")
        token = issued.json()["token"]
        self.assertLessEqual(datetime.fromisoformat(issued.json()["expires_at"]),
                             datetime.now(timezone.utc) + timedelta(minutes=5))
        async with self.sessions() as db:
            handoff = await db.get(WebchatDeviceHandoff, invite_id)
            self.assertEqual(handoff.token_hash, sha256(token.encode()).hexdigest())
        self.assertEqual((await self.redeem(site, invitation)).status_code, 404)
        self.assertEqual((await self.client.get(site + "/messages", headers=self.bearer(token))).status_code, 404)
        results = await asyncio.gather(self.redeem(site, token), self.redeem(site, token))
        self.assertEqual(sorted(item.status_code for item in results), [200, 404])
        result = next(item for item in results if item.status_code == 200)
        self.assertEqual(result.headers["referrer-policy"], "no-referrer")
        self.assertEqual(result.json()["messages"], [])
        self.assertEqual(result.json()["expires_at"], session["expires_at"])
        new_bearer = result.json()["resume_token"]
        self.assertNotEqual(new_bearer, original)
        self.assertEqual(await self.conversation_for(new_bearer), case)
        self.assertEqual((await self.client.get(site + "/messages", headers=self.bearer(original))).status_code, 404)
        transcript = await self.client.get(site + "/messages", headers=self.bearer(new_bearer))
        self.assertEqual(transcript.json()["messages"], [posted.json()])
        self.assertEqual((await self.client.post(site + "/continuity/redeem", json={"token": invitation})).status_code, 404)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(WebchatDeviceHandoff, invite_id))

    async def test_site_binding_anonymous_isolation_and_regeneration(self):
        site, session, _, _ = await self.verified_session()
        bearer = session["resume_token"]
        anonymous = await self.client.post(site + "/sessions", json={"content": "Isolated website fixture"})
        self.assertEqual(anonymous.status_code, 201, anonymous.text)
        self.assertEqual((await self.issue(site, anonymous.json()["resume_token"])).status_code, 404)
        other = f"/api/v1/public/webchat/sites/{uuid4()}"
        first = (await self.issue(site, bearer)).json()["token"]
        latest = (await self.issue(site, bearer)).json()["token"]
        self.assertEqual((await self.issue(other, bearer)).status_code, 404)
        self.assertEqual((await self.redeem(other, latest)).status_code, 404)
        self.assertEqual((await self.redeem(site, first)).status_code, 404)
        self.assertEqual((await self.client.post(site + "/continuity/handoff/redeem", json={
            "token": latest, "phone": "15550101234",
        })).status_code, 404)
        self.assertEqual((await self.redeem(site, latest)).status_code, 200)

    async def test_expiry_and_logout_revoke_pending_link(self):
        site, session, _, _ = await self.verified_session()
        bearer = session["resume_token"]
        token = (await self.issue(site, bearer)).json()["token"]
        future = datetime.now(timezone.utc) + timedelta(minutes=6)
        with patch("app.services.webchat_continuity._now", return_value=future):
            self.assertEqual((await self.redeem(site, token)).status_code, 404)
        pending = (await self.issue(site, bearer)).json()["token"]
        logged_out = await self.client.post(site + "/continuity/logout", headers=self.bearer(bearer))
        self.assertEqual(logged_out.status_code, 204)
        self.assertEqual((await self.redeem(site, pending)).status_code, 404)
        self.assertEqual((await self.issue(site, bearer)).status_code, 404)

    async def test_withdrawal_serializes_against_redemption(self):
        from app.models.webchat_continuity import WebchatDeviceHandoff
        from app.services import privacy

        site, session, _, invite_id = await self.verified_session()
        bearer = session["resume_token"]
        pending = (await self.issue(site, bearer)).json()["token"]
        async with self.sessions.begin() as db:
            await privacy.update_subject(db, self.workspace.id, self.user.id, self.contact.id, {"consent": "withdrawn"})
            redemption = asyncio.create_task(self.redeem(site, pending))
            await asyncio.sleep(0.05)
            self.assertFalse(redemption.done())
        self.assertEqual((await asyncio.wait_for(redemption, 5)).status_code, 404)
        self.assertEqual((await self.client.get(site + "/messages", headers=self.bearer(bearer))).status_code, 404)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(WebchatDeviceHandoff, invite_id))
