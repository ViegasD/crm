"""Published calendar availability and verified booking requests."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class ServiceBookingSlot(TimestampMixin, Base):
    __tablename__ = "service_booking_slots"
    __table_args__ = (
        CheckConstraint(
            "isfinite(starts_at) AND isfinite(ends_at) AND ends_at > starts_at "
            "AND ends_at - starts_at <= interval '24 hours'",
            name="ck_service_booking_slot_window",
        ),
        Index("ix_service_booking_slots_available", "workspace_id", "starts_at",
              postgresql_where=text("withdrawn_at IS NULL AND booked_at IS NULL")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(120))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ServiceBookingRequest(TimestampMixin, Base):
    __tablename__ = "service_booking_requests"
    __table_args__ = (
        Index("ix_service_booking_requests_source", "workspace_id", "contact_id", "conversation_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    execution_id: Mapped[UUID] = mapped_column(ForeignKey("flow_executions.id", ondelete="CASCADE"), unique=True)
    demand_id: Mapped[UUID] = mapped_column(ForeignKey("demands.id", ondelete="CASCADE"))
    invitation_id: Mapped[UUID | None] = mapped_column(ForeignKey("webchat_continuities.id", ondelete="SET NULL"))
    slot_id: Mapped[UUID | None] = mapped_column(ForeignKey("service_booking_slots.id", ondelete="SET NULL"), unique=True)
    appointment_id: Mapped[UUID | None] = mapped_column(ForeignKey("service_appointments.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(120))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
