"""Allow a targeted group privacy request and a redacted task participant."""

from alembic import op
from sqlalchemy import text

revision = "202612120029"
down_revision = "202612120028"
branch_labels = None
depends_on = None


def _kinds(kinds):
    op.drop_constraint("ck_privacy_request_kind", "privacy_requests", type_="check")
    op.create_check_constraint("ck_privacy_request_kind", "privacy_requests", f"kind IN ({kinds})")


def upgrade():
    _kinds("'export', 'anonymize', 'group_erase'")
    op.alter_column("group_tasks", "participant_id", nullable=True)


def downgrade():
    pending = op.get_bind().scalar(text("SELECT 1 FROM privacy_requests WHERE kind = 'group_erase' LIMIT 1"))
    if pending:
        raise RuntimeError("Preserve group privacy requests during rollback.")
    op.alter_column("group_tasks", "participant_id", nullable=False)
    _kinds("'export', 'anonymize'")
