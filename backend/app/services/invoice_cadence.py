"""Schedule consented utility messages and check invoices just before sending."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import or_, select

from app.core.database import AsyncSessionLocal
from app.models.channel import ChannelAccount
from app.models.contact import Contact, ContactPhone
from app.models.conversation import Conversation
from app.models.customer_billing import BillingCustomer, CustomerBillingConnection, CustomerInvoice, InvoiceCadence, InvoiceNotice
from app.models.enums import ContactStatus
from app.models.privacy import PrivacySubject
from app.models.workspace import UserWorkspaceMembership
from app.schemas.message import NamedTemplateVariable, SendMessageRequest, WhatsAppTemplateRequest
from app.services.conversation_service import conversation_visible_to
from app.services.customer_billing import (
    ACTIVE_INVOICES, FINANCE_ROLES, PAYMENT_STATUSES, ZONE, asaas_query, invoice_fields, record_payment_fields,
    verify_customer,
)
from app.services.shared_whatsapp import active, enrolled, queue_message


logger = logging.getLogger(__name__)
OPENS = time(9)
CLOSES = time(18)
RECONCILIATION_BATCH_SIZE = 5
RECONCILIATION_LOOKUP_SECONDS = 4
INVOICE_TEMPLATE_FIELDS = ("amount", "due_date", "invoice_url")


class InvoiceTemplateBinding(NamedTemplateVariable):
    component: Literal["body"]
    field: Literal["amount", "due_date", "invoice_url"]


def next_day(due_on, days, earliest):
    return next((candidate for offset in sorted(days) if (candidate := due_on + timedelta(days=offset)) >= earliest), None)


def stop(cadence, reason):
    if cadence and (cadence.stop_reason != reason or cadence.next_on is not None or cadence.attempt_after is not None):
        cadence.stop_reason = reason
        cadence.next_on = None
        cadence.attempt_after = None
        cadence.revision = uuid4()
        return True
    return False


async def locked_invoice(db, invoice_id):
    return await db.get(CustomerInvoice, invoice_id, with_for_update=True, populate_existing=True)


def stale_status(old_status, new_status):
    return (
        (old_status in PAYMENT_STATUSES | {"DELETED", "REFUNDED"} and new_status in ACTIVE_INVOICES)
        or (old_status == "DELETED" and new_status != "DELETED")
        or (old_status in {"RECEIVED", "RECEIVED_IN_CASH"} and new_status == "CONFIRMED")
        or (old_status == "REFUNDED" and new_status in PAYMENT_STATUSES)
    )


async def apply_observed_payment(db, invoice, new_status):
    if stale_status(invoice.status, new_status):
        return False
    changed = invoice.status != new_status
    invoice.status = new_status
    cadence = await db.get(InvoiceCadence, invoice.id)
    reason = {"DELETED": "invoice_removed", "REFUNDED": "invoice_not_open"}.get(new_status, "payment_recorded")
    stopped = stop(cadence, reason)
    return changed or stopped


async def verified_invoice_fields(db, invoice, *, recheck_binding=False):
    connection = await db.get(CustomerBillingConnection, invoice.workspace_id, populate_existing=True)
    customer = await db.get(BillingCustomer, invoice.contact_id, populate_existing=True)
    contact = await db.get(Contact, invoice.contact_id, populate_existing=True)
    if (not connection or connection.mode != invoice.mode or not customer or not contact
            or customer.workspace_id != invoice.workspace_id or contact.workspace_id != invoice.workspace_id
            or customer.mode != invoice.mode or contact.status == ContactStatus.blocked):
        raise HTTPException(409, "O vínculo financeiro precisa ser revisto.")
    provider_customer = await asaas_query(connection, f"/customers/{customer.provider_id}")
    verify_customer(provider_customer, customer.provider_id, contact.document)
    data = await asaas_query(connection, f"/payments/{invoice.provider_id}")
    fields = invoice_fields(data, invoice.provider_id, customer.provider_id)
    if recheck_binding:
        current = (await db.execute(select(
            CustomerBillingConnection.encrypted_credential, BillingCustomer.provider_id, Contact.document,
        ).join(BillingCustomer, BillingCustomer.workspace_id == CustomerBillingConnection.workspace_id)
            .join(Contact, Contact.id == BillingCustomer.contact_id).where(
                CustomerBillingConnection.workspace_id == invoice.workspace_id,
                CustomerBillingConnection.mode == invoice.mode, BillingCustomer.mode == invoice.mode,
                Contact.id == invoice.contact_id, Contact.workspace_id == invoice.workspace_id,
                Contact.status != ContactStatus.blocked,
            ))).one_or_none()
        if current != (connection.encrypted_credential, customer.provider_id, contact.document):
            raise HTTPException(409, "O vínculo financeiro mudou durante a consulta.")
    return fields


async def apply_verified_invoice(db, invoice, fields):
    # A lookup can briefly lag a payment or deletion webhook.
    old_status, new_status = invoice.status, fields["status"]
    if stale_status(old_status, new_status):
        if old_status in PAYMENT_STATUSES | {"DELETED"}:
            return await apply_observed_payment(db, invoice, old_status)
        return False
    due_changed = invoice.due_on != fields["due_on"]
    changed = update_invoice_fields(invoice, fields)
    if new_status in PAYMENT_STATUSES | {"DELETED"}:
        changed = await apply_observed_payment(db, invoice, new_status) or changed
    if new_status not in PAYMENT_STATUSES | {"DELETED"}:
        cadence = await db.get(InvoiceCadence, invoice.id)
        if cadence and not cadence.stop_reason:
            if new_status not in ACTIVE_INVOICES:
                stop(cadence, "invoice_not_open")
                changed = True
            elif due_changed and cadence.next_on is not None:
                local = datetime.now(ZONE)
                earliest = local.date() + timedelta(days=int(local.time() >= CLOSES))
                cadence.next_on = next_day(invoice.due_on, cadence.days, earliest)
                cadence.attempt_after = None
    return changed


def update_invoice_fields(invoice, fields):
    record_payment_fields(invoice, fields, from_lookup=True)
    changed = False
    for key in ("status", "method", "amount_cents", "due_on", "invoice_url", "boleto_url"):
        if getattr(invoice, key) != fields[key]:
            setattr(invoice, key, fields[key])
            changed = True
    return changed


async def verified_invoice(db, invoice):
    fields = await verified_invoice_fields(db, invoice)
    if not stale_status(invoice.status, fields["status"]):
        update_invoice_fields(invoice, fields)
    return fields


def visible_reconciliation_invoices(statement, workspace_id, actor_id, mode):
    eligible_conversation = select(Conversation.id).where(
        Conversation.workspace_id == workspace_id,
        Conversation.contact_id == CustomerInvoice.contact_id,
        Conversation.channel_meta["is_group"].astext.is_distinct_from("true"),
        or_(InvoiceCadence.invoice_id.is_(None), Conversation.id == InvoiceCadence.conversation_id),
        conversation_visible_to(actor_id),
    ).correlate(CustomerInvoice, InvoiceCadence).exists()
    finance_member = select(UserWorkspaceMembership.id).where(
        UserWorkspaceMembership.workspace_id == workspace_id,
        UserWorkspaceMembership.user_id == actor_id,
        UserWorkspaceMembership.role.in_(FINANCE_ROLES),
    ).exists()
    return statement.outerjoin(InvoiceCadence, InvoiceCadence.invoice_id == CustomerInvoice.id).join(
        CustomerBillingConnection, CustomerBillingConnection.workspace_id == CustomerInvoice.workspace_id,
    ).where(
        CustomerInvoice.workspace_id == workspace_id, CustomerInvoice.mode == mode,
        CustomerBillingConnection.mode == mode, eligible_conversation, finance_member,
        or_(InvoiceCadence.invoice_id.is_(None), InvoiceCadence.workspace_id == workspace_id),
    )


async def reconcile_invoices(db, workspace_id, actor_id, mode, after):
    visible_ids = visible_reconciliation_invoices(select(CustomerInvoice.id), workspace_id, actor_id, mode)

    def next_ids(cursor, limit):
        query = visible_ids.where(CustomerInvoice.id > cursor) if cursor else visible_ids
        return query.order_by(CustomerInvoice.id).limit(limit)

    candidates = (await db.scalars(next_ids(after, RECONCILIATION_BATCH_SIZE))).all()
    await db.commit()
    results = []
    for invoice_id in candidates:
        outcome, reason = "failed", None
        try:
            # Each invoice commits independently and uses the scheduler/webhook row lock.
            async with db.begin():
                invoice = await db.scalar(visible_reconciliation_invoices(
                    select(CustomerInvoice), workspace_id, actor_id, mode,
                ).where(CustomerInvoice.id == invoice_id).with_for_update(of=CustomerInvoice, skip_locked=True)
                    .execution_options(populate_existing=True))
                if invoice is None:
                    reason = "busy"
                else:
                    async with asyncio.timeout(RECONCILIATION_LOOKUP_SECONDS):
                        fields = await verified_invoice_fields(db, invoice, recheck_binding=True)
                    if not await db.scalar(visible_ids.where(CustomerInvoice.id == invoice_id)):
                        continue
                    changed = await apply_verified_invoice(db, invoice, fields)
                    outcome = "updated" if changed else "unchanged"
        except TimeoutError:
            reason = "timeout"
        except HTTPException as error:
            reason = {404: "not_found", 409: "identity_mismatch"}.get(error.status_code, "provider_unavailable")
        results.append({"invoice_id": invoice_id, "outcome": outcome, "reason": reason})

    # Recheck before returning IDs, including failures and contention skips.
    visible_now = set((await db.scalars(visible_ids.where(CustomerInvoice.id.in_(candidates)))).all())
    items = [item for item in results if item["invoice_id"] in visible_now]
    next_after = items[-1]["invoice_id"] if items else after
    has_more = await db.scalar(next_ids(next_after, 1)) is not None
    return {"items": items, "has_more": has_more, "next_after": next_after if has_more and items else None}


async def verified_destination(db, invoice, cadence):
    privacy = await db.get(PrivacySubject, (invoice.workspace_id, invoice.contact_id))
    if privacy and (privacy.consent == "withdrawn" or privacy.anonymized_at):
        raise HTTPException(409, "Os lembretes estão suspensos para este contato.")
    conversation = await db.get(Conversation, cadence.conversation_id)
    if (not conversation or conversation.workspace_id != invoice.workspace_id or conversation.contact_id != invoice.contact_id
            or conversation.is_private or (conversation.channel_meta or {}).get("is_group")):
        raise HTTPException(409, "A conversa da autorização mudou.")
    channel = await db.get(ChannelAccount, conversation.channel_account_id)
    phone = await db.scalar(select(ContactPhone.id).where(
        ContactPhone.workspace_id == invoice.workspace_id, ContactPhone.contact_id == invoice.contact_id,
        ContactPhone.phone == cadence.recipient, ContactPhone.is_primary.is_(True),
    ).limit(1))
    if not channel or not phone or channel.workspace_id != invoice.workspace_id or not enrolled(channel) or not active(channel):
        raise HTTPException(409, "O canal ou número autorizado mudou.")
    return conversation, channel


def template_parameters(invoice):
    amount = f"{Decimal(invoice.amount_cents) / 100:,.2f}".translate(str.maketrans(",.", ".,"))
    return [f"R$ {amount}", invoice.due_on.strftime("%d/%m/%Y"), invoice.invoice_url]


def invoice_template_request(invoice, saved_template):
    template = dict(saved_template)
    bindings = template.pop("bindings", [])
    values = template_parameters(invoice)
    if not bindings:
        return WhatsAppTemplateRequest(**template, parameters=values)
    invoice_values = dict(zip(INVOICE_TEMPLATE_FIELDS, values))
    named = []
    for item in bindings:
        binding = InvoiceTemplateBinding.model_validate(item)
        named.append({"component": binding.component, "name": binding.name, "value": invoice_values[binding.field]})
    return WhatsAppTemplateRequest(**template, named_parameters=named)


async def enqueue_notice(db, invoice_id, now):
    day = now.astimezone(ZONE).date()
    invoice = await locked_invoice(db, invoice_id)
    cadence = await db.get(InvoiceCadence, invoice_id, populate_existing=True)
    if not invoice or not cadence or cadence.workspace_id != invoice.workspace_id or cadence.stop_reason or not cadence.next_on:
        return
    if cadence.next_on > day or (cadence.attempt_after is not None and cadence.attempt_after > now):
        return
    if cadence.next_on < day:
        cadence.next_on = next_day(invoice.due_on, cadence.days, day)
        if cadence.next_on != day:
            return
    existing = await db.scalar(select(InvoiceNotice.id).where(
        InvoiceNotice.invoice_id == invoice.id, InvoiceNotice.scheduled_on == day,
    ))
    if existing:
        cadence.next_on = next_day(invoice.due_on, cadence.days, day + timedelta(days=1))
        return
    if invoice.status not in ACTIVE_INVOICES:
        stop(cadence, "invoice_not_open")
        return
    cadence.attempt_after = None
    try:
        await verified_invoice(db, invoice)
        if invoice.status not in ACTIVE_INVOICES:
            stop(cadence, "invoice_not_open")
            return
        cadence.next_on = next_day(invoice.due_on, cadence.days, day)
        if cadence.next_on != day:
            return
        conversation, channel = await verified_destination(db, invoice, cadence)
        if not invoice.invoice_url:
            raise HTTPException(409, "A cobrança não tem um link autorizado.")
        notice = InvoiceNotice(workspace_id=invoice.workspace_id, invoice_id=invoice.id,
                               scheduled_on=day, due_on=invoice.due_on, revision=cadence.revision)
        db.add(notice)
        await db.flush()
        close = datetime.combine(day, CLOSES, tzinfo=ZONE)
        try:
            request = SendMessageRequest(template=invoice_template_request(invoice, cadence.template))
            async with db.begin_nested():
                message = await queue_message(
                    db, channel, conversation, channel.id, request, key=f"billing:{invoice.id}:{day.isoformat()}",
                    automation={"recipient": cadence.recipient, "window_until": int(close.timestamp()),
                                "invoice_notice_id": str(notice.id)},
                )
        except HTTPException as error:
            notice.status = "failed"
            notice.reason = "provider_unavailable" if error.status_code >= 500 else "template_unavailable"
        except (TypeError, ValidationError):
            notice.status = "failed"
            notice.reason = "template_unavailable"
        else:
            notice.message_id = message.id
        cadence.next_on = next_day(invoice.due_on, cadence.days, day + timedelta(days=1))
    except HTTPException as error:
        if error.status_code >= 500:
            # Leave this slot scheduled so the next bounded cycle can retry.
            cadence.attempt_after = now + timedelta(minutes=10)
            return
        stop(cadence, "invoice_removed" if error.status_code == 404 else "identity_or_channel_changed")


async def schedule_once(now=None):
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ZONE)
    if not OPENS <= local.time() < CLOSES:
        return
    async with AsyncSessionLocal() as db:
        ids = (await db.scalars(select(InvoiceCadence.invoice_id).where(
            InvoiceCadence.stop_reason.is_(None), InvoiceCadence.next_on <= local.date(),
            or_(InvoiceCadence.attempt_after.is_(None), InvoiceCadence.attempt_after <= now),
        ).order_by(InvoiceCadence.next_on, InvoiceCadence.updated_at, InvoiceCadence.invoice_id).limit(12))).all()
    for invoice_id in ids:
        try:
            async with AsyncSessionLocal.begin() as db:
                await enqueue_notice(db, invoice_id, now)
        except Exception:
            logger.exception("Could not process CRM invoice notice %s", invoice_id)


@asynccontextmanager
async def authorize_send(message, channel, marker, now):
    """Use the same invoice lock as the webhook while dispatch is in progress."""
    async with AsyncSessionLocal.begin() as db:
        notice = await db.get(InvoiceNotice, UUID(marker["invoice_notice_id"]))
        if not notice or notice.workspace_id != channel.workspace_id or notice.message_id != message.id:
            yield 409
            return
        invoice = await locked_invoice(db, notice.invoice_id)
        cadence = await db.get(InvoiceCadence, notice.invoice_id, populate_existing=True)
        if (not invoice or not cadence or cadence.workspace_id != channel.workspace_id
                or cadence.conversation_id != message.conversation_id or cadence.recipient != marker["to"]
                or cadence.revision != notice.revision or cadence.stop_reason or invoice.status not in ACTIVE_INVOICES):
            notice.status, notice.reason = "cancelled", "schedule_stopped"
            yield 409
            return
        try:
            await verified_invoice(db, invoice)
            _, actual_channel = await verified_destination(db, invoice, cadence)
            if actual_channel.id != channel.id:
                raise HTTPException(409, "O canal autorizado mudou.")
        except HTTPException as error:
            if error.status_code >= 500:
                notice.reason = "provider_unavailable"
                yield 503
            else:
                reason = "invoice_removed" if error.status_code == 404 else "identity_or_channel_changed"
                notice.status, notice.reason = "cancelled", reason
                stop(cadence, reason)
                yield 409
            return
        if invoice.status not in ACTIVE_INVOICES:
            notice.status, notice.reason = "cancelled", "invoice_not_open"
            stop(cadence, "invoice_not_open")
            yield 409
            return
        try:
            queued = WhatsAppTemplateRequest.model_validate(marker.get("template_request"))
            expected = invoice_template_request(invoice, cadence.template)
        except (TypeError, ValidationError):
            notice.status, notice.reason = "cancelled", "template_unavailable"
            yield 409
            return
        if notice.due_on != invoice.due_on or queued != expected:
            notice.status, notice.reason = "cancelled", "invoice_changed"
            cadence.next_on = next_day(invoice.due_on, cadence.days, now.astimezone(ZONE).date() + timedelta(days=1))
            yield 409
            return
        notice.reason = None
        yield None


async def run_scheduler():
    while True:
        try:
            await schedule_once()
        except Exception:
            logger.exception("CRM invoice cadence scheduler failed")
        await asyncio.sleep(60)
