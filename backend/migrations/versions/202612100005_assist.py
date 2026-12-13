"""Workspace knowledge, consent and inbox assistant usage."""

from alembic import op

from app.models.assist import AssistRun, AssistSettings, KnowledgeEntry

revision = "202612100005"
down_revision = "202612100004"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    for model in (AssistSettings, KnowledgeEntry, AssistRun):
        model.__table__.create(bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    for model in (AssistRun, KnowledgeEntry, AssistSettings):
        model.__table__.drop(bind, checkfirst=True)
