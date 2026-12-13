"""Add workspace sales stages, leads and internal demands."""

from alembic import op
import sqlalchemy as sa


revision = "202612100002"
down_revision = "202612100001"
branch_labels = None
depends_on = None


def _timestamps():
    return (
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def _conversation_record():
    return (
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "conversation_id", sa.Uuid(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        *_timestamps(),
    )


def upgrade():
    # The historical root migration can create today's ORM tables on a fresh database.
    op.create_table(
        "lead_stages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("workspace_id", "id", name="uq_lead_stages_scope"),
        sa.CheckConstraint("position >= 0", name="ck_lead_stages_position"),
        if_not_exists=True,
    )
    op.create_index(
        "uq_lead_stages_workspace_name", "lead_stages", ["workspace_id", sa.text("lower(name)")],
        unique=True, if_not_exists=True,
    )
    op.create_table(
        "leads",
        *_conversation_record(),
        sa.Column("stage_id", sa.Uuid(), nullable=False),
        sa.Column("interest_value_cents", sa.BigInteger()),
        sa.Column("source", sa.String(100), nullable=False),
        sa.Column("next_action", sa.String(255)),
        sa.Column("next_action_due_at", sa.DateTime(timezone=True)),
        sa.Column("quote", sa.Text()),
        sa.Column("outcome", sa.String(12), nullable=False),
        sa.Column("outcome_at", sa.DateTime(timezone=True)),
        sa.Column("loss_reason", sa.String(500)),
        sa.UniqueConstraint("conversation_id", name="uq_leads_conversation"),
        sa.ForeignKeyConstraint(
            ("workspace_id", "stage_id"),
            ("lead_stages.workspace_id", "lead_stages.id"),
            name="fk_leads_stage_scope",
        ),
        sa.CheckConstraint("interest_value_cents >= 0", name="ck_leads_interest_value"),
        sa.CheckConstraint("outcome IN ('open', 'won', 'lost')", name="ck_leads_outcome"),
        sa.CheckConstraint("(outcome = 'open') = (outcome_at IS NULL)", name="ck_leads_outcome_at"),
        sa.CheckConstraint(
            "(outcome = 'lost' AND loss_reason IS NOT NULL AND length(btrim(loss_reason)) > 0)"
            " OR (outcome <> 'lost' AND loss_reason IS NULL)",
            name="ck_leads_loss_reason",
        ),
        if_not_exists=True,
    )
    op.create_index("ix_leads_workspace_stage", "leads", ["workspace_id", "stage_id"], if_not_exists=True)
    op.create_index("ix_leads_workspace_outcome_at", "leads", ["workspace_id", "outcome_at"], if_not_exists=True)
    op.create_table(
        "demands",
        *_conversation_record(),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("conversation_id", name="uq_demands_conversation"),
        sa.CheckConstraint(
            "status IN ('open', 'in_progress', 'done', 'cancelled')",
            name="ck_demands_status",
        ),
        if_not_exists=True,
    )
    op.create_index("ix_demands_workspace_status", "demands", ["workspace_id", "status"], if_not_exists=True)


def downgrade():
    op.drop_table("demands")
    op.drop_table("leads")
    op.drop_table("lead_stages")
