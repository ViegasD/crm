"""Aggregate paid invoices by the last provably preceding reminder confirmation."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import String, and_, cast, select

from app.models.contact import Contact
from app.models.conversation import Message
from app.models.customer_billing import BillingCustomer, CustomerInvoice, InvoiceCadence, InvoiceNotice
from app.services.customer_billing import PAYMENT_STATUSES, ZONE
from app.services.invoice_cadence import visible_reconciliation_invoices


def cadence_stage(paid_on, paid_at, notices):
    if paid_on is None:
        return None
    latest, stage = None, None
    for notice in notices:
        if notice.delivery_status == "failed" or notice.notice_status in {"failed", "cancelled"}:
            continue
        if notice.state != "confirmed" and notice.delivery_status not in {"sent", "delivered", "read"}:
            continue
        try:
            value = notice.confirmed_at
            if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 12:
                return None
            confirmed_at = datetime.fromtimestamp(int(value), timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None

        if paid_at is None:
            confirmed_on = confirmed_at.astimezone(ZONE).date()
            if confirmed_on == paid_on:
                return None
            if confirmed_on > paid_on:
                continue
        else:
            if confirmed_at > paid_at:
                continue
            # The existing WhatsApp marker has whole-second precision.
            if paid_at < confirmed_at + timedelta(seconds=1):
                return None

        candidate = (notice.scheduled_on - notice.due_on).days
        if latest is None or confirmed_at > latest:
            latest, stage = confirmed_at, candidate
        elif confirmed_at == latest:
            stage = None
    return stage


async def payments_by_stage(db, workspace_id, actor_id, mode):
    marker = Message.metadata_["shared_whatsapp"]
    query = visible_reconciliation_invoices(select(
        CustomerInvoice.id, CustomerInvoice.paid_on, CustomerInvoice.paid_at, CustomerInvoice.paid_amount_cents,
        InvoiceNotice.status.label("notice_status"), InvoiceNotice.scheduled_on, InvoiceNotice.due_on,
        Message.metadata_["delivery_status"].astext.label("delivery_status"),
        marker["state"].astext.label("state"), marker["confirmed_at"].astext.label("confirmed_at"),
    ), workspace_id, actor_id, mode).join(Contact, and_(
        Contact.id == CustomerInvoice.contact_id, Contact.workspace_id == CustomerInvoice.workspace_id,
    )).join(BillingCustomer, and_(
        BillingCustomer.contact_id == CustomerInvoice.contact_id, BillingCustomer.workspace_id == CustomerInvoice.workspace_id,
        BillingCustomer.mode == CustomerInvoice.mode,
    )).outerjoin(InvoiceNotice, and_(
        InvoiceNotice.invoice_id == InvoiceCadence.invoice_id, InvoiceNotice.workspace_id == CustomerInvoice.workspace_id,
    )).outerjoin(Message, and_(
        Message.id == InvoiceNotice.message_id, Message.workspace_id == InvoiceNotice.workspace_id,
        Message.conversation_id == InvoiceCadence.conversation_id,
        marker["invoice_notice_id"].astext == cast(InvoiceNotice.id, String),
        marker["automated"].astext == "true",
    )).where(CustomerInvoice.status.in_(PAYMENT_STATUSES)).order_by(CustomerInvoice.id)

    buckets = defaultdict(lambda: {"payment_count": 0, "verified_amount_count": 0, "paid_amount_cents": 0})

    def add_payment(invoice, notices):
        stage = cadence_stage(invoice.paid_on, invoice.paid_at, notices)
        bucket = buckets[stage]
        bucket["payment_count"] += 1
        if invoice.paid_amount_cents is not None:
            bucket["verified_amount_count"] += 1
            bucket["paid_amount_cents"] += invoice.paid_amount_cents

    invoice, notices = None, []
    rows = await db.stream(query.execution_options(yield_per=500))
    try:
        async for row in rows:
            if invoice is None or invoice.id != row.id:
                if invoice is not None:
                    add_payment(invoice, notices)
                invoice, notices = row, []
            if row.notice_status is not None:
                notices.append(row)
    finally:
        await rows.close()
    if invoice is not None:
        add_payment(invoice, notices)

    return {"mode": mode, "stages": [
        {"stage_days": stage, **bucket, "paid_amount_cents": (
            str(bucket["paid_amount_cents"]) if bucket["verified_amount_count"] else None
        )}
        for stage, bucket in sorted(buckets.items(), key=lambda item: (item[0] is None, item[0] or 0))
    ]}
