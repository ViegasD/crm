"""Persist a short-lived device handoff for each verified webchat session."""

from alembic import op

from app.models.webchat_continuity import WebchatDeviceHandoff


revision = "202612120022"
down_revision = "202612120021"
branch_labels = None
depends_on = None


def upgrade():
    WebchatDeviceHandoff.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    WebchatDeviceHandoff.__table__.drop(op.get_bind(), checkfirst=True)
