"""Workspace knowledge and usage records for the agent assisting inbox staff."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class AssistSettings(Base, TimestampMixin):
    __tablename__ = "assist_settings"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False)
    model: Mapped[str] = mapped_column(String(100), default="")


class KnowledgeEntry(Base, TimestampMixin):
    __tablename__ = "assist_knowledge"
    __table_args__ = (Index("ix_assist_knowledge_workspace", "workspace_id", "approved"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(160))
    content: Mapped[str] = mapped_column(Text)
    approved: Mapped[bool] = mapped_column(default=False)
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class AssistRun(Base, TimestampMixin):
    __tablename__ = "assist_runs"
    __table_args__ = (Index("ix_assist_runs_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    model: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="started")
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cached_input_tokens: Mapped[int | None] = mapped_column(Integer)
    audio_seconds: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 9))
    feedback: Mapped[str | None] = mapped_column(String(16))
