"""Store per-user authenticator state, recovery digests and login challenges."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "202612100004"
down_revision = "202612100003"
branch_labels = None
depends_on = None


def upgrade():
    # The initial CRM revision can create tables from current model metadata.
    if sa.inspect(op.get_bind()).has_table("user_two_factor"):
        return
    op.create_table(
        "user_two_factor",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("encrypted_secret", sa.Text),
        sa.Column("setup_expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_totp_step", sa.BigInteger),
        sa.Column("recovery_hashes", postgresql.JSONB, nullable=False),
        sa.Column("refresh_generation", postgresql.UUID(as_uuid=True)),
        sa.Column("challenge_digest", sa.String(64), unique=True),
        sa.Column("challenge_expires_at", sa.DateTime(timezone=True)),
        sa.Column("challenge_failures", sa.Integer, nullable=False),
        sa.Column("failed_attempts", sa.Integer, nullable=False),
        sa.Column("attempt_window_end", sa.DateTime(timezone=True)),
    )


def downgrade():
    op.drop_table("user_two_factor")
