"""stage 9 extras runtime tables

Revision ID: 202605220004
Revises: 202605220003
Create Date: 2026-05-22
"""

from alembic import op

from app.models import Base


revision = "202605220004"
down_revision = "202605220003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    deferred_tables = {
        "group_tasks", "campaigns", "campaign_targets", "campaign_permissions",
        "social_media_downloads", "contact_identity_links", "webchat_device_handoffs", "invoice_flow_permissions", "document_requests",
        "service_booking_slots", "service_booking_requests", "reputation_reclame_aqui_companies",
        "privacy_attachment_purges", "erp_service_links", "reputation_moderation_requests", "privacy_restore_file_blocks",
    }
    tables = [table for table in Base.metadata.sorted_tables if table.name not in deferred_tables]
    Base.metadata.create_all(bind=bind, tables=tables, checkfirst=True)

    op.execute(
        """
        ALTER TABLE conversations
        ADD COLUMN IF NOT EXISTS sla_policy_override_id UUID
        REFERENCES sla_policies(id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_conversations_sla_policy_override
        ON conversations (sla_policy_override_id)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_conversations_sla_policy_override")
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS sla_policy_override_id")
    op.execute("DROP TABLE IF EXISTS csat_surveys")
    op.execute("DROP TABLE IF EXISTS api_webhook_deliveries")
    op.execute("DROP TABLE IF EXISTS api_webhook_subscriptions")
    op.execute("DROP TABLE IF EXISTS notification_deliveries")
    op.execute("DROP TABLE IF EXISTS notification_channels")
    op.execute("DROP TABLE IF EXISTS idle_rules")
    op.execute("DROP TABLE IF EXISTS conversation_locks")
    op.execute("DROP TABLE IF EXISTS business_holidays")
