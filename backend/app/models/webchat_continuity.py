"""One-time invitations between a WhatsApp protocol and a verified webchat session."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class WebchatContinuity(Base, TimestampMixin):
    __tablename__ = "webchat_continuities"
    __table_args__ = (
        Index("ix_webchat_continuities_source", "workspace_id", "source_conversation_id"),
        Index("ix_webchat_continuities_contact", "workspace_id", "contact_id"),
        CheckConstraint("expires_at > created_at", name="ck_webchat_continuities_expiry"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    site_id: Mapped[UUID] = mapped_column(ForeignKey("webchat_sites.id", ondelete="CASCADE"))
    source_conversation_id: Mapped[UUID | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"))
    source_channel_id: Mapped[UUID | None] = mapped_column(ForeignKey("channel_accounts.id", ondelete="SET NULL"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"), unique=True)
    session_id: Mapped[UUID | None] = mapped_column(ForeignKey("webchat_sessions.id", ondelete="SET NULL"), unique=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebchatDeviceHandoff(Base):
    __tablename__ = "webchat_device_handoffs"

    continuity_id: Mapped[UUID] = mapped_column(
        ForeignKey("webchat_continuities.id", ondelete="CASCADE"), primary_key=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    session_token_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
