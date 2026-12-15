"""Standalone WhatsApp ingress, authenticated send broker and delivery worker."""

import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import hmac
import json
import logging
from time import time
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
import httpx
from pydantic import Field, SecretStr, ValidationError, field_validator

from .settings import Binding, Config, Identifier, MetaId, Route, Settings, matches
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


class AuthorizedConnection(Config):
    workspace_id: Identifier
    connection_id: Identifier
    access_token: SecretStr | None = None


class TemplateQuery(AuthorizedConnection):
    name: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,512}$")
    after: str | None = Field(default=None, min_length=1, max_length=512)


class SendRequest(AuthorizedConnection):
    request_id: Identifier
    payload: dict[str, Any] = Field(min_length=3)
    automated: bool = False
    origin_only: bool = False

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


class SignupBinding(Config):
    workspace_id: UUID
    connection_id: UUID
    app_id: MetaId
    waba_id: MetaId
    phone_number_id: MetaId
    access_token: SecretStr


class AgenciaSignupBinding(Config):
    workspace_id: Identifier
    connection_id: Identifier
    app_id: MetaId
    waba_id: MetaId
    phone_number_id: MetaId
    access_token: SecretStr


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

    def crm_route(self, db, app, waba, phone):
        if "crm" not in self.settings.products:
            return None
        row = self.store.get_crm_binding(db, self.settings.apps[app].id, phone)
        if not row or row["waba_id"] != waba:
            return None
        return self.crm_route_from_row(app, row)

    def agencia_route(self, db, app, waba, phone):
        if "agencia" not in self.settings.products:
            return None
        row = self.store.get_agencia_binding(db, self.settings.apps[app].id, phone)
        if not row or row["waba_id"] != waba:
            return None
        return Route(app=app, waba_id=waba, phone_number_id=phone, bindings=(Binding(
            product="agencia", workspace_id=row["workspace_id"], connection_id=row["connection_id"],
        ),))

    @staticmethod
    def crm_route_from_row(app, row):
        return Route(
            app=app, waba_id=row["waba_id"], phone_number_id=row["phone_number_id"], automation_product="crm",
            bindings=(Binding(product="crm", workspace_id=row["workspace_id"],
                              connection_id=row["connection_id"], can_send=True),),
        )

    def targets(self, db, app, waba, value, field):
        metadata = value.get("metadata")
        phone = metadata.get("phone_number_id") if isinstance(metadata, dict) else None
        if isinstance(phone, str):
            number = (self.settings.by_channel(app, waba, phone) or self.crm_route(db, app, waba, phone)
                      or self.agencia_route(db, app, waba, phone))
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
        private = original.get("_origin_only") is True
        if private:
            original = original["graph"]
        self.store.finish_send(db, row["id"], "confirmed", 200, response, self.now())
        for binding in number.bindings:
            if binding.product == row["product"] == "guto":
                continue
            if private and binding.product != row["product"]:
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
                    targets = self.targets(db, alias, entry["id"], value, field)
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

    async def provision_crm(self, body):
        alias = next((alias for alias, app in self.settings.apps.items() if app.id == body.app_id), None)
        if not alias or not self.settings.public_base_url:
            raise HTTPException(503, "Webhook do WhatsApp indisponível")
        if any(n.app == alias and n.phone_number_id == body.phone_number_id for n in self.settings.numbers):
            raise HTTPException(409, "Este número já tem um vínculo configurado. Revise o compartilhamento antes de conectar.")
        values = body.model_dump(mode="json", exclude={"access_token"})
        await self.provision_signup_webhook(alias, body, lambda: self.store.bind_crm_number(**values))

    async def provision_agencia(self, body):
        alias = next((name for name, app in self.settings.apps.items() if app.id == body.app_id), None)
        if not alias or not self.settings.public_base_url:
            raise HTTPException(503, "Webhook do WhatsApp indisponível")
        linked = self.settings.by_binding("agencia", body.workspace_id, body.connection_id)
        if linked:
            number, binding = linked
            if (number.app, number.waba_id, number.phone_number_id) != (alias, body.waba_id, body.phone_number_id) or binding.can_send:
                raise HTTPException(409, "O número não corresponde ao vínculo de leitura da Central")
            await self.provision_signup_webhook(alias, body)
            return
        if any(n.app == alias and n.phone_number_id == body.phone_number_id for n in self.settings.numbers):
            raise HTTPException(409, "O número já está vinculado ao roteador")
        with self.store.transaction() as db:
            if self.store.get_crm_binding(db, body.app_id, body.phone_number_id):
                raise HTTPException(409, "O número já está vinculado ao CRM")
        values = body.model_dump(mode="json", exclude={"access_token"})
        await self.provision_signup_webhook(alias, body, lambda: self.store.bind_agencia_number(**values))

    async def provision_signup_webhook(self, alias, body, reserve=None):
        callback = f"{self.settings.public_base_url.rstrip('/')}/webhooks/meta/{alias}"
        verify_token = self.settings.apps[alias].verify_token.get_secret_value()
        subscription_path = f"{body.waba_id}/subscribed_apps"
        graph_base = f"https://graph.facebook.com/{self.settings.graph_version}/"
        headers = {"Authorization": f"Bearer {body.access_token.get_secret_value()}"}

        try:
            async with self.client(8) as client:
                async def graph(method, path, **kwargs):
                    response = await client.request(method, graph_base + path, headers=headers, **kwargs)
                    response.raise_for_status()
                    result = response.json()
                    if not isinstance(result, dict):
                        raise ValueError
                    return result

                async def current_callback():
                    result = await graph("GET", body.phone_number_id, params={"fields": "webhook_configuration"})
                    routes = result["webhook_configuration"]
                    if result.get("id") != body.phone_number_id or not isinstance(routes, dict):
                        raise ValueError
                    return routes

                routes = await current_callback()
                if routes.get("phone_number") not in (None, "", callback) or (
                    not routes.get("phone_number") and routes.get("whatsapp_business_account") not in (None, "", callback)
                ):
                    raise HTTPException(409, "Este número já entrega mensagens a outra integração. Revise o vínculo existente.")
                subscriptions = (await graph("GET", subscription_path))["data"]
                if not isinstance(subscriptions, list):
                    raise ValueError
                subscribed = any(str(item["whatsapp_business_api_data"]["id"]) == body.app_id for item in subscriptions)
                if reserve and not reserve():
                    raise HTTPException(409, "Este número já está vinculado a outro canal do CRM.")
                if not subscribed and (await graph("POST", subscription_path, json={})).get("success") is not True:
                    raise ValueError
                if routes.get("phone_number") != callback:
                    updated = await graph("POST", body.phone_number_id, json={"webhook_configuration": {
                        "override_callback_uri": callback, "verify_token": verify_token,
                    }})
                    if updated.get("success") is not True or (await current_callback()).get("phone_number") != callback:
                        raise ValueError
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(502, "A Meta não confirmou a configuração do webhook. Tente conectar novamente.") from None

    def outgoing_connection(self, product, body):
        binding = self.settings.by_binding(product, body.workspace_id, body.connection_id)
        access_token = binding[0].access_token if binding else None
        if not binding and product == "crm" and body.access_token:
            with self.store.transaction() as db:
                row = self.store.find_crm_binding(db, body.workspace_id, body.connection_id)
            alias = next((key for key, app in self.settings.apps.items() if row and app.id == row["app_id"]), None)
            if alias and not self.settings.by_channel(alias, row["waba_id"], row["phone_number_id"]):
                route = self.crm_route_from_row(alias, row)
                binding = route, route.bindings[0]
                access_token = body.access_token
        if not binding:
            raise HTTPException(403, "Number is not granted to this workspace")
        number, grant = binding
        if not grant.can_send or access_token is None:
            raise HTTPException(403, "Send not granted")
        return number, grant, access_token

    async def list_templates(self, product, body):
        number, _, access_token = self.outgoing_connection(product, body)
        params = {"fields": "id,name,language,status,category,components,parameter_format", "limit": 50}
        if body.name:
            params["name"] = body.name
        if body.after:
            params["after"] = body.after
        try:
            async with self.client(10) as client:
                response = await client.get(
                    f"https://graph.facebook.com/{self.settings.graph_version}/{number.waba_id}/message_templates",
                    params=params, headers={"Authorization": f"Bearer {access_token.get_secret_value()}"},
                )
                response.raise_for_status()
                result = response.json()
                items = result["data"]
                if not isinstance(items, list):
                    raise ValueError
                paging = result.get("paging") or {}
                after = (paging.get("cursors") or {}).get("after") if paging.get("next") else None
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(502, "A Meta não retornou os modelos deste canal.") from None
        return {
            "items": [item for item in items if isinstance(item, dict) and item.get("status") == "APPROVED"],
            "after": after if isinstance(after, str) and len(after) <= 512 else None,
        }

    async def send(self, product, body):
        number, grant, access_token = self.outgoing_connection(product, body)
        if body.automated and number.automation_product != product:
            raise HTTPException(403, "Send not granted")
        if body.origin_only and (product != "crm" or not body.automated):
            raise HTTPException(403, "Private routing is unavailable for this send")
        channel = [self.settings.apps[number.app].id, number.waba_id, number.phone_number_id]
        intent_id = stable_key(channel, product, grant.workspace_id, grant.connection_id, body.request_id)
        stored_payload = {"_origin_only": True, "graph": body.payload} if body.origin_only else body.payload
        fingerprint = stable_key(stored_payload, body.automated)
        created, row = self.store.reserve(
            id=intent_id, channel=channel, product=product, fingerprint=fingerprint,
            request_id=body.request_id, payload=stored_payload, updated_at=self.now(),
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
                    headers={"Authorization": f"Bearer {access_token.get_secret_value()}"},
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
        if not binding and product == "agencia":
            with self.store.transaction() as db:
                app = next((alias for alias, meta in self.settings.apps.items() if meta.id == envelope["app_id"]), None)
                route = self.agencia_route(db, app, envelope["waba_id"], envelope["phone_number_id"]) if app else None
            if route and (route.bindings[0].workspace_id, route.bindings[0].connection_id) == (
                envelope["workspace_id"], envelope["connection_id"],
            ):
                binding = route, route.bindings[0]
        if not binding and product == "crm":
            with self.store.transaction() as db:
                app = next((alias for alias, meta in self.settings.apps.items() if meta.id == envelope["app_id"]), None)
                route = self.crm_route(db, app, envelope["waba_id"], envelope["phone_number_id"]) if app else None
            if route and (route.bindings[0].workspace_id, route.bindings[0].connection_id) == (
                envelope["workspace_id"], envelope["connection_id"],
            ):
                binding = route, route.bindings[0]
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
        elif status == 403:
            self.store.finish_delivery(row, self.now(), status, state="revoked")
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

    @app.post("/internal/v1/templates")
    async def templates(request: Request, authorization: str = Header(default="")):
        product = authenticate(authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else "")
        try:
            body = TemplateQuery.model_validate_json(await raw_body(request, 16 * 1024))
        except ValidationError:
            raise HTTPException(422, "Invalid template query") from None
        return await service.list_templates(product, body)

    @app.post("/internal/v1/crm-bindings")
    async def provision_crm(request: Request, authorization: str = Header(default="")):
        product = authenticate(authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else "")
        if product != "crm":
            raise HTTPException(403, "CRM service authorization required")
        try:
            body = SignupBinding.model_validate_json(await raw_body(request, 16 * 1024))
        except ValidationError:
            raise HTTPException(422, "Invalid CRM binding") from None
        await service.provision_crm(body)
        return {"active": True}

    @app.post("/internal/v1/agencia-bindings")
    async def provision_agencia(request: Request, authorization: str = Header(default="")):
        product = authenticate(authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else "")
        if product != "agencia":
            raise HTTPException(403, "Central service authorization required")
        try:
            body = AgenciaSignupBinding.model_validate_json(await raw_body(request, 16 * 1024))
        except ValidationError:
            raise HTTPException(422, "Invalid Central binding") from None
        await service.provision_agencia(body)
        return {"active": True}

    return app
