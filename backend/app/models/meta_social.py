"""Verified Meta social connections and explicit public replies."""

from uuid import UUID

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class MetaSocialBinding(Base, TimestampMixin):
    __tablename__ = "meta_social_bindings"
    __table_args__ = (UniqueConstraint("object_type", "provider_id", name="uq_meta_social_binding"),)

    channel_account_id: Mapped[UUID] = mapped_column(ForeignKey("channel_accounts.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    app_alias: Mapped[str] = mapped_column(String(64))
    object_type: Mapped[str] = mapped_column(String(12))
    provider_id: Mapped[str] = mapped_column(String(80))
    encrypted_token: Mapped[str] = mapped_column(Text)


class MetaPublicReply(Base, TimestampMixin):
    __tablename__ = "meta_public_replies"
    __table_args__ = (Index("ix_meta_public_replies_conversation", "workspace_id", "conversation_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    author_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    provider_reply_id: Mapped[str | None] = mapped_column(String(255))
