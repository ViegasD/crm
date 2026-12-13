"""Workspace sales stages, conversation leads, and internal demands."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import Base, TimestampMixin, gen_uuid


class LeadStage(Base, TimestampMixin):
    __tablename__ = "lead_stages"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    position: Mapped[int] = mapped_column(default=0)
    active: Mapped[bool] = mapped_column(default=True)

    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_lead_stages_scope"),
        Index("uq_lead_stages_workspace_name", workspace_id, func.lower(name), unique=True),
        CheckConstraint("position >= 0", name="ck_lead_stages_position"),
    )


class _ConversationRecord(TimestampMixin):
    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    owner_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class Lead(Base, _ConversationRecord):
    __tablename__ = "leads"
    __table_args__ = (
        UniqueConstraint("conversation_id", name="uq_leads_conversation"),
        ForeignKeyConstraint(
            ("workspace_id", "stage_id"),
            ("lead_stages.workspace_id", "lead_stages.id"),
            name="fk_leads_stage_scope",
        ),
        Index("ix_leads_workspace_stage", "workspace_id", "stage_id"),
        Index("ix_leads_workspace_outcome_at", "workspace_id", "outcome_at"),
        CheckConstraint("interest_value_cents >= 0", name="ck_leads_interest_value"),
        CheckConstraint("outcome IN ('open', 'won', 'lost')", name="ck_leads_outcome"),
        CheckConstraint("(outcome = 'open') = (outcome_at IS NULL)", name="ck_leads_outcome_at"),
        CheckConstraint(
            "(outcome = 'lost' AND loss_reason IS NOT NULL AND length(btrim(loss_reason)) > 0)"
            " OR (outcome <> 'lost' AND loss_reason IS NULL)",
            name="ck_leads_loss_reason",
        ),
    )

    stage_id: Mapped[UUID] = mapped_column()
    interest_value_cents: Mapped[int | None] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(100), default="conversation")
    next_action: Mapped[str | None] = mapped_column(String(255))
    next_action_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quote: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(12), default="open")
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    loss_reason: Mapped[str | None] = mapped_column(String(500))
    outcome_context: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class Demand(Base, _ConversationRecord):
    __tablename__ = "demands"
    __table_args__ = (
        Index(
            "uq_demands_primary_conversation", "workspace_id", "conversation_id",
            unique=True, postgresql_where=text("is_primary IS TRUE"),
        ),
        UniqueConstraint("workspace_id", "conversation_id", "idempotency_key", name="uq_demands_idempotency_key"),
        Index("ix_demands_workspace_status", "workspace_id", "status"),
        Index("ix_demands_conversation", "workspace_id", "conversation_id", "created_at", "id"),
        CheckConstraint(
            "(idempotency_key IS NULL) = (request_fingerprint IS NULL)",
            name="ck_demands_idempotency_pair",
        ),
        CheckConstraint(
            "status IN ('open', 'in_progress', 'done', 'cancelled')",
            name="ck_demands_status",
        ),
    )

    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_primary: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    idempotency_key: Mapped[UUID | None] = mapped_column()
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))


class GroupTask(Base, _ConversationRecord):
    __tablename__ = "group_tasks"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id", name="uq_group_task_request"),
        Index("ix_group_tasks_conversation", "workspace_id", "conversation_id", "created_at"),
        CheckConstraint(
            "status IN ('open', 'in_progress', 'done', 'cancelled')",
            name="ck_group_task_status",
        ),
    )

    request_id: Mapped[UUID] = mapped_column()
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    source_message_id: Mapped[UUID] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    demand_id: Mapped[UUID | None] = mapped_column(ForeignKey("demands.id", ondelete="SET NULL"))
    participant_id: Mapped[str | None] = mapped_column(String(64))
    participant_name: Mapped[str | None] = mapped_column(String(160))
    title: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(16), default="open")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
