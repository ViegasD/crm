"""Persist retryable removal of attachments on privacy requests."""

from alembic import op
from sqlalchemy import text

from app.models.privacy import PrivacyAttachmentPurge

revision = "202612120028"
down_revision = "202612120027"
branch_labels = None
depends_on = None


def _request_status(values):
    op.drop_constraint("ck_privacy_request_status", "privacy_requests", type_="check")
    op.create_check_constraint("ck_privacy_request_status", "privacy_requests", f"status IN ({values})")


def upgrade():
    _request_status("'pending', 'verified', 'erasing', 'completed', 'rejected'")
    PrivacyAttachmentPurge.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    # Outstanding locators and tombstones must survive any code-only rollback.
    if op.get_bind().scalar(text("SELECT 1 FROM privacy_attachment_purges LIMIT 1")):
        raise RuntimeError("Privacy attachment removal history exists. Preserve this schema during rollback.")
    PrivacyAttachmentPurge.__table__.drop(op.get_bind(), checkfirst=True)
    _request_status("'pending', 'verified', 'completed', 'rejected'")
