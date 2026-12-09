"""Routing contract for verified WhatsApp numbers shared with product workspaces."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import hmac
import json
from typing import Literal


@dataclass(frozen=True)
class Channel:
    app_id: str
    waba_id: str
    phone_number_id: str


@dataclass(frozen=True)
class Workspace:
    product: Literal["guto", "crm"]
    id: str


@dataclass(frozen=True)
class Grant:
    workspace: Workspace
    can_send: bool = False


Routes = Mapping[Channel, tuple[Grant, ...]]


@dataclass(frozen=True)
class Delivery:
    channel: Channel
    destination: Workspace
    kind: Literal["inbound", "status", "outbound"]
    message_id: str
    payload: dict
    status: str | None = None

    @property
    def idempotency_key(self) -> tuple:
        return self.channel, self.destination, self.kind, self.message_id, self.status


@dataclass(frozen=True)
class RoutedWebhook:
    deliveries: tuple[Delivery, ...]
    unrouted_changes: int
    malformed_items: int


@dataclass(frozen=True)
class SendIntent:
    channel: Channel
    origin: Workspace
    request_id: str
    recipient: str
    text: str

    @property
    def idempotency_key(self) -> tuple:
        return self.channel, self.origin, self.request_id


@dataclass(frozen=True)
class ProviderConfirmation:
    """A trusted adapter binds the provider's returned ID to its send intent."""

    intent: SendIntent
    message_id: str


def _destinations(routes: Routes, channel: Channel) -> tuple[Workspace, ...]:
    return tuple(dict.fromkeys(grant.workspace for grant in routes.get(channel, ())))


def _items(value: dict, key: str) -> list:
    items = value.get(key, [])
    if not isinstance(items, list):
        raise ValueError(f"Invalid webhook {key}")
    return items


def _required_id(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {label}")
    return value


def route_webhook(
    app_id: str, raw_body: bytes, signature: str, app_secret: bytes, routes: Routes
) -> RoutedWebhook:
    """Project signed message and status events in the app's own routing scope.

    The caller obtains the app ID and its secret from trusted configuration.
    Authorization for a recipient comes from a verified binding in routes.
    """
    expected = b"sha256=" + hmac.new(app_secret, raw_body, hashlib.sha256).hexdigest().encode("ascii")
    if not app_secret or not hmac.compare_digest(signature.encode("utf-8"), expected):
        raise PermissionError("Invalid Meta webhook signature")
    try:
        body = json.loads(raw_body)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Invalid webhook JSON") from error
    if not isinstance(body, dict) or body.get("object") != "whatsapp_business_account":
        raise ValueError("Unsupported webhook object")

    deliveries = {}
    unrouted_changes = 0
    malformed_items = 0
    for entry in _items(body, "entry"):
        try:
            if not isinstance(entry, dict):
                raise ValueError("Invalid webhook entry")
            waba_id = _required_id(entry.get("id"), "WABA ID")
            changes = _items(entry, "changes")
        except ValueError:
            malformed_items += 1
            continue
        for change in changes:
            if not isinstance(change, dict):
                malformed_items += 1
                continue
            if change.get("field") != "messages":
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                malformed_items += 1
                continue
            metadata = value.get("metadata")
            phone_id = metadata.get("phone_number_id") if isinstance(metadata, dict) else None
            if not isinstance(phone_id, str) or not phone_id.strip():
                unrouted_changes += 1
                continue
            channel = Channel(app_id, waba_id, phone_id)
            destinations = _destinations(routes, channel)
            if not destinations:
                unrouted_changes += 1
                continue
            for collection, kind in (("messages", "inbound"), ("statuses", "status")):
                try:
                    items = _items(value, collection)
                except ValueError:
                    malformed_items += 1
                    continue
                for item in items:
                    try:
                        if not isinstance(item, dict):
                            raise ValueError("Invalid webhook item")
                        message_id = _required_id(item.get("id"), "message ID")
                        status = _required_id(item.get("status"), "message status") if kind == "status" else None
                    except ValueError:
                        malformed_items += 1
                        continue
                    for destination in destinations:
                        delivery = Delivery(channel, destination, kind, message_id, deepcopy(item), status)
                        deliveries.setdefault(delivery.idempotency_key, delivery)
    return RoutedWebhook(tuple(deliveries.values()), unrouted_changes, malformed_items)


def authorize_send(
    routes: Routes, channel: Channel, origin: Workspace, request_id: str, recipient: str, text: str
) -> SendIntent:
    """Create a text intent for a workspace authenticated by the calling service."""
    if Grant(origin, can_send=True) not in routes.get(channel, ()):
        raise PermissionError("Workspace cannot send on this number")
    _required_id(request_id, "request ID")
    _required_id(recipient, "recipient")
    _required_id(text, "message text")
    return SendIntent(channel, origin, request_id, recipient, text)


def sent_deliveries(
    routes: Routes, intent: SendIntent, confirmation: ProviderConfirmation
) -> tuple[Delivery, ...]:
    """Project a provider-confirmed send to the workspaces with current grants."""
    if confirmation.intent != intent:
        raise ValueError("Provider confirmation belongs to another send intent")
    message_id = _required_id(confirmation.message_id, "provider message ID")
    payload = {
        "to": intent.recipient,
        "type": "text",
        "text": {"body": intent.text},
        "origin_product": intent.origin.product,
    }
    return tuple(
        Delivery(intent.channel, destination, "outbound", message_id, deepcopy(payload))
        for destination in _destinations(routes, intent.channel)
    )
