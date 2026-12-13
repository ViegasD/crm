"""Verify the invoice status node with a routed WhatsApp in disposable PostgreSQL."""

from datetime import date, datetime, timezone
import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

import test_whatsapp_crm_integration as integration


@unittest.skipUnless(os.getenv("RUN_CRM_FLOW_PAYMENT_PG") == "1", "requires disposable PostgreSQL")
class PaymentFlowTest(unittest.IsolatedAsyncioTestCase):
    setUpClass = classmethod(integration.CRMIntegrationTest.setUpClass.__func__)
    envelope = integration.CRMIntegrationTest.envelope
    webhook = integration.CRMIntegrationTest.webhook
    relay = integration.CRMIntegrationTest.relay

    async def asyncSetUp(self):
        await integration.CRMIntegrationTest.asyncSetUp(self)
        from sqlalchemy import select
        from app.core.encryption import encrypt_payload
        from app.core.security import create_access_token
        from app.models import Contact, Conversation
        from app.models.customer_billing import BillingCustomer, CustomerBillingConnection, CustomerInvoice

        self.root = f"/api/v1/workspaces/{self.org}"
        self.admin = {"Authorization": f"Bearer {create_access_token(str(self.user))}"}
        self.other_headers = {"Authorization": f"Bearer {create_access_token(str(self.outsider))}"}
        self.provider_status = "PENDING"
        self.customer_matches = True
        self.provider_deleted = False
        self.provider = AsyncMock(side_effect=self.asaas)
        provider_patch = patch("app.services.invoice_cadence.asaas_query", self.provider)
        provider_patch.start()
        self.addCleanup(provider_patch.stop)
        self.peer = "5511000000000"
        await self.inbound("initial", "Olá", automation=False)
        self.invoice, self.other_invoice, self.second_invoice = uuid4(), uuid4(), uuid4()
        async with self.AsyncSessionLocal.begin() as db:
            source = await db.scalar(select(Conversation).where(Conversation.workspace_id == self.org))
            self.thread, self.contact = source.id, source.contact_id
            contact = await db.get(Contact, self.contact)
            contact.document = "12345678909"
            other_contact = Contact(workspace_id=self.org, name="Outro contato", document="01234567890")
            db.add(other_contact)
            db.add(CustomerBillingConnection(workspace_id=self.org, mode="production",
                                              encrypted_credential=encrypt_payload({"token": "synthetic-key"})))
            await db.flush()
            db.add_all([
                BillingCustomer(contact_id=contact.id, workspace_id=self.org, mode="production", provider_id="cus_fixture"),
                BillingCustomer(contact_id=other_contact.id, workspace_id=self.org, mode="production", provider_id="cus_other"),
            ])
            await db.flush()
            db.add_all([
                CustomerInvoice(id=key, workspace_id=self.org, contact_id=owner, mode="production",
                                provider_id=provider_id, status="PENDING", method="PIX", amount_cents=8123,
                                due_on=date(2026, 12, 18))
                for key, owner, provider_id in (
                    (self.invoice, self.contact, "pay_fixture"), (self.second_invoice, self.contact, "pay_second"),
                    (self.other_invoice, other_contact.id, "pay_other"),
                )
            ])
        self.permission = f"{self.root}/conversations/{self.thread}/customer-billing/flow-payment"
        self.case = f"{self.root}/conversations/{self.thread}/customer-billing"
        self.dispatched = []

    async def asaas(self, connection, path):
        self.assertEqual(connection.workspace_id, self.org)
        if path == "/customers/cus_fixture":
            return {"id": "cus_fixture", "cpfCnpj": "12345678909" if self.customer_matches else "11100099988"}
        self.assertIn(path, {"/payments/pay_fixture", "/payments/pay_second"})
        return {"id": path.rsplit("/", 1)[-1], "customer": "cus_fixture", "status": self.provider_status,
                "billingType": "PIX", "value": "81.23", "dueDate": "2026-12-18", "deleted": self.provider_deleted}

    async def inbound(self, key, text, *, automation=True, peer=None):
        body = self.webhook(messages=[{
            "type": "text", "id": f"wamid.payment.{key}", "from": peer or self.peer,
            "timestamp": str(int(datetime.now(timezone.utc).timestamp())), "text": {"body": text},
        }])
        result = await self.relay({**body, "automation_allowed": automation})
        self.assertEqual(result.status_code, 200, result.text)

    async def grant(self, invoice=None, *, confirmed=True, headers=None):
        return await self.client.put(self.permission, headers=headers or self.admin, json={
            "invoice_id": str(invoice or self.invoice), "permission_confirmed": confirmed,
        })

    async def publish(self):
        graph = {
            "version": 1,
            "nodes": [
                {"id": key, "type": kind, "parameters": parameters, "position": {}}
                for key, kind, parameters in (
                    ("start", "trigger", {"keyword": "consulta"}),
                    ("intent", "condition", {"text": "pagamento", "operator": "contains"}),
                    ("check", "context_check", {"field": "invoice_paid"}),
                    ("paid", "message", {"text": "Pagamento confirmado."}),
                    ("open", "message", {"text": "Cobrança em aberto."}),
                    ("indeterminate", "message", {"text": "Consulte a equipe de atendimento."}),
                    ("other", "message", {"text": "Informações gerais."}),
                    ("finish", "end", {}),
                )
            ],
            "edges": [
                {"id": str(n), "source": source, "target": target, "source_handle": branch}
                for n, (source, branch, target) in enumerate((
                    ("start", "default", "intent"), ("intent", "yes", "check"), ("intent", "no", "other"),
                    ("check", "yes", "paid"), ("check", "no", "open"), ("check", "unknown", "indeterminate"),
                    *((item, "default", "finish") for item in ("paid", "open", "indeterminate", "other")),
                ))
            ],
        }
        created = await self.client.post(f"{self.root}/flows", headers=self.admin, json={
            "name": "Pagamento", "channel_account_id": str(self.account), "trigger_type": "keyword_match", "graph": graph,
        })
        self.assertEqual(created.status_code, 201, created.text)
        path = f"{self.root}/flows/{created.json()['id']}"
        active = await self.client.post(path + "/activate", headers=self.admin)
        self.assertEqual(active.status_code, 200, active.text)
        return path

    async def send(self):
        from app.services.shared_whatsapp import send_pending_once

        def send(request):
            body = json.loads(request.content)
            self.dispatched.append(body)
            return httpx.Response(200, json={"messages": [{"id": f"wamid.payment.out.{self.org}.{len(self.dispatched)}"}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            await send_pending_once(client)

    def bodies(self):
        return [item["payload"]["text"]["body"] for item in self.dispatched]

    async def test_only_reached_permitted_invoice_is_read_and_dispatched_origin_only(self):
        path = await self.publish()
        for choice, text in ((True, "Pagamento confirmado."), (False, "Cobrança em aberto."),
                             (None, "Consulte a equipe de atendimento.")):
            preview = await self.client.post(path + "/preview", headers=self.admin, json={
                "message": "consulta de pagamento", "context": {"invoice_paid": choice},
            })
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertIn(text, [step.get("text") for step in preview.json()["steps"]])
        self.provider.assert_not_called()
        self.assertEqual((await self.grant(confirmed=False)).status_code, 422)
        self.assertEqual((await self.grant(self.other_invoice)).status_code, 404)
        self.assertEqual((await self.grant(headers=self.other_headers)).status_code, 403)
        await self.inbound("none", "consulta de pagamento")
        await self.send()
        self.assertEqual(self.bodies(), ["Consulte a equipe de atendimento."])
        self.provider.assert_not_called()
        result = await self.grant()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        reloaded = await self.client.get(self.case, headers=self.admin)
        self.assertEqual(reloaded.json()["flow_payment_invoice_id"], str(self.invoice))

        await self.inbound("other", "consulta geral")
        await self.send()
        self.assertEqual(self.bodies()[-1], "Informações gerais.")
        self.provider.assert_not_called()

        self.provider_status = "RECEIVED"
        await self.inbound("paid", "consulta de pagamento")
        await self.inbound("paid", "consulta de pagamento")
        await self.send()
        await self.send()
        self.assertEqual(self.bodies().count("Pagamento confirmado."), 1)
        payment = self.dispatched[-1]
        self.assertIs(payment["origin_only"], True)
        self.assertEqual(payment["payload"]["to"], self.peer)
        self.assertEqual([call.args[1] for call in self.provider.await_args_list],
                         ["/customers/cus_fixture", "/payments/pay_fixture"] * 2)

    async def test_changed_status_before_dispatch_cancels_stale_answer_and_records_reason(self):
        path = await self.publish()
        self.assertEqual((await self.grant()).status_code, 200)
        await self.inbound("unpaid", "consulta de pagamento")
        self.provider_status = "RECEIVED"
        await self.send()
        self.assertEqual(self.bodies(), [])
        execution = (await self.client.get(path + "/executions", headers=self.admin)).json()[0]
        self.assertEqual(execution["status"], "error")
        self.assertIn("autorização da cobrança", execution["error_message"])
        self.assertEqual(self.provider.await_count, 4)

    async def test_replacing_grant_is_not_permission_to_send_previously_prepared_answer(self):
        await self.publish()
        self.assertEqual((await self.grant()).status_code, 200)
        await self.inbound("old", "consulta de pagamento")
        self.assertEqual((await self.grant(self.second_invoice)).status_code, 200)
        await self.send()
        self.assertEqual(self.bodies(), [])
        self.assertEqual([call.args[1] for call in self.provider.await_args_list],
                         ["/customers/cus_fixture", "/payments/pay_fixture"])

    async def test_invalid_asaas_identity_deleted_charge_and_withdrawal_keep_unknown(self):
        await self.publish()
        self.assertEqual((await self.grant()).status_code, 200)

        self.customer_matches = False
        await self.inbound("mismatch", "consulta de pagamento")
        await self.send()
        self.assertEqual(self.provider.await_count, 1)
        self.assertEqual(self.bodies(), ["Consulte a equipe de atendimento."])

        self.customer_matches, self.provider_deleted = True, True
        await self.inbound("deleted", "consulta de pagamento")
        await self.send()
        self.assertEqual(self.provider.await_count, 3)
        self.assertEqual(self.bodies()[-1], "Consulte a equipe de atendimento.")

        withdrawn = await self.client.patch(f"{self.root}/privacy/subjects/{self.contact}", headers=self.admin,
                                            json={"consent": "withdrawn"})
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        self.assertEqual((await self.grant()).status_code, 409)
        self.assertIsNone((await self.client.get(self.case, headers=self.admin)).json()["flow_payment_invoice_id"])
        await self.inbound("opted-out", "consulta de pagamento")
        await self.send()
        self.assertEqual(self.provider.await_count, 3)
        self.assertEqual(self.bodies()[-1], "Consulte a equipe de atendimento.")
