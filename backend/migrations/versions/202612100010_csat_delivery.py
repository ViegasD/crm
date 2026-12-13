"""Distinguish historical CSAT rows that lacked provider confirmation."""

from alembic import op

revision = "202612100010"
down_revision = "202612100009"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE csat_surveys SET delivery_status = 'unverified' WHERE delivery_status = 'sent' AND responded_at IS NULL")


def downgrade():
    op.execute("UPDATE csat_surveys SET delivery_status = 'sent' WHERE delivery_status = 'unverified'")
