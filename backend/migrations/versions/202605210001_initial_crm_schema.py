"""initial CRM schema

Revision ID: 202605210001
Revises:
Create Date: 2026-05-21
"""

from alembic import op

from app.models import Base


revision = "202605210001"
down_revision = None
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


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind, checkfirst=True)
