"""Store campaigns and permission per verified WhatsApp number."""

from alembic import op

from app.models.campaign import Campaign, CampaignPermission, CampaignTarget


revision = "202612110016"
down_revision = "202612110015"
branch_labels = None
depends_on = None
TABLES = (Campaign.__table__, CampaignPermission.__table__, CampaignTarget.__table__)


def upgrade():
    for table in TABLES:
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    # A rolled-back sender would otherwise treat these as generic queued messages.
    op.execute("""
        UPDATE messages
        SET metadata = jsonb_set(
            jsonb_set(metadata, '{shared_whatsapp,state}', '"failed"'),
            '{delivery_status}', '"failed"'
        )
        WHERE metadata->'shared_whatsapp' ? 'campaign_id'
          AND metadata->'shared_whatsapp'->>'state' = 'queued'
    """)
    for table in reversed(TABLES):
        table.drop(op.get_bind(), checkfirst=True)
