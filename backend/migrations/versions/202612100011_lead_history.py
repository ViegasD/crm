"""Store lead transitions and the observed stage and attribution at closure."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "202612100011"
down_revision = "202612100010"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TYPE conveventtype ADD VALUE IF NOT EXISTS 'lead_state_changed'")
    if not any(column["name"] == "outcome_context" for column in sa.inspect(op.get_bind()).get_columns("leads")):
        op.add_column("leads", sa.Column("outcome_context", JSONB(), nullable=True))


def downgrade():
    op.execute("DELETE FROM conversation_events WHERE type = 'lead_state_changed'")
    op.drop_column("leads", "outcome_context")
    # Keep the unused PostgreSQL enum label to avoid rebuilding the conversation event table.
