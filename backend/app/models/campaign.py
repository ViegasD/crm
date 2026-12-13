"""Campaign drafts, selected protocols, and number-specific marketing permission."""

from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class CampaignPermission(Base, TimestampMixin):
    __tablename__ = "campaign_permissions"

    channel_account_id: Mapped[UUID] = mapped_column(ForeignKey("channel_accounts.id", ondelete="CASCADE"), primary_key=True)
    number: Mapped[str] = mapped_column(String(30), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    revision: Mapped[UUID] = mapped_column(default=gen_uuid)
    granted: Mapped[bool]
    source: Mapped[str] = mapped_column(String(16))


class Campaign(Base, TimestampMixin):
    __tablename__ = "campaigns"
    __table_args__ = (
        Index("ix_campaigns_workspace_created_at", "workspace_id", "created_at", "id"),
        CheckConstraint("status IN ('draft','queued','cancelled')", name="ck_campaigns_status"),
        CheckConstraint("recipient_count BETWEEN 1 AND 20", name="ck_campaigns_recipient_count"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    channel_account_id: Mapped[UUID] = mapped_column(ForeignKey("channel_accounts.id", ondelete="CASCADE"))
    created_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(12), default="draft")
    template: Mapped[dict] = mapped_column(JSONB)
    approved_message: Mapped[str] = mapped_column()
    recipient_count: Mapped[int]


class CampaignTarget(Base, TimestampMixin):
    __tablename__ = "campaign_targets"
    __table_args__ = (
        UniqueConstraint("campaign_id", "conversation_id", name="uq_campaign_target_conversation"),
        UniqueConstraint("campaign_id", "number", name="uq_campaign_target_number"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    campaign_id: Mapped[UUID] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))
    number: Mapped[str] = mapped_column(String(30))
    permission_revision: Mapped[UUID]
