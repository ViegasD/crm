"""Persist queued attachment downloads for connected social channels."""

from alembic import op

from app.models.social_media import SocialMediaDownload

revision = "202612110020"
down_revision = "202612110018"
branch_labels = None
depends_on = None


def upgrade():
    SocialMediaDownload.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    SocialMediaDownload.__table__.drop(op.get_bind(), checkfirst=True)
