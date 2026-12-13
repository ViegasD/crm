"""Allow multiple demands while retaining each conversation's legacy primary."""

from alembic import op
import sqlalchemy as sa


revision = "202612120024"
down_revision = "202612120023"
branch_labels = None
depends_on = None


def upgrade():
    # Historical revisions may already have created Demand from current ORM metadata.
    op.execute("""
        ALTER TABLE demands
            ADD COLUMN IF NOT EXISTS is_primary boolean NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS idempotency_key uuid,
            ADD COLUMN IF NOT EXISTS request_fingerprint varchar(64)
    """)
    op.execute("""
        WITH primary_candidates AS (
            SELECT DISTINCT ON (workspace_id, conversation_id) id, is_primary
            FROM demands
            ORDER BY workspace_id, conversation_id, is_primary DESC, created_at, id
        )
        UPDATE demands
        SET is_primary = true
        FROM primary_candidates
        WHERE demands.id = primary_candidates.id AND NOT primary_candidates.is_primary
    """)
    op.create_index(
        "uq_demands_primary_conversation", "demands", ["workspace_id", "conversation_id"],
        unique=True, postgresql_where=sa.text("is_primary IS TRUE"), if_not_exists=True,
    )
    op.create_index(
        "ix_demands_conversation", "demands", ["workspace_id", "conversation_id", "created_at", "id"],
        if_not_exists=True,
    )
    inspector = sa.inspect(op.get_bind())
    if not any(item["name"] == "uq_demands_idempotency_key" for item in inspector.get_unique_constraints("demands")):
        op.create_unique_constraint(
            "uq_demands_idempotency_key", "demands", ["workspace_id", "conversation_id", "idempotency_key"],
        )
    if not any(item["name"] == "ck_demands_idempotency_pair" for item in inspector.get_check_constraints("demands")):
        op.create_check_constraint(
            "ck_demands_idempotency_pair", "demands", "(idempotency_key IS NULL) = (request_fingerprint IS NULL)",
        )
    op.execute("ALTER TABLE demands DROP CONSTRAINT IF EXISTS uq_demands_conversation")


def downgrade():
    op.execute("LOCK TABLE demands IN ACCESS EXCLUSIVE MODE")
    duplicates = op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM demands GROUP BY conversation_id HAVING count(*) > 1)
    """))
    if duplicates:
        raise RuntimeError("Cannot downgrade multiple demands without losing demand records.")
    op.create_unique_constraint("uq_demands_conversation", "demands", ["conversation_id"])
    op.drop_constraint("ck_demands_idempotency_pair", "demands", type_="check")
    op.drop_constraint("uq_demands_idempotency_key", "demands", type_="unique")
    op.drop_index("uq_demands_primary_conversation", table_name="demands")
    op.drop_index("ix_demands_conversation", table_name="demands")
    op.drop_column("demands", "request_fingerprint")
    op.drop_column("demands", "idempotency_key")
    op.drop_column("demands", "is_primary")
