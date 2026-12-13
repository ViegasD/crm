"""Keep restored copies of withdrawn attachment keys inaccessible."""

from alembic import op
import sqlalchemy as sa

revision = "202612120033"
down_revision = "202612120032"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "privacy_restore_file_blocks",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.CheckConstraint("fingerprint ~ '^[a-f0-9]{64}$'", name="ck_privacy_restore_file_fingerprint"),
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM privacy_restore_file_blocks LIMIT 1")):
        raise RuntimeError("Retain restored privacy file blocks during rollback.")
    op.drop_table("privacy_restore_file_blocks")
