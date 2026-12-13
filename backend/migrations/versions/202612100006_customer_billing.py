"""Link customer invoices to verified contacts within the CRM workspace."""

from alembic import op

from app.models.customer_billing import BillingCustomer, CustomerBillingConnection, CustomerInvoice

revision = "202612100006"
down_revision = "202612100005"
branch_labels = None
depends_on = None


def upgrade():
    for model in (CustomerBillingConnection, BillingCustomer, CustomerInvoice):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in (CustomerInvoice, BillingCustomer, CustomerBillingConnection):
        model.__table__.drop(op.get_bind(), checkfirst=True)
