"""Persist group tasks tied to a participant's inbound message."""

from alembic import op

from app.models.commercial import GroupTask


revision = "202612110015"
down_revision = "202612110014"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TYPE conveventtype ADD VALUE IF NOT EXISTS 'group_task_changed'")
    GroupTask.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.execute("DELETE FROM conversation_events WHERE type::text = 'group_task_changed'")
    GroupTask.__table__.drop(op.get_bind(), checkfirst=True)
    # Keep the unused PostgreSQL enum label to avoid rebuilding conversation_events.
