"""Persist scoped reputation reviews and their publication history."""

from alembic import op

from app.models.reputation import ReputationGoogleLocation, ReputationReply, ReputationReview

revision = "202612100012"
down_revision = "202612100011"
branch_labels = None
depends_on = None

TABLES = (ReputationGoogleLocation.__table__, ReputationReview.__table__, ReputationReply.__table__)


def upgrade():
    for table in TABLES:
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    for table in reversed(TABLES):
        table.drop(op.get_bind(), checkfirst=True)
