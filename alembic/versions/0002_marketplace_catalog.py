"""Add marketplace credentials and catalog details."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("shops", sa.Column("api_key_encrypted", sa.Text()))
    op.add_column("shops", sa.Column("api_key_masked", sa.String(16)))
    op.add_column("shops", sa.Column("sandbox", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("shops", sa.Column("reviews_mode", sa.String(16), server_default="test", nullable=False))
    op.add_column("shops", sa.Column("sync_status", sa.String(16), server_default="idle", nullable=False))
    op.add_column("shops", sa.Column("sync_id", sa.String(32)))
    op.create_check_constraint(op.f("ck_shops_reviews_mode"), "shops", "reviews_mode IN ('test', 'live')")
    op.add_column("products", sa.Column("article", sa.String(255), server_default="", nullable=False))
    op.execute("UPDATE products SET article = external_id")
    op.add_column("products", sa.Column("photo_url", sa.Text()))
    op.add_column("products", sa.Column("seo_keywords", postgresql.JSONB(), server_default="[]", nullable=False))


def downgrade() -> None:
    for column in ("seo_keywords", "photo_url", "article"):
        op.drop_column("products", column)
    op.drop_constraint(op.f("ck_shops_reviews_mode"), "shops", type_="check")
    for column in ("sync_id", "sync_status", "reviews_mode", "sandbox", "api_key_masked", "api_key_encrypted"):
        op.drop_column("shops", column)
