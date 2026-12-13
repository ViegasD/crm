"""Publish available service slots and persist verified bookings."""

from alembic import op

from app.models.service_booking import ServiceBookingRequest, ServiceBookingSlot

revision = "202612120026"
down_revision = "202612120025"
branch_labels = None
depends_on = None


def upgrade():
    ServiceBookingSlot.__table__.create(op.get_bind(), checkfirst=True)
    ServiceBookingRequest.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    ServiceBookingRequest.__table__.drop(op.get_bind(), checkfirst=True)
    ServiceBookingSlot.__table__.drop(op.get_bind(), checkfirst=True)
