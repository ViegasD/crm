"""Standalone WhatsApp ingress, authenticated send broker and delivery worker."""

import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import hmac
import json
import logging
from time import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
import httpx
from pydantic import Field, ValidationError, field_validator

from .settings import Config, Identifier, Settings, matches
from .store import Store


log = logging.getLogger(__name__)
WEBHOOK_LIMIT = 4 * 1024 * 1024
SEND_LIMIT = 128 * 1024
GUTO_FIELDS = {"history", "message_history", "smb_app_state_sync", "account_update"}
SHARED_FIELDS = {"messages", "smb_message_echoes"}
MESSAGE_TYPES = {"text", "image", "audio", "video", "document", "sticker", "template",
                 "location", "contacts", "interactive", "reaction"}


def stable_key(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def array(value, key):
    items = value.get(key)
    return items if isinstance(items, list) else []


async def raw_body(request, limit):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(413, "Payload too large")
    return bytes(data)


class SendRequest(Config):
    workspace_id: Identifier
    connection_id: Identifier
    request_id: Identifier
    payload: dict[str, Any] = Field(min_length=3)
    automated: bool = False

    @field_validator("payload")
    @classmethod
    def supported_message(cls, data):
        kind = data.get("type")
        recipient = data.get("to")
        if (
            data.get("messaging_product") != "whatsapp"
            or not isinstance(kind, str) or kind not in MESSAGE_TYPES
            or not isinstance(recipient, str) or not recipient or len(recipient) > 128
            or data.get("recipient_type", "individual") != "individual"
            or "status" in data or "biz_opaque_callback_data" in data
            or not isinstance(data.get(kind), list if kind == "contacts" else dict)
        ):
            raise ValueError("Expected a supported outbound Graph message")
        return data


class RouterService:
    def __init__(self, settings, store, transport, now):
        self.settings = settings
        self.store = store
        self.transport = transport
        self.now = now
        self.last_maintenance = 0

    def client(self, seconds):
        return httpx.AsyncClient(
            transport=self.transport, timeout=seconds, trust_env=False, follow_redirects=False,
        )

    def targets(self, app, waba, value, field):
        metadata = value.get("metadata")
        phone = metadata.get("phone_number_id") if isinstance(metadata, dict) else None
        if isinstance(phone, str):
            number = self.settings.by_channel(app, waba, phone)
            return (number,) if number else ()
        # Only account lifecycle events are account-scoped. History and messages
        # without a number cannot safely be assigned to a connected workspace.
        if field == "account_update":
            return tuple(n for n in self.settings.numbers if n.app == app and n.waba_id == waba)
        return ()

    def enqueue(self, db, number, binding, kind, payload, identity):
        app_id = self.settings.apps[number.app].id
        return self.store.enqueue(db, binding.product, {
            "id": stable_key(binding.product, binding.workspace_id, binding.connection_id, app_id,
                             number.waba_id, number.phone_number_id, kind, identity),
            "workspace_id": binding.workspace_id,
            "connection_id": binding.connection_id,
            "app_id": app_id,
            "waba_id": number.waba_id,
            "phone_number_id": number.phone_number_id,
            "kind": kind,
            "automation_allowed": binding.product == number.automation_product,
            "payload": payload,
        }, self.now())

    def confirm(self, db, row, number, message_id, response):
        if row["state"] not in {"submitting", "uncertain"}:
            return
        original = row["payload"]
        if not original:
            return
        self.store.finish_send(db, row["id"], "confirmed", 200, response, self.now())
        for binding in number.bindings:
            if binding.product == row["product"] == "guto":
                continue
            self.enqueue(db, number, binding, "outbound", {
                "message_id": message_id, "graph_payload": original, "origin_product": row["product"],
                "request_id": row["request_id"],
            }, message_id)

    def reconcile(self, db, number, value):
        for status in array(value, "statuses"):
            if not isinstance(status, dict) or status.get("status") not in {"sent", "delivered", "read", "failed"}:
                continue
            callback = status.get("biz_opaque_callback_data")
            message_id = status.get("id")
            if not isinstance(callback, str) or not isinstance(message_id, str) or not message_id:
                continue
            row = self.store.get_send(db, callback=callback)
            if row and row["channel"] == [self.settings.apps[number.app].id, number.waba_id, number.phone_number_id]:
                self.confirm(db, row, number, message_id, {"messages": [{"id": message_id}]})

    def receive(self, alias, body):
        if not isinstance(body, dict) or body.get("object") != "whatsapp_business_account" or not isinstance(body.get("entry"), list):
            raise HTTPException(400, "Unsupported webhook envelope")
        accepted = unrouted = 0
        with self.store.transaction() as db:
            for entry in body["entry"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                    unrouted += 1
                    continue
                for change in array(entry, "changes"):
                    if not isinstance(change, dict) or not isinstance(change.get("value"), dict):
                        unrouted += 1
                        continue
                    field = change.get("field")
                    if not isinstance(field, str) or field not in SHARED_FIELDS | GUTO_FIELDS:
                        continue
                    value = change["value"]
                    targets = self.targets(alias, entry["id"], value, field)
                    if not targets:
                        unrouted += 1
                    payload = {"object": body["object"], "entry": [{**entry, "changes": [change]}]}
                    for number in targets:
                        if field == "messages":
                            self.reconcile(db, number, value)
                        for binding in number.bindings:
                            if field in GUTO_FIELDS and binding.product != "guto":
                                continue
                            accepted += self.enqueue(db, number, binding, "webhook", payload, payload)
        return {"accepted": accepted, "unrouted": unrouted}

    def reply(self, row):
        if row["state"] in {"confirmed", "rejected"}:
            return JSONResponse(row["response"], status_code=row["http_status"])
        return JSONResponse({"detail": "Aguardando confirmação do WhatsApp"}, status_code=503)

    async def send(self, product, body):
        binding = self.settings.by_binding(product, body.workspace_id, body.connection_id)
        if not binding:
            raise HTTPException(403, "Number is not granted to this workspace")
        number, grant = binding
        if not grant.can_send or (body.automated and number.automation_product != product):
            raise HTTPException(403, "Send not granted")
        channel = [self.settings.apps[number.app].id, number.waba_id, number.phone_number_id]
        intent_id = stable_key(channel, product, grant.workspace_id, grant.connection_id, body.request_id)
        fingerprint = stable_key(body.payload, body.automated)
        created, row = self.store.reserve(
            id=intent_id, channel=channel, product=product, fingerprint=fingerprint,
            request_id=body.request_id, payload=body.payload, updated_at=self.now(),
        )
        if row["fingerprint"] != fingerprint:
            raise HTTPException(409, "Request ID was already used for different content")
        if not created:
            return self.reply(row)

        graph_url = f"https://graph.facebook.com/{self.settings.graph_version}/{number.phone_number_id}/messages"
        graph_body = {**body.payload, "biz_opaque_callback_data": row["callback"]}
        provider_response = None
        try:
            async with self.client(12) as client:
                provider_response = await client.post(
                    graph_url, json=graph_body,
                    headers={"Authorization": f"Bearer {number.access_token.get_secret_value()}"},
                )
            response = provider_response.json()
        except (httpx.HTTPError, ValueError):
            response = None
        with self.store.transaction() as db:
            current = self.store.get_send(db, id=intent_id)
            if current["state"] in {"submitting", "uncertain"}:
                items = array(response, "messages") if isinstance(response, dict) else []
                message_id = items[0].get("id") if items and isinstance(items[0], dict) else None
                if provider_response is not None and provider_response.is_success and isinstance(message_id, str) and message_id:
                    self.confirm(db, current, number, message_id, response)
                elif provider_response is not None and 400 <= provider_response.status_code < 500:
                    self.store.finish_send(db, intent_id, "rejected", 422, {
                        "detail": "Meta rejected the send", "provider_status": provider_response.status_code,
                    }, self.now())
                else:
                    self.store.finish_send(db, intent_id, "uncertain", None, None, self.now())
            current = self.store.get_send(db, id=intent_id)
        return self.reply(current)

    async def deliver(self, client, row):
        envelope = row["envelope"]
        product = row["product"]
        binding = self.settings.by_binding(product, envelope["workspace_id"], envelope["connection_id"])
        if not binding or (
            self.settings.apps[binding[0].app].id, binding[0].waba_id, binding[0].phone_number_id,
        ) != (envelope["app_id"], envelope["waba_id"], envelope["phone_number_id"]):
            self.store.finish_delivery(row, self.now(), None, state="revoked")
            return
        target = self.settings.products[product]
        try:
            response = await client.post(target.delivery_url, json=envelope, headers={
                "Authorization": f"Bearer {target.delivery_token.get_secret_value()}",
            })
            status = response.status_code
        except httpx.HTTPError:
            status = 503
        if 200 <= status < 300:
            self.store.finish_delivery(row, self.now(), status)
        else:
            self.store.finish_delivery(row, self.now(), status, retry=True)

    async def tick(self):
        now = self.now()
        if now - self.last_maintenance >= 300:
            self.store.maintenance(now)
            self.last_maintenance = now
        rows = self.store.claim(now)
        if not rows:
            return
        async with self.client(10) as client:
            # Preserve best-effort sequence for each destination and keep other products moving.
            async def deliver_product(product):
                for row in sorted(rows, key=lambda item: item["sequence"]):
                    if row["product"] == product:
                        await self.deliver(client, row)
            await asyncio.gather(*(deliver_product(product) for product in {row["product"] for row in rows}))

    async def work(self):
        while True:
            try:
                await self.tick()
            except Exception as error:
                log.error("Delivery worker tick failed (%s)", type(error).__name__)
            await asyncio.sleep(1)


def create_app(settings: Settings, store: Store, transport=None, *, now=time, run_worker=True):
    service = RouterService(settings, store, transport, now)

    @asynccontextmanager
    async def lifespan(_app):
        worker = asyncio.create_task(service.work()) if run_worker else None
        try:
            yield
        finally:
            if worker:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker

    app = FastAPI(title="WhatsApp Router", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.service = service

    def meta_app(alias):
        configured = settings.apps.get(alias)
        if not configured:
            raise HTTPException(404, "Webhook not configured")
        return configured

    def authenticate(authorization):
        for name, product in settings.products.items():
            if matches(authorization, product.token):
                return name
        raise HTTPException(401, "Service authentication failed")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/internal/v1/queue")
    def queue(authorization: str = Header(default="")):
        product = authenticate(authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else "")
        return store.counts(product)

    @app.get("/webhooks/meta/{alias}")
    def verify(alias: str, mode: str = Query(default="", alias="hub.mode"),
               token: str = Query(default="", alias="hub.verify_token"),
               challenge: str = Query(default="", alias="hub.challenge", max_length=2048)):
        configured = meta_app(alias)
        if mode != "subscribe" or not challenge or not matches(token, configured.verify_token):
            raise HTTPException(403, "Verification failed")
        return PlainTextResponse(challenge)

    @app.post("/webhooks/meta/{alias}")
    async def ingress(alias: str, request: Request, x_hub_signature_256: str = Header(default="")):
        configured = meta_app(alias)
        raw = await raw_body(request, WEBHOOK_LIMIT)
        digest = "sha256=" + hmac.new(configured.secret.get_secret_value().encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(x_hub_signature_256.encode(), digest.encode()):
            raise HTTPException(401, "Invalid signature")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "Invalid JSON") from None
        return service.receive(alias, payload)

    @app.post("/internal/v1/send")
    async def outbound(request: Request, authorization: str = Header(default="")):
        product = authenticate(authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else "")
        try:
            body = SendRequest.model_validate_json(await raw_body(request, SEND_LIMIT))
        except ValidationError:
            raise HTTPException(422, "Invalid send request") from None
        return await service.send(product, body)

    return app
