"""Bind an ERP service feed to one confirmed CRM conversation."""

from alembic import op
import sqlalchemy as sa

revision = "202612120030"
down_revision = "202612120029"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "erp_service_links",
        sa.Column("conversation_id", sa.Uuid(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_id", sa.Uuid(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_name", sa.String(120), nullable=False),
        sa.Column("external_ref", sa.String(100), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("publish_to_flow", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("status", sa.String(16)),
        sa.Column("observed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "(status IS NULL AND observed_at IS NULL) OR "
            "(status IS NOT NULL AND status IN ('unknown', 'operational', 'degraded', 'unavailable') "
            "AND observed_at IS NOT NULL AND isfinite(observed_at))",
            name="ck_erp_service_link_observation",
        ),
    )
    op.create_index("ix_erp_service_links_contact", "erp_service_links", ["workspace_id", "contact_id"])


def downgrade():
    op.drop_table("erp_service_links")
