import hashlib
import hmac
import json
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx

from services.whatsapp_router.service import create_app
from services.whatsapp_router.settings import Settings
from services.whatsapp_router.store import Store


FIXTURE = {
    "apps": {"pilot": {"id": "11", "secret": "meta-fixture", "verify_token": "challenge-fixture"}},
    "products": {
        "guto": {"token": "local-guto", "delivery_url": "https://guto.invalid/deliver", "delivery_token": "relay-guto"},
        "crm": {"token": "local-crm", "delivery_url": "https://crm.invalid/deliver", "delivery_token": "relay-crm"},
    },
    "numbers": [{
        "app": "pilot", "waba_id": "21", "phone_number_id": "31", "access_token": "graph-fixture",
        "automation_product": "guto",
        "bindings": [
            {"product": "guto", "workspace_id": "guto-office", "connection_id": "guto-number", "can_send": True},
            {"product": "crm", "workspace_id": "crm-office", "connection_id": "crm-number", "can_send": True},
        ],
    }],
}


def relay_event(*, messages=None, statuses=None, phone="31", waba="21", field="messages"):
    value = {"metadata": {"phone_number_id": phone}}
    if messages is not None:
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return {"id": waba, "changes": [{"field": field, "value": value}]}


class RouterServiceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = "sqlite:///" + temp.name.replace("\\", "/") + "/router.db"
        self.settings = Settings.model_validate(FIXTURE)
        self.store = Store(self.database)
        self.addCleanup(self.store.close)
        self.time = 2000
        self.posts = []
        self.provider_requests = []
        self.blocked = set()
        self.timeout_graph = False
        self.http = httpx.MockTransport(self.transport)
        self.app = create_app(self.settings, self.store, self.http, now=lambda: self.time, run_worker=False)
        self.api = TestClient(self.app)
        self.addCleanup(self.api.close)

    def transport(self, request):
        if request.method == "GET" and request.url.path.endswith("/21/message_templates"):
            self.assertEqual(request.headers["Authorization"], "Bearer graph-fixture")
            self.assertEqual(request.url.params.get("name"), "lembrete")
            return httpx.Response(200, json={"data": [
                {"id": "123", "name": "lembrete", "status": "APPROVED"},
                {"id": "456", "name": "lembrete", "status": "PAUSED"},
            ]})
        body = json.loads(request.content)
        if request.url.host == "graph.facebook.com":
            self.assertEqual(request.headers["Authorization"], "Bearer graph-fixture")
            self.assertTrue(request.url.path.endswith("/31/messages"))
            self.provider_requests.append(body)
            if self.timeout_graph:
                raise httpx.ReadTimeout("fixture", request=request)
            return httpx.Response(200, json={"messages": [{"id": f"wamid.out-{len(self.provider_requests)}"}]})
        product = request.url.host.split(".")[0]
        self.assertEqual(request.headers["Authorization"], f"Bearer relay-{product}")
        if product in self.blocked:
            return httpx.Response(503)
        self.posts.append((product, body))
        return httpx.Response(200)

    def send(self, product, request_id="req-1", text="olá", workspace=None, automated=False, origin_only=False):
        return self.api.post("/internal/v1/send", headers={"Authorization": f"Bearer local-{product}"}, json={
            "workspace_id": workspace or f"{product}-office", "connection_id": f"{product}-number",
            "request_id": request_id, "automated": automated, "origin_only": origin_only,
            "payload": {"messaging_product": "whatsapp", "type": "text", "to": "5511000000000", "text": {"body": text}},
        })

    def test_template_catalog_is_scoped_to_approved_waba_templates(self):
        service = {"Authorization": "Bearer local-crm"}
        query = {"name": "lembrete", "connection_id": "crm-number", "workspace_id": "guto-office"}
        self.assertEqual(self.api.post("/internal/v1/templates", json=query, headers=service).status_code, 403)
        response = self.api.post("/internal/v1/templates", json={**query, "workspace_id": "crm-office"}, headers=service)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["id"] for item in response.json()["items"]], ["123"])

    def webhook(self, *entries, valid=True):
        body = json.dumps({"object": "whatsapp_business_account", "entry": entries}).encode()
        signature = "sha256=" + hmac.new(b"meta-fixture", body, hashlib.sha256).hexdigest()
        return self.api.post("/webhooks/meta/pilot", content=body, headers={
            "X-Hub-Signature-256": signature if valid else "wrong",
        })

    def pump(self, app=None):
        import asyncio
        asyncio.run((app or self.app).state.service.tick())

    def test_challenge_signature_and_exact_account_routing(self):
        verified = self.api.get("/webhooks/meta/pilot", params={
            "hub.mode": "subscribe", "hub.challenge": "challenge", "hub.verify_token": "challenge-fixture",
        })
        self.assertEqual(verified.text, "challenge")
        item = {"id": "wamid.in", "from": "fixture", "text": {"body": "Olá"}}
        valid = relay_event(messages=[item])
        self.assertEqual(self.webhook(valid, valid=False).status_code, 401)
        self.assertEqual(self.webhook(valid, relay_event(waba="wrong", messages=[item])).status_code, 200)
        self.assertEqual(self.webhook(valid).status_code, 200)
        self.pump()
        self.assertCountEqual([d for d, _ in self.posts], ["guto", "crm"])
        self.assertEqual({body["workspace_id"] for _, body in self.posts}, {"guto-office", "crm-office"})
        self.assertTrue(all(body["payload"]["entry"] == [valid] for _, body in self.posts))

    def test_crm_failure_does_not_block_guto_and_retries_survive_restart(self):
        self.blocked.add("crm")
        self.webhook(relay_event(messages=[{"id": "incoming"}]))
        self.pump()
        self.assertEqual([d for d, _ in self.posts], ["guto"])
        self.store.close()
        reopened = Store(self.database)
        self.addCleanup(reopened.close)
        self.time += 60
        self.blocked.clear()
        other = create_app(self.settings, reopened, self.http, now=lambda: self.time, run_worker=False)
        self.pump(other)
        self.assertCountEqual([d for d, _ in self.posts], ["guto", "crm"])

    def test_both_send_and_share_only_provider_confirmed_sends(self):
        self.assertEqual(self.send("guto").status_code, 200)
        self.assertEqual(self.send("crm").status_code, 200)
        self.assertEqual(self.send("crm").json()["messages"][0]["id"], "wamid.out-2")
        self.assertEqual(self.send("crm", text="different content").status_code, 409)
        self.assertEqual(len(self.provider_requests), 2)
        self.pump()
        self.assertCountEqual([(p, b["payload"]["origin_product"]) for p, b in self.posts],
                              [("crm", "guto"), ("guto", "crm"), ("crm", "crm")])

    def test_workspace_and_automatic_owner_are_enforced(self):
        self.assertEqual(self.send("crm", workspace="other").status_code, 403)
        self.assertEqual(self.send("crm", automated=True).status_code, 403)
        self.assertEqual(self.send("guto", automated=True).status_code, 200)
        self.assertEqual(len(self.provider_requests), 1)

    def test_crm_customer_link_is_not_mirrored_to_second_product(self):
        settings = Settings.model_validate({**FIXTURE, "numbers": [
            {**FIXTURE["numbers"][0], "automation_product": "crm"},
        ]})
        with TestClient(create_app(settings, self.store, self.http, now=lambda: self.time, run_worker=False)) as client:
            self.api = client
            self.assertEqual(self.send("crm", origin_only=True).status_code, 403)
            self.assertEqual(self.send("crm", automated=True, origin_only=True).status_code, 200)
            self.assertEqual(self.send("crm", automated=True, origin_only=True).status_code, 200)
            self.assertEqual(self.send("crm", automated=True, origin_only=False).status_code, 409)
            self.pump(client.app)
        self.assertEqual(len(self.provider_requests), 1)
        self.assertNotIn("_origin_only", self.provider_requests[0])
        self.assertEqual([(product, delivery["kind"]) for product, delivery in self.posts], [("crm", "outbound")])

    def test_self_service_does_not_displace_existing_callback(self):
        settings = Settings.model_validate({**FIXTURE, "public_base_url": "https://router.invalid"})

        def graph(request):
            self.assertEqual(request.method, "GET")
            self.assertTrue(request.url.path.endswith("/33"))
            return httpx.Response(200, json={"id": "33", "webhook_configuration": {
                "whatsapp_business_account": "https://guto.invalid/existing-integration",
            }})

        app = create_app(settings, self.store, httpx.MockTransport(graph), run_worker=False)
        with TestClient(app) as client:
            args = {"app_id": "11", "phone_number_id": "33", "waba_id": "22", "access_token": "code-token",
                    "workspace_id": str(uuid4()), "connection_id": str(uuid4())}
            route = "/internal/v1/crm-bindings"
            self.assertEqual(client.post(route, json=args, headers={"Authorization": "Bearer local-guto"}).status_code, 403)
            self.assertEqual(client.post(route, json=args, headers={"Authorization": "Bearer local-crm"}).status_code, 409)
        with self.store.transaction() as db:
            self.assertIsNone(self.store.get_crm_binding(db, "11", "33"))

    def test_agencia_onboarding_persists_and_routes_to_the_central_only(self):
        central = {"token": "local-agencia", "delivery_url": "https://agencia.invalid/deliver", "delivery_token": "relay-agencia"}
        settings = Settings.model_validate({**FIXTURE, "public_base_url": "https://router.invalid",
                                            "products": {**FIXTURE["products"], "agencia": central}})
        callback = "https://router.invalid/webhooks/meta/pilot"
        phone_callback = None

        def graph(request):
            nonlocal phone_callback
            if request.url.host != "graph.facebook.com":
                return self.transport(request)
            self.assertEqual(request.headers["Authorization"], "Bearer code-token")
            if request.url.path.endswith("/22/subscribed_apps"):
                return httpx.Response(200, json={"data": [{"whatsapp_business_api_data": {"id": "11"}}]})
            self.assertTrue(request.url.path.endswith("/33"))
            if request.method == "POST":
                phone_callback = json.loads(request.content)["webhook_configuration"]["override_callback_uri"]
                return httpx.Response(200, json={"success": True})
            return httpx.Response(200, json={"id": "33", "webhook_configuration": {"phone_number": phone_callback}})

        with TestClient(create_app(settings, self.store, httpx.MockTransport(graph), run_worker=False, now=lambda: self.time)) as client:
            self.api = client
            data = {"app_id": "11", "phone_number_id": "33", "waba_id": "22", "access_token": "code-token",
                    "workspace_id": "central", "connection_id": "arthur"}
            route = "/internal/v1/agencia-bindings"
            auth = {"Authorization": "Bearer local-agencia"}
            self.assertEqual(client.post(route, json=data, headers={"Authorization": "Bearer local-crm"}).status_code, 403)
            message = relay_event(waba="22", phone="33", messages=[{"id": "wamid.central", "type": "text"}])
            self.assertEqual(self.webhook(message).json(), {"accepted": 0, "unrouted": 1})
            self.assertEqual(client.post(route, json=data, headers=auth).json(), {"active": True})
            self.assertEqual(phone_callback, callback)
            self.assertEqual(client.post(route, json=data, headers=auth).json(), {"active": True})
            self.assertEqual(self.webhook(message).json(), {"accepted": 1, "unrouted": 0})
            self.pump(client.app)
            self.assertEqual([(product, envelope["connection_id"]) for product, envelope in self.posts], [("agencia", "arthur")])

    def test_uncertain_send_is_not_repeated_and_signed_status_can_recover_it(self):
        self.timeout_graph = True
        self.assertEqual(self.send("crm").status_code, 503)
        self.assertEqual(self.send("crm").status_code, 503)
        self.assertEqual(len(self.provider_requests), 1)
        self.pump()
        self.assertEqual(self.posts, [])
        opaque = self.provider_requests[0]["biz_opaque_callback_data"]
        status = {"id": "wamid.confirmed", "status": "sent", "biz_opaque_callback_data": opaque}
        self.webhook(relay_event(statuses=[status], waba="wrong"))
        self.assertEqual(self.send("crm").status_code, 503)
        self.webhook(relay_event(statuses=[status]))
        self.assertEqual(self.send("crm").json()["messages"][0]["id"], "wamid.confirmed")
        self.pump()
        self.assertEqual(self.posts[0][1]["kind"], "outbound")
        self.assertEqual(len(self.provider_requests), 1)
