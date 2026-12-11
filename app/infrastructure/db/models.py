"""Модели PostgreSQL для аккаунтов, магазинов, отзывов и платежей."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Метаданные с устойчивыми именами ограничений для Alembic."""

    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class User(Base):
    """Пользователь приложения, идентифицируемый по Telegram ID."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None] = mapped_column(String(32))
    first_name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Subscription(Base):
    """Текущая подписка пользователя."""

    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint("plan IN ('trial', 'paid')", name="plan"),
        CheckConstraint("expires_at > starts_at", name="period"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    plan: Mapped[str] = mapped_column(String(16))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ai_period: Mapped[date | None] = mapped_column(Date)
    ai_used: Mapped[int] = mapped_column(server_default="0")


class Shop(Base):
    """Магазин пользователя на маркетплейсе."""

    __tablename__ = "shops"
    __table_args__ = (
        UniqueConstraint("user_id", "marketplace", "external_id"),
        CheckConstraint("reviews_mode IN ('test', 'live')", name="reviews_mode"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    marketplace: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255))
    api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    api_key_masked: Mapped[str | None] = mapped_column(String(16))
    sandbox: Mapped[bool] = mapped_column(Boolean, server_default="false")
    reviews_mode: Mapped[str] = mapped_column(String(16), server_default="test")
    sync_status: Mapped[str] = mapped_column(String(16), server_default="idle")
    sync_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AutoReplyRule(Base):
    """Шаблон ответа на отзывы магазина с оценкой в заданном диапазоне."""

    __tablename__ = "auto_reply_rules"
    __table_args__ = (
        CheckConstraint("1 <= min_rating AND min_rating <= max_rating AND max_rating <= 5", name="rating"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    min_rating: Mapped[int] = mapped_column(SmallInteger, server_default="1")
    max_rating: Mapped[int] = mapped_column(SmallInteger, server_default="5")
    reply_template: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="true")


class Product(Base):
    """Товар из каталога магазина."""

    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("shop_id", "external_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255))
    article: Mapped[str] = mapped_column(String(255), server_default="")
    photo_url: Mapped[str | None] = mapped_column(Text)
    seo_keywords: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    marketplace_sku: Mapped[str | None] = mapped_column(String(128))
    category: Mapped[str | None] = mapped_column(String(255))
    characteristics: Mapped[dict[str, str]] = mapped_column(JSONB, server_default="{}")


class Feedback(Base):
    """Отзыв и отправленный на него ответ."""

    __tablename__ = "feedbacks"
    __table_args__ = (
        UniqueConstraint("product_id", "external_id"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="rating"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128))
    rating: Mapped[int] = mapped_column(SmallInteger)
    body: Mapped[str | None] = mapped_column(Text)
    reply: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Payment(Base):
    """Запись о платеже с суммой в минимальных единицах валюты."""

    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("provider", "external_id"), CheckConstraint("amount_minor > 0", name="amount"))

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(32))
    provider_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReviewPolicy(Base):
    """Routing and writing preferences for a seller's shop."""

    __tablename__ = "review_policies"

    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"), primary_key=True)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB)


class Review(Base):
    """An incoming marketplace review or product question and its response state."""

    __tablename__ = "reviews"
    __table_args__ = (
        UniqueConstraint("shop_id", "external_id", "type"),
        CheckConstraint(
            "(type = 'review' AND rating IS NOT NULL AND rating BETWEEN 1 AND 5) "
            "OR (type = 'question' AND rating IS NULL)",
            name="type_rating",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(12))
    product_ref: Mapped[str] = mapped_column(String(128))
    article: Mapped[str] = mapped_column(String(255))
    product_name: Mapped[str] = mapped_column(String(255))
    buyer: Mapped[str] = mapped_column(String(255))
    rating: Mapped[int | None] = mapped_column(SmallInteger)
    text: Mapped[str] = mapped_column(Text)
    pros: Mapped[str] = mapped_column(Text)
    cons: Mapped[str] = mapped_column(Text)
    returned: Mapped[bool] = mapped_column(Boolean, server_default="false")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(24), server_default="new", index=True)
    draft: Mapped[str | None] = mapped_column(Text)
    routing: Mapped[str | None] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generation_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sending_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    simulated: Mapped[bool] = mapped_column(Boolean, server_default="false")
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReviewReport(Base):
    """Saved analysis of negative reviews for a time window."""

    __tablename__ = "review_reports"
    __table_args__ = (UniqueConstraint("shop_id", "article", "period_from", "period_to", "scheduled"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    shop_id: Mapped[int] = mapped_column(ForeignKey("shops.id", ondelete="CASCADE"))
    article: Mapped[str] = mapped_column(String(255))
    period_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_to: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    scheduled: Mapped[bool] = mapped_column(Boolean)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReviewDigest(Base):
    """Per-account daily digest delivery marker."""

    __tablename__ = "review_digests"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    mock: Mapped[bool] = mapped_column(Boolean, primary_key=True)
