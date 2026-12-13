"""Create the workspace data subject request workflow."""

from alembic import op
import sqlalchemy as sa


revision = "202612100008"
down_revision = "202612100007"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("privacy_subjects"):
        op.create_table(
            "privacy_subjects",
            sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("contact_id", sa.Uuid(), primary_key=True),
            sa.Column("consent", sa.String(12), nullable=False),
            sa.Column("retention_hold", sa.Boolean(), nullable=False),
            sa.Column("anonymized_at", sa.DateTime(timezone=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.CheckConstraint("consent IN ('unrecorded', 'granted', 'withdrawn')", name="ck_privacy_subject_consent"),
        )
    if not inspector.has_table("privacy_requests"):
        op.create_table(
            "privacy_requests",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("workspace_id", sa.Uuid(), nullable=False),
            sa.Column("contact_id", sa.Uuid(), nullable=False),
            sa.Column("kind", sa.String(12), nullable=False),
            sa.Column("status", sa.String(12), nullable=False),
            sa.Column("created_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("verified_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("verified_at", sa.DateTime(timezone=True)),
            sa.Column("closed_at", sa.DateTime(timezone=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(
                ("workspace_id", "contact_id"), ("privacy_subjects.workspace_id", "privacy_subjects.contact_id"),
                name="fk_privacy_request_subject", ondelete="CASCADE",
            ),
            sa.CheckConstraint("kind IN ('export', 'anonymize')", name="ck_privacy_request_kind"),
            sa.CheckConstraint("status IN ('pending', 'verified', 'completed', 'rejected')",
                               name="ck_privacy_request_status"),
        )
        op.create_index("ix_privacy_requests_workspace_created", "privacy_requests", ["workspace_id", "created_at", "id"])


def downgrade():
    op.drop_table("privacy_requests")
    op.drop_table("privacy_subjects")
