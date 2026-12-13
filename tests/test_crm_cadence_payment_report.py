"""Payment report verification against a disposable PostgreSQL cluster and fake Asaas data."""

from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_whatsapp_crm_integration as integration


DUE = date(2026, 12, 10)
PAID = datetime(2026, 12, 10, 14, tzinfo=timezone.utc)


@unittest.skipUnless(os.getenv("RUN_CRM_PAYMENT_REPORT_PG") == "1",
                     "Set RUN_CRM_PAYMENT_REPORT_PG=1 for disposable PostgreSQL")
class CadencePaymentReportTest(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(integration.CRMIntegrationTest.setUpClass.__func__)
    asyncSetUp = integration.CRMIntegrationTest.asyncSetUp

    def auth(self, user=None):
        from app.core.security import create_access_token

        return {"Authorization": f"Bearer {create_access_token(str(user or self.user))}"}

    async def connect(self, db, workspace):
        from app.core.encryption import encrypt_payload
        from app.models.customer_billing import CustomerBillingConnection

        db.add(CustomerBillingConnection(workspace_id=workspace, mode="sandbox", encrypted_credential=encrypt_payload({
            "token": "synthetic-key", "webhook_hash": sha256(b"synthetic-webhook").hexdigest(),
        })))

    async def add_invoice(self, db, key, *, status="RECEIVED", mode="sandbox", workspace=None, visibility=None,
                          paid_on=DUE, paid_at=PAID, amount=1000, cadence=True):
        from app.models import Contact, Conversation
        from app.models.customer_billing import BillingCustomer, CustomerInvoice, InvoiceCadence

        workspace = workspace or self.org
        contact = Contact(id=uuid4(), workspace_id=workspace, name=f"Private fixture {key}", document="12345678909")
        conversation = Conversation(id=uuid4(), workspace_id=workspace, channel_account_id=self.account,
                                    contact_id=contact.id, is_private=visibility == "private",
                                    channel_meta={"is_group": visibility == "group"})
        db.add(contact)
        await db.flush()
        db.add_all([conversation, BillingCustomer(contact_id=contact.id, workspace_id=workspace, mode=mode,
                                                provider_id=f"cus_{key}")])
        await db.flush()
        invoice = CustomerInvoice(id=uuid4(), workspace_id=workspace, contact_id=contact.id, mode=mode,
                                  provider_id=f"pay_{key}", status=status, method="BOLETO", due_on=DUE,
                                  amount_cents=999_999, paid_on=paid_on, paid_at=paid_at, paid_amount_cents=amount)
        db.add(invoice)
        await db.flush()
        if cadence:
            db.add(InvoiceCadence(invoice_id=invoice.id, workspace_id=workspace, conversation_id=conversation.id,
                                  recipient="5511000000000", template={}, days=[-3, 0, 1], revision=uuid4()))
            await db.flush()
        return invoice, conversation

    async def notice(self, db, invoice, conversation, stage, confirmed, *, delivery="sent", state="confirmed"):
        from app.models import Message, SenderType
        from app.models.customer_billing import InvoiceNotice

        notice_id = uuid4()
        message = Message(id=uuid4(), workspace_id=invoice.workspace_id, conversation_id=conversation.id,
                          sender_type=SenderType.bot, sender_id=self.user, content="Private reminder",
                          metadata_={"delivery_status": delivery, "shared_whatsapp": {
                              "state": state, "automated": True, "invoice_notice_id": str(notice_id),
                              "confirmed_at": int(confirmed.timestamp()) if confirmed else None,
                          }})
        db.add(message)
        await db.flush()
        db.add(InvoiceNotice(id=notice_id, workspace_id=invoice.workspace_id, invoice_id=invoice.id,
                             revision=uuid4(), scheduled_on=DUE + timedelta(days=stage), due_on=DUE,
                             message_id=message.id))

    async def report(self, user=None, workspace=None):
        path = f"/api/v1/workspaces/{workspace or self.org}/customer-billing/cadence-payment-report"
        with patch("app.api.v1.customer_billing.asaas_query", side_effect=AssertionError("Report must be offline")):
            return await self.client.get(path, headers=self.auth(user))

    async def test_exact_report_orders_confirmations_and_keeps_ambiguous_payments_unknown(self):
        async with self.AsyncSessionLocal.begin() as db:
            await self.connect(db, self.org)
            invoice, thread = await self.add_invoice(db, "exact", amount=12345)
            # Confirmation order differs from scheduling order. The invoice due date also changed.
            invoice.due_on += timedelta(days=5)
            await self.notice(db, invoice, thread, -3, PAID - timedelta(hours=2))
            await self.notice(db, invoice, thread, -2, PAID - timedelta(hours=3))
            await self.notice(db, invoice, thread, 0, PAID - timedelta(minutes=1), delivery="failed")
            await self.notice(db, invoice, thread, 1, PAID + timedelta(minutes=1))
            await self.notice(db, invoice, thread, 2, None, delivery="queued", state="queued")

            invoice, thread = await self.add_invoice(db, "date_only", paid_at=None, amount=23456)
            await self.notice(db, invoice, thread, 0, PAID - timedelta(days=1))
            invoice, thread = await self.add_invoice(db, "same_day", paid_at=None, amount=300)
            await self.notice(db, invoice, thread, -3, PAID - timedelta(days=1))
            await self.notice(db, invoice, thread, 0, PAID - timedelta(hours=1))
            invoice, thread = await self.add_invoice(db, "same_second", amount=400)
            await self.notice(db, invoice, thread, 0, PAID)
            invoice, thread = await self.add_invoice(db, "unobserved", amount=500)
            await self.notice(db, invoice, thread, 0, None)
            invoice, thread = await self.add_invoice(db, "tie", amount=600)
            for stage in (-3, 0):
                await self.notice(db, invoice, thread, stage, PAID - timedelta(hours=1))
            await self.add_invoice(db, "legacy", paid_on=None, paid_at=None, amount=None)
            await self.add_invoice(db, "no_cadence", cadence=False, amount=700)
            await self.add_invoice(db, "refunded", status="REFUNDED")
            await self.add_invoice(db, "unpaid", status="PENDING")
        response = await self.report()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json(), {"mode": "sandbox", "stages": [
            {"stage_days": -3, "payment_count": 1, "verified_amount_count": 1, "paid_amount_cents": "12345"},
            {"stage_days": 0, "payment_count": 1, "verified_amount_count": 1, "paid_amount_cents": "23456"},
            {"stage_days": None, "payment_count": 6, "verified_amount_count": 5, "paid_amount_cents": "2500"},
        ]})

    async def test_scopes_workspace_mode_finance_role_and_private_cadence_conversation(self):
        from app.models import Conversation, User, UserWorkspaceMembership, WorkspaceRole

        agent = uuid4()
        async with self.AsyncSessionLocal.begin() as db:
            await self.connect(db, self.org)
            await self.connect(db, self.other)
            db.add(User(id=agent, name="Fixture agent", email=f"{agent}@example.invalid", password_hash="test-only"))
            await db.flush()
            db.add(UserWorkspaceMembership(user_id=agent, workspace_id=self.org, role=WorkspaceRole.agent))
            await self.add_invoice(db, "wrong_workspace", workspace=self.other)
            await self.add_invoice(db, "wrong_mode", mode="production")
            await self.add_invoice(db, "group", visibility="group")
            invoice, thread = await self.add_invoice(db, "private", visibility="private")
            # Another visible conversation for the contact must not expose its private cadence.
            db.add(Conversation(workspace_id=self.org, contact_id=invoice.contact_id, channel_account_id=self.account))
        self.assertEqual((await self.report()).json(), {"mode": "sandbox", "stages": []})
        for user, workspace in ((agent, self.org), (self.outsider, self.org), (self.user, self.other)):
            self.assertEqual((await self.report(user, workspace)).status_code, 403)
        async with self.AsyncSessionLocal.begin() as db:
            private_thread = await db.get(Conversation, thread.id)
            private_thread.assignee_id = self.user
        self.assertEqual((await self.report()).json()["stages"], [
            {"stage_days": None, "payment_count": 1, "verified_amount_count": 1, "paid_amount_cents": "1000"},
        ])

    async def test_webhook_replay_conflict_and_api_reconciliation_use_asaas_facts(self):
        async with self.AsyncSessionLocal.begin() as db:
            await self.connect(db, self.org)
            invoice, thread = await self.add_invoice(db, "event", status="PENDING", paid_on=None, paid_at=None, amount=None)
            await self.notice(db, invoice, thread, -3, PAID - timedelta(days=1))
        base = f"/api/v1/workspaces/{self.org}/customer-billing"
        webhook = f"/api/v1/public/asaas/{self.org}/sandbox"
        header = {"asaas-access-token": "synthetic-webhook"}
        payment = {"id": "pay_event", "customer": "cus_event", "value": 15.19, "netValue": 12.00,
                   "originalValue": 14.00, "clientPaymentDate": DUE.isoformat(), "paymentDate": "2026-12-12",
                   "billingType": "BOLETO", "dueDate": DUE.isoformat()}
        event = {"id": "evt_fixture&1234", "event": "PAYMENT_CONFIRMED", "dateCreated": "2026-12-12 12:00:00",
                 "payment": {**payment, "status": "CONFIRMED"}}
        self.assertEqual((await self.client.post(webhook, json=event)).status_code, 403)
        for value in (15.19, 99.99):
            event["payment"]["value"] = value
            self.assertEqual((await self.client.post(webhook, json=event, headers=header)).status_code, 200)
        self.assertEqual((await self.report()).json()["stages"], [
            {"stage_days": -3, "payment_count": 1, "verified_amount_count": 1, "paid_amount_cents": "1519"},
        ])
        settled = {"id": "evt_fixture&5678", "event": "PAYMENT_RECEIVED",
                   "payment": {**payment, "status": "RECEIVED", "clientPaymentDate": "2026-12-11"}}
        self.assertEqual((await self.client.post(webhook, json=settled, headers=header)).status_code, 200)
        self.assertIsNone((await self.report()).json()["stages"][0]["stage_days"])

        async def lookup(connection, path):
            self.assertEqual(connection.mode, "sandbox")
            if path == "/customers/cus_event":
                return {"id": "cus_event", "cpfCnpj": "12345678909"}
            self.assertEqual(path, "/payments/pay_event")
            return {**payment, "status": "RECEIVED", "value": "16.02"}

        with patch("app.services.invoice_cadence.asaas_query", side_effect=lookup):
            response = await self.client.post(base + "/reconcile", headers=self.auth())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"][0]["outcome"], "updated")
        self.assertEqual((await self.report()).json()["stages"], [
            {"stage_days": -3, "payment_count": 1, "verified_amount_count": 1, "paid_amount_cents": "1602"},
        ])
        refunded = {"id": "evt_refunded&1", "event": "PAYMENT_REFUNDED", "payment": {"id": "pay_event", "customer": "cus_event"}}
        self.assertEqual((await self.client.post(webhook, json=refunded, headers=header)).status_code, 200)
        self.assertEqual((await self.report()).json()["stages"], [])
