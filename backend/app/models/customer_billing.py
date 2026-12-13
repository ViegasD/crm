"""Customer invoices are owned by the CRM workspace."""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class CustomerBillingConnection(Base, TimestampMixin):
    __tablename__ = "customer_billing_connections"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16))
    encrypted_credential: Mapped[str] = mapped_column(Text)


class BillingCustomer(Base, TimestampMixin):
    __tablename__ = "billing_customers"
    __table_args__ = (UniqueConstraint("workspace_id", "mode", "provider_id", name="uq_billing_customer_provider"),)

    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(16))
    provider_id: Mapped[str] = mapped_column(String(80))
    verified_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class CustomerInvoice(Base, TimestampMixin):
    __tablename__ = "customer_invoices"
    __table_args__ = (
        UniqueConstraint("workspace_id", "mode", "provider_id", name="uq_customer_invoice_provider"),
        Index("ix_customer_invoices_contact", "workspace_id", "contact_id", "due_on"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("billing_customers.contact_id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(16))
    provider_id: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(32))
    method: Mapped[str] = mapped_column(String(16))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    due_on: Mapped[date]
    paid_on: Mapped[date | None]
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_amount_cents: Mapped[int | None] = mapped_column(BigInteger)
    payment_time_conflict: Mapped[bool] = mapped_column(default=False, server_default=false())
    invoice_url: Mapped[str | None] = mapped_column(Text)
    boleto_url: Mapped[str | None] = mapped_column(Text)


class InvoiceCadence(Base, TimestampMixin):
    __tablename__ = "invoice_cadences"
    __table_args__ = (Index("ix_invoice_cadences_next_on", "next_on"),)

    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("customer_invoices.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    recipient: Mapped[str] = mapped_column(String(30))
    template: Mapped[dict] = mapped_column(JSONB)
    days: Mapped[list] = mapped_column(JSONB)
    revision: Mapped[UUID] = mapped_column(default=gen_uuid)
    next_on: Mapped[date | None]
    attempt_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_reason: Mapped[str | None] = mapped_column(String(48))


class InvoiceNotice(Base, TimestampMixin):
    __tablename__ = "invoice_notices"
    __table_args__ = (UniqueConstraint("invoice_id", "scheduled_on", name="uq_invoice_notice_day"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("invoice_cadences.invoice_id", ondelete="CASCADE"))
    revision: Mapped[UUID]
    scheduled_on: Mapped[date]
    due_on: Mapped[date]
    status: Mapped[str] = mapped_column(String(16), default="queued")
    reason: Mapped[str | None] = mapped_column(String(48))
    message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))


class InvoiceProviderEvent(Base, TimestampMixin):
    __tablename__ = "invoice_provider_events"
    __table_args__ = (UniqueConstraint("workspace_id", "mode", "event_id", name="uq_invoice_provider_event"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("customer_invoices.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(16))
    event_id: Mapped[str] = mapped_column(String(128))
    event_type: Mapped[str] = mapped_column(String(48))


class InvoiceFlowPermission(Base, TimestampMixin):
    __tablename__ = "invoice_flow_permissions"

    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("customer_invoices.id", ondelete="CASCADE"))
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    revision: Mapped[UUID] = mapped_column(default=gen_uuid)
    binding: Mapped[str] = mapped_column(String(64))
