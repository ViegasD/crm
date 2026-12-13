"""Authorize and verify invoice status for exactly one WhatsApp conversation."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal
from app.models.channel import ChannelAccount
from app.models.contact import ContactPhone
from app.models.conversation import Conversation
from app.models.customer_billing import CustomerInvoice, InvoiceFlowPermission
from app.models.enums import ChannelType
from app.services.customer_billing import ACTIVE_INVOICES, PAYMENT_STATUSES
from app.services.invoice_cadence import stale_status, verified_invoice_fields
from app.services.service_operations import eligible_flow_contact
from app.services.shared_whatsapp import active, enrolled, inbound_peer


PAYMENT_FIELD = "invoice_paid"
LOOKUP_SECONDS = 4


async def permission_binding(db, conversation, channel, invoice, recipient):
    peer, _ = inbound_peer(conversation)
    if (
        not isinstance(recipient, str) or not re.fullmatch(r"[1-9][0-9]{9,14}", recipient)
        or recipient != peer or (conversation.channel_meta or {}).get("group_jid")
        or channel.id != conversation.channel_account_id or channel.workspace_id != conversation.workspace_id
        or channel.channel_type != ChannelType.whatsapp or not active(channel) or not enrolled(channel)
        or not channel.phone_number_id or not channel.waba_id
        or not invoice or invoice.workspace_id != conversation.workspace_id or invoice.contact_id != conversation.contact_id
        or invoice.mode != "production" or not await eligible_flow_contact(db, conversation)
    ):
        return None
    phone = await db.scalar(select(ContactPhone.id).where(
        ContactPhone.workspace_id == conversation.workspace_id, ContactPhone.contact_id == conversation.contact_id,
        ContactPhone.phone == recipient, ContactPhone.is_primary.is_(True),
    ).limit(1))
    if phone is None:
        return None
    snapshot = (str(phone), recipient, str(channel.id), channel.phone_number_id, channel.waba_id, invoice.provider_id)
    return sha256(json.dumps(snapshot).encode("utf-8")).hexdigest()


async def _observation(db, conversation, channel, recipient, permission, *, recheck_thread=False):
    if permission is None or permission.workspace_id != conversation.workspace_id:
        return None
    invoice = await db.get(CustomerInvoice, permission.invoice_id, populate_existing=True)
    if await permission_binding(db, conversation, channel, invoice, recipient) != permission.binding:
        return None
    try:
        async with asyncio.timeout(LOOKUP_SECONDS):
            fields = await verified_invoice_fields(db, invoice, recheck_binding=True)
    except (TimeoutError, HTTPException):
        return None
    # The non-locking provider lookup must not replace a newer local terminal fact.
    latest = await db.get(CustomerInvoice, permission.invoice_id, populate_existing=True)
    channel_now = await db.get(ChannelAccount, channel.id, populate_existing=True)
    thread_now = await db.get(Conversation, conversation.id, populate_existing=True) if recheck_thread else conversation
    if not channel_now or not thread_now or (
        await permission_binding(db, thread_now, channel_now, latest, recipient) != permission.binding
    ):
        return None
    status = fields["status"]
    if stale_status(latest.status, status):
        return None
    if status in PAYMENT_STATUSES:
        return True
    if status in ACTIVE_INVOICES:
        return False
    return None


async def observe_payment(db, conversation, channel, recipient):
    permission = await db.get(InvoiceFlowPermission, conversation.id)
    if permission is None:
        return None
    # Persist the revision in the outbox, so a replacement cannot authorize a prior answer.
    snapshot = permission.revision
    value = await _observation(db, conversation, channel, recipient, permission)
    return {"revision": str(snapshot), "paid": value} if value is not None else None


@asynccontextmanager
async def authorize_send(message, channel, marker):
    context = marker.get("payment_context")
    try:
        revision = UUID(context["revision"])
        paid = context["paid"]
        if type(paid) is not bool:
            raise ValueError
    except (TypeError, KeyError, ValueError, AttributeError):
        yield 409
        return
    async with AsyncSessionLocal() as db:
        async with db.begin():
            permission = await db.get(InvoiceFlowPermission, message.conversation_id, with_for_update=True)
            thread = await db.get(Conversation, message.conversation_id)
            if (
                not permission or permission.revision != revision or not thread
                or thread.workspace_id != message.workspace_id or thread.workspace_id != channel.workspace_id
                or await _observation(db, thread, channel, marker.get("to"), permission, recheck_thread=True) is not paid
            ):
                yield 409
                return
            yield None


async def revoke_for_contact(db, workspace_id, contact_id):
    await db.execute(delete(InvoiceFlowPermission).where(
        InvoiceFlowPermission.workspace_id == workspace_id,
        InvoiceFlowPermission.conversation_id.in_(select(Conversation.id).where(
            Conversation.workspace_id == workspace_id, Conversation.contact_id == contact_id,
        )),
    ))
