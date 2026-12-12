"""Add paid plans, rolling allowances and durable YooKassa payments."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

SUBSCRIPTION_COLUMNS = (
    ("monthly_ai_replies_left", sa.Integer(), None, True),
    ("monthly_ai_replies_limit", sa.Integer(), None, True),
    ("bonus_ai_replies_left", sa.Integer(), "0", False),
    ("next_credit_at", sa.DateTime(timezone=True), None, True),
    ("paid_month_kopecks", sa.Integer(), "0", False),
    ("sku_addon_slots", sa.Integer(), "0", False),
    ("sku_addon_expires_at", sa.DateTime(timezone=True), None, True),
    ("expired_at", sa.DateTime(timezone=True), None, True),
    ("expiry_notified_at", sa.DateTime(timezone=True), None, True),
    ("report_allowed_at", sa.DateTime(timezone=True), None, True),
)


def upgrade() -> None:
    op.drop_constraint(op.f("ck_subscriptions_plan"), "subscriptions", type_="check")
    op.create_check_constraint(
        op.f("ck_subscriptions_plan"), "subscriptions", "plan IN ('trial', 'paid', 'start', 'business', 'pro')"
    )
    for name, kind, default, nullable in SUBSCRIPTION_COLUMNS:
        op.add_column("subscriptions", sa.Column(name, kind, server_default=default, nullable=nullable))
    op.execute("UPDATE subscriptions SET expired_at = expires_at, expiry_notified_at = now() WHERE expires_at <= now()")
    offers = op.create_table(
        "billing_offers",
        sa.Column("code", sa.String(16), primary_key=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("price_kopecks", sa.Integer(), nullable=False),
        *(
            sa.Column(name, sa.Integer(), server_default="0", nullable=False)
            for name in ("shops", "sku", "scan_minutes", "credits", "report_hours", "discount_3",
                         "discount_6", "discount_12")
        ),
        sa.Column("report_export", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.CheckConstraint("kind IN ('plan','credits','sku')", name=op.f("ck_billing_offers_kind")),
        sa.CheckConstraint("price_kopecks BETWEEN 100 AND 100000000", name=op.f("ck_billing_offers_price")),
        sa.CheckConstraint(
            "discount_3 BETWEEN 0 AND 99 AND discount_6 BETWEEN 0 AND 99 AND discount_12 BETWEEN 0 AND 99",
            name=op.f("ck_billing_offers_discounts"),
        ),
        sa.CheckConstraint(
            "shops >= 0 AND sku >= 0 AND credits >= 0 AND scan_minutes >= 0 AND report_hours >= 0",
            name=op.f("ck_billing_offers_limits"),
        ),
    )
    op.bulk_insert(offers, [
        dict(code=code, kind="plan", title=title, price_kopecks=price, shops=shops, sku=sku,
             scan_minutes=scan, credits=credits, report_hours=hours, report_export=export,
             discount_3=5, discount_6=10, discount_12=15)
        for code, title, price, shops, sku, scan, credits, hours, export in (
            ("start", "Старт", 99000, 2, 20, 60, 300, 168, False),
            ("business", "Бизнес", 249000, 5, 100, 30, 1500, 24, False),
            ("pro", "Про / Агентство", 599000, 15, 500, 15, 5000, 24, True),
        )
    ])
    op.bulk_insert(offers, [
        dict(code="credits", kind="credits", title="Пакет ИИ-ответов", price_kopecks=49000, credits=500),
    ])
    op.bulk_insert(offers, [
        dict(code="sku", kind="sku", title="Слоты репрайсера", price_kopecks=79000, sku=50),
    ])
    op.create_table(
        "billing_payments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("yookassa_payment_id", sa.String(36), unique=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("offer_code", sa.String(16), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("months", sa.SmallInteger(), nullable=False),
        sa.Column("amount_kopecks", sa.Integer(), nullable=False),
        sa.Column("terms", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("confirmation_url", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('pending', 'succeeded', 'canceled')", name=op.f("ck_billing_payments_status")),
    )
    op.create_index("ix_billing_payments_user_id", "billing_payments", ["user_id"])
    op.create_index(
        "ix_billing_payments_pending_offer", "billing_payments", ["user_id", "kind"],
        unique=True, postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_table("billing_payments")
    op.drop_table("billing_offers")
    op.drop_constraint(op.f("ck_subscriptions_plan"), "subscriptions", type_="check")
    op.execute("UPDATE subscriptions SET plan = 'paid' WHERE plan IN ('start', 'business', 'pro')")
    op.create_check_constraint(op.f("ck_subscriptions_plan"), "subscriptions", "plan IN ('trial', 'paid')")
    for name, *_ in reversed(SUBSCRIPTION_COLUMNS):
        op.drop_column("subscriptions", name)
