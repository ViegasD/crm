"""Persist the internal service agenda and verified webchat links."""

from alembic import op

from app.models.service_operations import InternalServiceStatus, ServiceAppointment, ServiceOperationEvent
from app.models.webchat_continuity import WebchatContinuity

revision = "202612110014"
down_revision = "202612100013"
branch_labels = None
depends_on = None
TABLES = (InternalServiceStatus.__table__, ServiceAppointment.__table__, ServiceOperationEvent.__table__, WebchatContinuity.__table__)


def upgrade():
    for table in TABLES:
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    for table in reversed(TABLES):
        table.drop(op.get_bind(), checkfirst=True)
