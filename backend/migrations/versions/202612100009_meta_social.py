"""Workspace-specific Meta social channel routing and public reply review."""

from alembic import op

from app.models.meta_social import MetaPublicReply, MetaSocialBinding

revision = "202612100009"
down_revision = "202612100008"
branch_labels = None
depends_on = None


def upgrade():
    for model in (MetaSocialBinding, MetaPublicReply):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in (MetaPublicReply, MetaSocialBinding):
        model.__table__.drop(op.get_bind(), checkfirst=True)
