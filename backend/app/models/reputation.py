"""Workspace review records and the durable public reply workflow."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, gen_uuid


class ReputationGoogleLocation(Base, TimestampMixin):
    __tablename__ = "reputation_google_locations"

    # A location belongs to one workspace even after its credentials are removed.
    location_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(String(32))
    encrypted_credentials: Mapped[str | None] = mapped_column(Text)


class ReputationReclameAquiCompany(Base, TimestampMixin):
    __tablename__ = "reputation_reclame_aqui_companies"

    company_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    name: Mapped[str | None] = mapped_column(String(240))
    encrypted_credentials: Mapped[str | None] = mapped_column(Text)


class ReputationReview(Base, TimestampMixin):
    __tablename__ = "reputation_reviews"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_reputation_review_workspace_id"),
        UniqueConstraint(
            "workspace_id", "provider", "source", "source_account", "external_id",
            name="uq_reputation_review_source",
        ),
        CheckConstraint(
            "(source = 'manual' AND provider IN ('google_business', 'reclame_aqui') AND source_url IS NOT NULL)"
            " OR (source = 'official_api' AND provider IN ('google_business', 'reclame_aqui') AND source_url IS NULL"
            " AND title IS NULL AND content IS NULL AND author_name IS NULL AND rating IS NULL"
            " AND reviewed_at IS NULL AND imported_by IS NULL)",
            name="ck_reputation_review_source",
        ),
        CheckConstraint(
            "rating IS NULL OR (provider = 'google_business' AND rating BETWEEN 1 AND 5)"
            " OR (provider = 'reclame_aqui' AND rating BETWEEN 0 AND 10)",
            name="ck_reputation_review_rating",
        ),
        Index("ix_reputation_reviews_inbox", "workspace_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=gen_uuid)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(20))
    source: Mapped[str] = mapped_column(String(16))
    source_account: Mapped[str] = mapped_column(String(128))
    external_id: Mapped[str] = mapped_column(String(512))
    source_url: Mapped[str | None] = mapped_column(String(2048))
    title: Mapped[str | None] = mapped_column(String(240))
    content: Mapped[str | None] = mapped_column(Text)
    author_name: Mapped[str | None] = mapped_column(String(240))
    rating: Mapped[int | None]
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    imported_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class ReputationReply(Base, TimestampMixin):
    __tablename__ = "reputation_replies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "review_id"], ["reputation_reviews.workspace_id", "reputation_reviews.id"],
            ondelete="CASCADE", name="fk_reputation_reply_workspace_review",
        ),
        CheckConstraint(
            "status IN ('draft', 'approved', 'publishing', 'unknown', 'failed',"
            " 'submitted', 'published', 'provider_rejected', 'published_manually')",
            name="ck_reputation_reply_status",
        ),
    )

    review_id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID]
    revision: Mapped[UUID] = mapped_column(default=gen_uuid)
    author_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    publication_requested_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="draft")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publication_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None] = mapped_column(String(40))


class ReputationModerationRequest(Base):
    __tablename__ = "reputation_moderation_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "review_id"], ["reputation_reviews.workspace_id", "reputation_reviews.id"],
            name="fk_reputation_moderation_workspace_review", ondelete="CASCADE",
        ),
        CheckConstraint("reason BETWEEN 1 AND 9999", name="ck_reputation_moderation_reason"),
        CheckConstraint(
            "status IN ('sending', 'submitted', 'uncertain', 'observed', 'rejected', 'not_seen_confirmed')",
            name="ck_reputation_moderation_status",
        ),
        Index("ix_reputation_moderation_review_time", "workspace_id", "review_id", "requested_at", "request_id"),
    )

    workspace_id: Mapped[UUID]
    review_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reason: Mapped[int]
    fingerprint: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None] = mapped_column(String(48))
    has_evidence: Mapped[bool] = mapped_column(Boolean, server_default=false())
