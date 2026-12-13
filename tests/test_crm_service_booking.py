"""Exercise published booking slots, routing proof and concurrent confirmation."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
import unittest
from uuid import uuid4

import test_whatsapp_crm_integration as integration
import test_crm_document_requests as document_fixture


@unittest.skipUnless(os.getenv("RUN_CRM_BOOKING_PG") == "1", "requires disposable PostgreSQL")
class ServiceBookingTest(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(integration.CRMIntegrationTest.setUpClass.__func__)
    envelope = integration.CRMIntegrationTest.envelope
    webhook = integration.CRMIntegrationTest.webhook
    relay = integration.CRMIntegrationTest.relay
    asyncSetUp = document_fixture.GuidedDocumentsTest.asyncSetUp
    dispatch = document_fixture.GuidedDocumentsTest.dispatch
    bearer = staticmethod(document_fixture.GuidedDocumentsTest.bearer)

    async def activate(self):
        graph = {"version": 1, "nodes": [
            {"id":"trigger","type":"trigger","position":{},"parameters":{"keyword":"agendar"}},
            {"id":"appointment","type":"request_followup","position":{},
             "parameters":{"request":"appointment","booking_service":"Atendimento inicial"}},
        ],"edges":[{"id":"connect","source":"trigger","target":"appointment"}]}
        response = await self.client.post(self.workspace + "/flows", headers=self.admin, json={
            "name":"Agendar uma consulta", "channel_account_id":str(self.account),
            "trigger_type":"keyword_match", "graph":graph,
        })
        self.assertEqual(response.status_code, 201, response.text)
        detail = f"{self.workspace}/flows/{response.json()['id']}"
        active = await self.client.post(detail + "/activate", headers=self.admin)
        self.assertEqual(active.status_code, 200, active.text)
        return detail

    async def inbound(self, suffix):
        payload = self.webhook(messages=[{
            "type":"text", "id":f"wamid.booking.{suffix}", "from":f"5511000000{suffix}",
            "timestamp":str(int(datetime.now(timezone.utc).timestamp())), "text":{"body":"Quero agendar"},
        }])
        for _ in range(2):
            reply = await self.relay({**payload, "automation_allowed": True})
            self.assertEqual(reply.status_code, 200, reply.text)

    async def verify(self, event):
        self.assertTrue(event["origin_only"])
        outbound = event["payload"]["text"]["body"]
        self.assertIn("Escolha um horário", outbound)
        self.assertNotIn("Atendimento inicial", outbound)
        redeemed = await self.client.post(self.public + "/continuity/redeem", json={"token":outbound.rsplit("#", 1)[1]})
        self.assertEqual(redeemed.status_code, 201, redeemed.text)
        return self.bearer(redeemed.json()["resume_token"])

    @property
    def slots(self):
        return self.workspace + "/service-operations/booking-slots"

    async def publish(self, title, starts_at, headers=None):
        return await self.client.post(self.slots, headers=headers or self.admin, json={
            "title": title, "agent_id": str(self.user), "starts_at": starts_at.isoformat(),
            "ends_at": (starts_at + timedelta(minutes=30)).isoformat(),
        })

    async def offers(self, headers):
        result = await self.client.get(self.public + "/booking-requests", headers=headers)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["items"]

    async def confirm(self, headers, request, slot):
        return await self.client.post(f"{self.public}/booking-requests/{request}/confirm",
                                      headers=headers, json={"slot_id":slot})

    async def test_verified_requests_race_into_calendar_and_reload(self):
        from sqlalchemy import select
        from app.models.service_booking import ServiceBookingRequest
        from app.models.service_operations import ServiceAppointment, ServiceOperationEvent

        flow = await self.activate()
        preview = await self.client.post(flow + "/preview", headers=self.admin, json={"message":"agendar"})
        self.assertEqual(preview.json()["steps"][-1]["booking_service"], "Atendimento inicial")
        async with self.AsyncSessionLocal() as db:
            self.assertIsNone(await db.scalar(select(ServiceBookingRequest.id).where(
                ServiceBookingRequest.workspace_id == self.org,
            )))
        start = datetime.now(timezone.utc) + timedelta(days=1)
        published = await self.publish("atendimento inicial", start)
        self.assertEqual(published.status_code, 201, published.text)
        slot = published.json()["id"]
        duplicate = await self.publish("Serviço diferente", start)
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        other = await self.publish("Serviço diferente", start + timedelta(hours=1))
        self.assertEqual(other.status_code, 201, other.text)
        self.assertEqual((await self.client.get(self.slots, headers=self.outside)).status_code, 403)
        self.assertEqual((await self.publish("Extra", start, self.outside)).status_code, 403)

        await self.inbound("11")
        await self.inbound("22")
        await self.dispatch()
        self.assertEqual(len(self.sent), 2)
        headers = [await self.verify(event) for event in self.sent]
        records = [(await self.offers(auth))[0] for auth in headers]
        for record in records:
            self.assertEqual([item["id"] for item in record["slots"]], [slot])
            self.assertNotIn("agent_id", record["slots"][0])
        executions = (await self.client.get(flow + "/executions", headers=self.admin)).json()
        self.assertEqual({e["followup"]["booking_request_id"] for e in executions},
                         {record["id"] for record in records})
        guest = await self.client.post(self.public + "/sessions", json={"content":"Sou outro visitante."})
        self.assertEqual(guest.status_code, 201, guest.text)
        anonymous = self.bearer(guest.json()["resume_token"])
        self.assertEqual(await self.offers(anonymous), [])
        self.assertEqual((await self.confirm(anonymous, records[0]["id"], slot)).status_code, 404)
        self.assertEqual((await self.confirm(headers[0], records[1]["id"], slot)).status_code, 404)
        self.assertEqual((await self.confirm(headers[0], records[0]["id"], other.json()["id"])).status_code, 409)

        responses = await asyncio.gather(*(self.confirm(auth, record["id"], slot)
                                           for auth, record in zip(headers, records)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409], [r.text for r in responses])
        winner = next(i for i, r in enumerate(responses) if r.status_code == 200)
        saved = responses[winner].json()
        self.assertEqual(saved["status"], "confirmed")
        self.assertEqual(await self.offers(headers[winner]), [saved])
        self.assertEqual((await self.confirm(headers[winner], records[winner]["id"], slot)).json(), saved)
        self.assertEqual((await self.offers(headers[1 - winner]))[0]["slots"], [])
        self.assertEqual((await self.client.delete(self.slots + "/" + slot, headers=self.admin)).status_code, 409)
        self.assertEqual((await self.client.delete(self.slots + "/" + other.json()["id"], headers=self.admin)).status_code, 204)

        async with self.AsyncSessionLocal() as db:
            (row,) = (await db.scalars(select(ServiceAppointment).where(
                ServiceAppointment.workspace_id == self.org,
            ))).all()
            self.assertEqual(row.source, "webchat_booking")
            audit = await db.scalar(select(ServiceOperationEvent).where(ServiceOperationEvent.resource_id == row.id))
            self.assertEqual((audit.source, audit.actor_id), ("webchat_booking", None))
            appointment_id, source_id = row.id, row.conversation_id
        agenda = await self.client.get(self.workspace + "/service-operations/calendar", headers=self.admin, params={
            "starts_at": (start - timedelta(hours=1)).isoformat(), "ends_at": (start + timedelta(hours=1)).isoformat(),
        })
        self.assertEqual(agenda.status_code, 200, agenda.text)
        self.assertEqual(agenda.json()["items"][0]["conversation_id"], str(source_id))
        cancel = await self.client.delete(
            f"{self.workspace}/conversations/{source_id}/service-operations/appointments/{appointment_id}",
            headers=self.admin, params={"revision": 1},
        )
        self.assertEqual(cancel.status_code, 200, cancel.text)
        self.assertEqual((await self.offers(headers[winner]))[0]["status"], "cancelled")
        self.assertEqual((await self.offers(headers[1 - winner]))[0]["slots"], [])

    async def test_withdrawn_expired_and_manually_conflicting_slots(self):
        from sqlalchemy import update
        from app.models.service_booking import ServiceBookingRequest

        await self.activate()
        await self.inbound("33")
        await self.dispatch()
        auth = await self.verify(self.sent[0])
        (offer,) = await self.offers(auth)
        self.assertEqual(offer["slots"], [])
        start = datetime.now(timezone.utc) + timedelta(days=1)
        first = await self.publish("Atendimento inicial", start)
        self.assertEqual(first.status_code, 201, first.text)
        slot = first.json()["id"]
        self.assertEqual((await self.client.delete(self.slots + "/" + slot, headers=self.admin)).status_code, 204)
        self.assertEqual((await self.confirm(auth, offer["id"], slot)).status_code, 409)

        second = await self.publish("Atendimento inicial", start)
        self.assertEqual(second.status_code, 201, second.text)
        async with self.AsyncSessionLocal.begin() as db:
            from sqlalchemy import select
            from app.models.service_operations import ServiceAppointment

            row = await db.scalar(select(ServiceBookingRequest).where(ServiceBookingRequest.workspace_id == self.org))
            db.add(ServiceAppointment(
                workspace_id=self.org, conversation_id=row.conversation_id, contact_id=row.contact_id,
                agent_id=self.user, title="Reserva da equipe", starts_at=start, ends_at=start + timedelta(minutes=30),
            ))
        self.assertEqual((await self.offers(auth))[0]["slots"], [])
        blocked = await self.confirm(auth, offer["id"], second.json()["id"])
        self.assertEqual(blocked.status_code, 409, blocked.text)

        async with self.AsyncSessionLocal.begin() as db:
            await db.execute(update(ServiceBookingRequest).where(ServiceBookingRequest.workspace_id == self.org)
                             .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        self.assertEqual(await self.offers(auth), [])
        expired = await self.confirm(auth, offer["id"], second.json()["id"])
        self.assertEqual(expired.status_code, 409, expired.text)
