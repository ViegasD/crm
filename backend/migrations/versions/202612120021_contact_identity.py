"""Add verified cross-channel contact links and their proof references."""

from alembic import op

from app.models.contact_identity import ContactIdentityLink

revision = "202612120021"
down_revision = "202612110020"
branch_labels = None
depends_on = None


def upgrade():
    ContactIdentityLink.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    ContactIdentityLink.__table__.drop(op.get_bind(), checkfirst=True)
