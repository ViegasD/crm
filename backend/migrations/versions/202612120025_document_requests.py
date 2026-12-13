"""Persist guided document requests and verified-upload receipts."""

from alembic import op

from app.models.document_request import DocumentRequest

revision = "202612120025"
down_revision = "202612120024"
branch_labels = None
depends_on = None


def upgrade():
    DocumentRequest.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    DocumentRequest.__table__.drop(op.get_bind(), checkfirst=True)
