import hashlib
import hmac
import json
import unittest

from backend.app.channels.whatsapp.shared_routing import (
    Channel,
    Grant,
    ProviderConfirmation,
    Workspace,
    authorize_send,
    route_webhook,
    sent_deliveries,
)


APP = "test-app"
SECRET = b"fixture-only-not-a-real-key"
SHARED = Channel(APP, "waba-1", "number-1")
CRM_ONLY = Channel(APP, "waba-2", "number-2")
GUTO = Workspace("guto", "office-example")
CRM = Workspace("crm", "office-example")
OTHER = Workspace("crm", "other-company")
ROUTES = {
    SHARED: (Grant(GUTO, can_send=True), Grant(CRM, can_send=True)),
    CRM_ONLY: (Grant(OTHER, can_send=True),),
}


def change(channel, **data):
    return {
        "field": "messages",
        "value": {"metadata": {"phone_number_id": channel.phone_number_id}, **data},
    }


def message(message_id, text):
    return {"id": message_id, "from": "fixture-customer", "type": "text", "text": {"body": text}}


def batch(*entries):
    return json.dumps({"object": "whatsapp_business_account", "entry": entries}).encode()


def signature(raw):
    return "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()


class SharedRoutingTest(unittest.TestCase):
    def route(self, raw, *, app=APP):
        return route_webhook(app, raw, signature(raw), SECRET, ROUTES)

    def test_each_part_of_a_mixed_batch_goes_only_to_its_authorized_workspaces(self):
        raw = batch(
            {"id": SHARED.waba_id, "changes": [
                change(SHARED, messages=[message("wamid.in-1", "Hello")]),
                change(CRM_ONLY, messages=[message("wamid.wrong-waba", "Wrong account")]),
            ]},
            {"id": CRM_ONLY.waba_id, "changes": [
                change(CRM_ONLY, messages=[message("wamid.in-2", "Other company")]),
            ]},
        )
        result = self.route(raw)
        self.assertEqual(result.unrouted_changes, 1)
        self.assertEqual(
            {(item.message_id, item.destination) for item in result.deliveries},
            {("wamid.in-1", GUTO), ("wamid.in-1", CRM), ("wamid.in-2", OTHER)},
        )

    def test_routes_are_bound_to_the_meta_app(self):
        raw = batch({"id": SHARED.waba_id, "changes": [
            change(SHARED, messages=[message("wamid.in-1", "Hello")]),
        ]})
        result = self.route(raw, app="different-app")
        self.assertEqual(result.deliveries, ())
        self.assertEqual(result.unrouted_changes, 1)

    def test_repeated_events_have_stable_keys_per_destination(self):
        one = message("wamid.in-1", "Hello")
        pending = {"id": "wamid.sent-1", "status": "sent", "timestamp": "100"}
        read = {**pending, "status": "read", "timestamp": "102"}
        raw = batch({"id": SHARED.waba_id, "changes": [
            change(SHARED, messages=[one, one], statuses=[pending, read]),
        ]})
        first = self.route(raw).deliveries
        self.assertEqual(len(first), 6)
        self.assertEqual({item.payload.get("status") for item in first if item.kind == "status"}, {"sent", "read"})
        self.assertEqual(len({item.idempotency_key for item in first}), 6)
        self.assertEqual(self.route(raw).deliveries, first)

    def test_unsigned_modified_or_empty_secret_payload_is_rejected(self):
        raw = batch()
        for given_signature, secret in [("", SECRET), (signature(raw + b" "), SECRET), (signature(raw), b"")]:
            with self.subTest(signature=given_signature, has_secret=bool(secret)):
                with self.assertRaises(PermissionError):
                    route_webhook(APP, raw, given_signature, secret, ROUTES)

    def test_a_malformed_envelope_fails_even_if_signed(self):
        for raw in [b"[]", b'{"object":"whatsapp_business_account","entry":"bad"}']:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self.route(raw)

    def test_a_bad_item_does_not_discard_messages_to_other_workspaces(self):
        raw = batch(
            None,
            {"id": SHARED.waba_id, "changes": [
                change(SHARED, messages=[{"type": "text"}, message("wamid.in-1", "Hello")]),
            ]},
            {"id": CRM_ONLY.waba_id, "changes": [
                change(CRM_ONLY, messages=[message("wamid.in-2", "Other company")]),
            ]},
        )
        result = self.route(raw)
        self.assertEqual(result.malformed_items, 2)
        self.assertEqual(
            {(item.message_id, item.destination) for item in result.deliveries},
            {("wamid.in-1", GUTO), ("wamid.in-1", CRM), ("wamid.in-2", OTHER)},
        )

    def test_two_numbers_under_one_waba_have_independent_routes(self):
        number = Channel(APP, SHARED.waba_id, "other-number")
        raw = batch({"id": SHARED.waba_id, "changes": [
            change(SHARED, messages=[message("wamid.in-1", "Hello")]),
            change(number, messages=[message("wamid.in-2", "Other company")]),
        ]})
        result = route_webhook(APP, raw, signature(raw), SECRET, {**ROUTES, number: (Grant(OTHER),)})
        self.assertEqual(
            {(item.message_id, item.destination) for item in result.deliveries},
            {("wamid.in-1", GUTO), ("wamid.in-1", CRM), ("wamid.in-2", OTHER)},
        )

    def test_mutating_one_webhook_delivery_cannot_change_its_key_or_other_delivery(self):
        raw = batch({"id": SHARED.waba_id, "changes": [
            change(SHARED, statuses=[{"id": "wamid.out-1", "status": "read"}]),
        ]})
        first, second = self.route(raw).deliveries
        original_key = first.idempotency_key
        first.payload["status"] = "modified"
        self.assertEqual(first.idempotency_key, original_key)
        self.assertEqual(second.payload["status"], "read")

    def test_both_products_can_send_and_each_send_projects_to_both_inboxes(self):
        first = authorize_send(ROUTES, SHARED, GUTO, "request-1", "contact", "From GUTO")
        second = authorize_send(ROUTES, SHARED, CRM, "request-1", "contact", "From CRM")
        retry = authorize_send(ROUTES, SHARED, CRM, "request-1", "contact", "From CRM")
        self.assertEqual(second.idempotency_key, retry.idempotency_key)
        self.assertNotEqual(first.idempotency_key, second.idempotency_key)
        for intent, wamid in [(first, "wamid.out-guto"), (second, "wamid.out-crm")]:
            deliveries = sent_deliveries(ROUTES, intent, ProviderConfirmation(intent, wamid))
            self.assertEqual({item.destination for item in deliveries}, {GUTO, CRM})
            self.assertEqual({item.message_id for item in deliveries}, {wamid})
            self.assertEqual({item.payload["origin_product"] for item in deliveries}, {intent.origin.product})
            deliveries[0].payload["text"]["body"] = "modified"
            self.assertEqual(deliveries[1].payload["text"]["body"], intent.text)

    def test_send_confirmation_belongs_to_one_intent(self):
        first = authorize_send(ROUTES, SHARED, GUTO, "request-1", "contact", "From GUTO")
        second = authorize_send(ROUTES, SHARED, CRM, "request-1", "contact", "From CRM")
        with self.assertRaises(ValueError):
            sent_deliveries(ROUTES, second, ProviderConfirmation(first, "wamid.out-guto"))

    def test_read_only_and_other_workspace_cannot_send(self):
        routes = {SHARED: (Grant(GUTO, can_send=True), Grant(CRM, can_send=False))}
        for workspace in (CRM, OTHER):
            with self.subTest(workspace=workspace):
                with self.assertRaises(PermissionError):
                    authorize_send(routes, SHARED, workspace, "request-1", "contact", "No")

    def test_revoked_recipient_stops_receiving_send_confirmations(self):
        intent = authorize_send(ROUTES, SHARED, GUTO, "request-1", "contact", "Hello")
        routes = {SHARED: (Grant(GUTO, can_send=True),)}
        confirmed = ProviderConfirmation(intent, "wamid.out")
        self.assertEqual([item.destination for item in sent_deliveries(routes, intent, confirmed)], [GUTO])
