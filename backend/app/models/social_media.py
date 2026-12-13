"""Pending social-channel attachments persisted with their inbound messages."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class SocialMediaDownload(Base, TimestampMixin):
    __tablename__ = "social_media_downloads"
    __table_args__ = (
        CheckConstraint("attachment_index >= 0 AND attachment_index < 10", name="ck_social_media_index"),
        Index("ix_social_media_downloads_ready", "available_at", "message_id", "attachment_index"),
    )

    message_id: Mapped[UUID] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True)
    attachment_index: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    channel_account_id: Mapped[UUID] = mapped_column(ForeignKey("channel_accounts.id", ondelete="CASCADE"))
    channel_identity: Mapped[str] = mapped_column(String(255))
    locator: Mapped[str]
    kind: Mapped[str] = mapped_column(String(12))
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
