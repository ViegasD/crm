"""Add explicit webchat sites and anonymous resume sessions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "202612100003"
down_revision = "202612100002"
branch_labels = None
depends_on = None


def _timestamps():
    return (
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def upgrade():
    # Historical migrations can create registered ORM tables on fresh databases.
    op.create_table(
        "webchat_sites",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("channel_account_id", sa.Uuid(), sa.ForeignKey("channel_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("display_name", sa.String(100), nullable=False),
        sa.Column("allowed_origins", JSONB(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_timestamps(),
        if_not_exists=True,
    )
    op.create_index("ix_webchat_sites_workspace", "webchat_sites", ["workspace_id"], if_not_exists=True)
    op.create_table(
        "webchat_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("site_id", sa.Uuid(), sa.ForeignKey("webchat_sites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_id", sa.Uuid(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("token_hash", name="uq_webchat_sessions_token_hash"),
        sa.UniqueConstraint("conversation_id", name="uq_webchat_sessions_conversation"),
        if_not_exists=True,
    )
    op.create_index("ix_webchat_sessions_site", "webchat_sessions", ["site_id"], if_not_exists=True)
    op.create_table(
        "webchat_rate_buckets",
        sa.Column("site_id", sa.Uuid(), sa.ForeignKey("webchat_sites.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hits", sa.Integer(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    op.drop_table("webchat_rate_buckets")
    op.drop_table("webchat_sessions")
    op.drop_table("webchat_sites")
