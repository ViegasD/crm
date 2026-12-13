"""Require review of legacy flows before the first executable release."""

from alembic import op

revision = "202612100001"
down_revision = "202611110001"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE flows SET active = false WHERE active = true")


def downgrade():
    # The earlier flag was cosmetic. Restoring it could arm automation on re-upgrade.
    pass
