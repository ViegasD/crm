"""Site configuration and anonymous, conversation-bound webchat sessions."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class WebchatSite(Base, TimestampMixin):
    __tablename__ = "webchat_sites"
    __table_args__ = (
        Index("ix_webchat_sites_workspace", "workspace_id"),
        ForeignKeyConstraint(("workspace_id", "lead_stage_id"), ("lead_stages.workspace_id", "lead_stages.id"),
                             name="fk_webchat_sites_lead_stage_scope"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    channel_account_id: Mapped[UUID] = mapped_column(ForeignKey("channel_accounts.id", ondelete="CASCADE"))
    display_name: Mapped[str] = mapped_column(String(100))
    allowed_origins: Mapped[list[str]] = mapped_column(JSONB)
    active: Mapped[bool] = mapped_column(default=True)
    lead_stage_id: Mapped[UUID | None] = mapped_column()
    lead_capture_fields: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))


class WebchatSession(Base, TimestampMixin):
    __tablename__ = "webchat_sessions"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_webchat_sessions_token_hash"),
        UniqueConstraint("conversation_id", name="uq_webchat_sessions_conversation"),
        Index("ix_webchat_sessions_site", "site_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    site_id: Mapped[UUID] = mapped_column(ForeignKey("webchat_sites.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64))
    opening_fingerprint: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WebchatRateBucket(Base):
    __tablename__ = "webchat_rate_buckets"

    site_id: Mapped[UUID] = mapped_column(ForeignKey("webchat_sites.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    hits: Mapped[int] = mapped_column()
