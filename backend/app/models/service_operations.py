"""Internal service status, appointments and their conversation-scoped history."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


INTERNAL_SOURCE = "internal_manual"
ERP_SOURCE = "erp_webhook"


class _ScopedOperation:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(32), server_default=INTERNAL_SOURCE)


class InternalServiceStatus(_ScopedOperation, TimestampMixin, Base):
    __tablename__ = "internal_service_statuses"
    __table_args__ = (
        UniqueConstraint("conversation_id", "contact_id", name="uq_internal_service_status_conversation_contact"),
        CheckConstraint(
            "status IN ('unknown', 'operational', 'degraded', 'unavailable')",
            name="ck_internal_service_status_value",
        ),
    )

    service_name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(String(500))
    publish_to_flow: Mapped[bool] = mapped_column(server_default=text("false"))


class ErpServiceLink(Base):
    __tablename__ = "erp_service_links"
    __table_args__ = (
        Index("ix_erp_service_links_contact", "workspace_id", "contact_id"),
        CheckConstraint(
            "(status IS NULL AND observed_at IS NULL) OR "
            "(status IS NOT NULL AND status IN ('unknown', 'operational', 'degraded', 'unavailable') "
            "AND observed_at IS NOT NULL AND isfinite(observed_at))",
            name="ck_erp_service_link_observation",
        ),
    )

    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    service_name: Mapped[str] = mapped_column(String(120))
    external_ref: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64))
    publish_to_flow: Mapped[bool] = mapped_column(server_default=text("false"))
    status: Mapped[str | None] = mapped_column(String(16))
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ServiceAppointment(_ScopedOperation, TimestampMixin, Base):
    __tablename__ = "service_appointments"
    __table_args__ = (
        Index("ix_service_appointments_conversation_time", "conversation_id", "starts_at", "id"),
        Index("ix_service_appointments_agent_time", "workspace_id", "agent_id", "starts_at",
              postgresql_where=text("cancelled_at IS NULL")),
        CheckConstraint(
            "isfinite(starts_at) AND isfinite(ends_at) AND ends_at > starts_at "
            "AND ends_at - starts_at <= interval '24 hours'",
            name="ck_service_appointments_window",
        ),
        CheckConstraint("revision >= 1", name="ck_service_appointments_revision"),
    )

    title: Mapped[str] = mapped_column(String(120))
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publish_to_flow: Mapped[bool] = mapped_column(server_default=text("false"))
    revision: Mapped[int] = mapped_column(server_default=text("1"))


class ServiceOperationEvent(_ScopedOperation, Base):
    __tablename__ = "service_operation_events"
    __table_args__ = (
        Index("ix_service_operation_events_conversation_time", "conversation_id", "occurred_at", "id"),
    )

    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    resource_id: Mapped[UUID]
    action: Mapped[str] = mapped_column(String(40))
    result: Mapped[dict] = mapped_column(JSONB)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
