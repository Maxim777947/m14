"""Add review inbox, routing settings, AI usage and report history."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the feedback workflow storage without changing legacy feedback records."""
    op.add_column("subscriptions", sa.Column("ai_period", sa.Date()))
    op.add_column("subscriptions", sa.Column("ai_used", sa.Integer(), server_default="0", nullable=False))
    op.add_column("products", sa.Column("marketplace_sku", sa.String(128)))
    op.add_column("products", sa.Column("category", sa.String(255)))
    op.add_column("products", sa.Column("characteristics", JSONB(), server_default="{}", nullable=False))
    op.create_table(
        "review_policies",
        sa.Column("shop_id", sa.BigInteger(), sa.ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("settings", JSONB(), nullable=False),
    )
    op.create_table(
        "reviews",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("shop_id", sa.BigInteger(), sa.ForeignKey("shops.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_id", sa.String(128), nullable=False),
        sa.Column("type", sa.String(12), nullable=False),
        sa.Column("product_ref", sa.String(128), nullable=False),
        sa.Column("article", sa.String(255), nullable=False),
        sa.Column("product_name", sa.String(255), nullable=False),
        sa.Column("buyer", sa.String(255), nullable=False),
        sa.Column("rating", sa.SmallInteger()),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("pros", sa.Text(), nullable=False),
        sa.Column("cons", sa.Text(), nullable=False),
        sa.Column("returned", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(24), server_default="new", nullable=False),
        sa.Column("draft", sa.Text()),
        sa.Column("routing", sa.String(16)),
        sa.Column("error", sa.Text()),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("generation_started_at", sa.DateTime(timezone=True)),
        sa.Column("sending_at", sa.DateTime(timezone=True)),
        sa.Column("simulated", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("shop_id", "external_id", "type"),
        sa.CheckConstraint(
            "(type = 'review' AND rating IS NOT NULL AND rating BETWEEN 1 AND 5) "
            "OR (type = 'question' AND rating IS NULL)",
            name="type_rating",
        ),
    )
    op.create_index("ix_reviews_received_at", "reviews", ["received_at"])
    op.create_index("ix_reviews_status", "reviews", ["status"])
    op.create_table(
        "review_reports",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("shop_id", sa.BigInteger(), sa.ForeignKey("shops.id", ondelete="CASCADE"), nullable=False),
        sa.Column("article", sa.String(255), nullable=False),
        sa.Column("period_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_to", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scheduled", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("result", JSONB()),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("shop_id", "article", "period_from", "period_to", "scheduled"),
    )
    op.create_table(
        "review_digests",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("mock", sa.Boolean(), primary_key=True),
    )


def downgrade() -> None:
    """Remove review settings, reports and workflow data."""
    for table in ("review_digests", "review_reports", "reviews", "review_policies"):
        op.drop_table(table)
    for column in ("characteristics", "category", "marketplace_sku"):
        op.drop_column("products", column)
    for column in ("ai_used", "ai_period"):
        op.drop_column("subscriptions", column)
