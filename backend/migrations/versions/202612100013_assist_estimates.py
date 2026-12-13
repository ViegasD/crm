"""Preserve input-cache, audio duration, and per-run cost estimates."""

from alembic import op
import sqlalchemy as sa

revision = "202612100013"
down_revision = "202612100012"
branch_labels = None
depends_on = None

TABLE = "assist_runs"
COLUMNS = (
    ("cached_input_tokens", sa.Integer()), ("audio_seconds", sa.Numeric(12, 3)),
    ("estimated_cost_usd", sa.Numeric(18, 9)),
)


def upgrade():
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}
    for name, data_type in COLUMNS:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, data_type, nullable=True))


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column(TABLE, name)
