"""Keep Reclame AQUI moderation requests durable across retries."""

from alembic import op
import sqlalchemy as sa

revision = "202612120031"
down_revision = "202612120030"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reputation_moderation_requests",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("review_id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("reason", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_requested_at", sa.DateTime(timezone=True)),
        sa.Column("failure_code", sa.String(48)),
        sa.ForeignKeyConstraint(
            ("workspace_id", "review_id"), ("reputation_reviews.workspace_id", "reputation_reviews.id"),
            name="fk_reputation_moderation_workspace_review", ondelete="CASCADE",
        ),
        sa.CheckConstraint("reason BETWEEN 1 AND 9999", name="ck_reputation_moderation_reason"),
        sa.CheckConstraint(
            "status IN ('sending', 'submitted', 'uncertain', 'observed', 'rejected', 'not_seen_confirmed')",
            name="ck_reputation_moderation_status",
        ),
    )
    op.create_index(
        "ix_reputation_moderation_review_time", "reputation_moderation_requests",
        ["workspace_id", "review_id", "requested_at", "request_id"],
    )


def downgrade():
    op.drop_table("reputation_moderation_requests")
