"""Payment events and consent-based invoice reminder schedules."""

from alembic import op

from app.models.customer_billing import InvoiceCadence, InvoiceNotice, InvoiceProviderEvent

revision = "202612100007"
down_revision = "202612100006"
branch_labels = None
depends_on = None


def upgrade():
    for model in (InvoiceCadence, InvoiceNotice, InvoiceProviderEvent):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in (InvoiceProviderEvent, InvoiceNotice, InvoiceCadence):
        model.__table__.drop(op.get_bind(), checkfirst=True)
