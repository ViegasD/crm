"""Record verified Asaas payment facts for cadence reporting."""

import sqlalchemy as sa
from alembic import op


revision = "202612110018"
down_revision = "202612110017"
branch_labels = None
depends_on = None


def upgrade():
    # The earlier billing revision creates tables from the current model on fresh installs.
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("customer_invoices")}
    for column in (
        sa.Column("paid_on", sa.Date()),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("paid_amount_cents", sa.BigInteger()),
        sa.Column("payment_time_conflict", sa.Boolean(), nullable=False, server_default=sa.false()),
    ):
        if column.name not in existing:
            op.add_column("customer_invoices", column)


def downgrade():
    for column in ("payment_time_conflict", "paid_amount_cents", "paid_at", "paid_on"):
        op.drop_column("customer_invoices", column)
