"""Configure opt-in commercial capture and replay-safe Webchat openings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "202612110017"
down_revision = "202612110016"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    site_columns = {column["name"] for column in inspector.get_columns("webchat_sites")}
    if "lead_stage_id" not in site_columns:
        op.add_column("webchat_sites", sa.Column("lead_stage_id", sa.Uuid()))
    if "lead_capture_fields" not in site_columns:
        op.add_column("webchat_sites", sa.Column("lead_capture_fields", JSONB, nullable=False,
                                                server_default=sa.text("'[]'::jsonb")))
    site_keys = {key["name"] for key in inspector.get_foreign_keys("webchat_sites")}
    if "fk_webchat_sites_lead_stage_scope" not in site_keys:
        op.create_foreign_key("fk_webchat_sites_lead_stage_scope", "webchat_sites", "lead_stages",
                              ["workspace_id", "lead_stage_id"], ["workspace_id", "id"])
    session_columns = {column["name"] for column in inspector.get_columns("webchat_sessions")}
    if "opening_fingerprint" not in session_columns:
        op.add_column("webchat_sessions", sa.Column("opening_fingerprint", sa.String(64)))


def downgrade():
    op.drop_column("webchat_sessions", "opening_fingerprint")
    op.drop_constraint("fk_webchat_sites_lead_stage_scope", "webchat_sites", type_="foreignkey")
    op.drop_column("webchat_sites", "lead_capture_fields")
    op.drop_column("webchat_sites", "lead_stage_id")
