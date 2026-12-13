"""Record exact authorization for a single invoice in a WhatsApp flow."""

from alembic import op

from app.models.customer_billing import InvoiceFlowPermission

revision = "202612120023"
down_revision = "202612120022"
branch_labels = None
depends_on = None


def upgrade():
    InvoiceFlowPermission.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    InvoiceFlowPermission.__table__.drop(op.get_bind(), checkfirst=True)
