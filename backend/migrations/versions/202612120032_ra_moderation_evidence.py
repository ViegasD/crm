"""Record whether a Reclame AQUI moderation request carried evidence."""

from alembic import op
import sqlalchemy as sa

revision = "202612120032"
down_revision = "202612120031"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reputation_moderation_requests",
                  sa.Column("has_evidence", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("reputation_moderation_requests", "has_evidence")
