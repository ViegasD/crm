"""Verified links between separate first-party contact conversations."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class ContactIdentityLink(Base, TimestampMixin):
    __tablename__ = "contact_identity_links"
    __table_args__ = (
        CheckConstraint("left_contact_id < right_contact_id", name="ck_identity_link_ordered"),
        Index("ix_identity_link_left", "workspace_id", "left_contact_id"),
        Index("ix_identity_link_right", "workspace_id", "right_contact_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    left_contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    right_contact_id: Mapped[UUID] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"))
    left_thread_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    right_thread_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    left_binding: Mapped[str] = mapped_column(String(64))
    right_binding: Mapped[str] = mapped_column(String(64))
    left_proof_id: Mapped[UUID | None] = mapped_column()
    right_proof_id: Mapped[UUID | None] = mapped_column()
    challenge_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
