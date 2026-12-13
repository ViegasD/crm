"""Workspace-scoped data subject controls and request records."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class PrivacySubject(Base, TimestampMixin):
    __tablename__ = "privacy_subjects"
    __table_args__ = (
        CheckConstraint("consent IN ('unrecorded', 'granted', 'withdrawn')", name="ck_privacy_subject_consent"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    # Preserve the request history if legacy contact management removes the contact.
    contact_id: Mapped[UUID] = mapped_column(primary_key=True)
    consent: Mapped[str] = mapped_column(String(12), default="unrecorded")
    retention_hold: Mapped[bool] = mapped_column(Boolean, default=False)
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PrivacyRequest(Base, TimestampMixin):
    __tablename__ = "privacy_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ("workspace_id", "contact_id"), ("privacy_subjects.workspace_id", "privacy_subjects.contact_id"),
            name="fk_privacy_request_subject", ondelete="CASCADE",
        ),
        CheckConstraint("kind IN ('export', 'anonymize', 'group_erase')", name="ck_privacy_request_kind"),
        CheckConstraint("status IN ('pending', 'verified', 'erasing', 'completed', 'rejected')", name="ck_privacy_request_status"),
        Index("ix_privacy_requests_workspace_created", "workspace_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column()
    contact_id: Mapped[UUID] = mapped_column()
    kind: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(12), default="pending")
    created_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    verified_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PrivacyAttachmentPurge(Base, TimestampMixin):
    """Durable storage removal and a compact marker against future reuse."""

    __tablename__ = "privacy_attachment_purges"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="ck_privacy_attachment_purge_attempts"),
        CheckConstraint(
            "(encrypted_locator IS NOT NULL AND removed_at IS NULL)"
            " OR (encrypted_locator IS NULL AND removed_at IS NOT NULL)",
            name="ck_privacy_attachment_purge_locator",
        ),
        Index("ix_privacy_attachment_purge_request", "request_id"),
        Index("ix_privacy_attachment_purge_ready", "available_at", "request_id",
              postgresql_where=text("removed_at IS NULL")),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(ForeignKey("privacy_requests.id", ondelete="CASCADE"))
    encrypted_locator: Mapped[str | None] = mapped_column(Text)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)
    issue: Mapped[str | None] = mapped_column(String(32))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PrivacyRestoreFileBlock(Base):
    """Content-neutral key markers carried into a restored database."""

    __tablename__ = "privacy_restore_file_blocks"
    __table_args__ = (
        CheckConstraint("fingerprint ~ '^[a-f0-9]{64}$'", name="ck_privacy_restore_file_fingerprint"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
