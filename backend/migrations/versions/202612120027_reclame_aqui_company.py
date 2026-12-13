"""Add a scoped connection for the contracted Reclame AQUI API."""

from alembic import op

from app.models.reputation import ReputationReclameAquiCompany

revision = "202612120027"
down_revision = "202612120026"
branch_labels = None
depends_on = None


def _replace_check(providers):
    op.drop_constraint("ck_reputation_review_source", "reputation_reviews", type_="check")
    op.create_check_constraint(
        "ck_reputation_review_source", "reputation_reviews",
        "(source = 'manual' AND provider IN ('google_business', 'reclame_aqui') AND source_url IS NOT NULL)"
        f" OR (source = 'official_api' AND provider IN ({providers}) AND source_url IS NULL"
        " AND title IS NULL AND content IS NULL AND author_name IS NULL AND rating IS NULL"
        " AND reviewed_at IS NULL AND imported_by IS NULL)",
    )


def upgrade():
    ReputationReclameAquiCompany.__table__.create(op.get_bind(), checkfirst=True)
    _replace_check("'google_business', 'reclame_aqui'")


def downgrade():
    op.execute("DELETE FROM reputation_reviews WHERE source = 'official_api' AND provider = 'reclame_aqui'")
    _replace_check("'google_business'")
    ReputationReclameAquiCompany.__table__.drop(op.get_bind(), checkfirst=True)
