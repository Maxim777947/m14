"""Транзакции регистрации и чтения аккаунта в PostgreSQL."""

from datetime import UTC, datetime
from math import ceil

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.auth import TRIAL_DURATION, Account, AccountUsage, Plan, TelegramIdentity
from app.infrastructure.db.models import Feedback, Product, Shop, Subscription, User


class PostgresAccounts:
    """Реализует атомарную регистрацию с единственной пробной подпиской."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Получить фабрику сессий."""
        self._sessions = sessions

    async def get_or_register(self, identity: TelegramIdentity) -> int:
        """Обновить Telegram-профиль или создать его вместе с trial."""
        async with self._sessions.begin() as session:
            user_insert = insert(User).values(
                telegram_id=identity.id, username=identity.username, first_name=identity.first_name
            )
            user_id = (
                await session.execute(
                    user_insert.on_conflict_do_nothing(index_elements=[User.telegram_id]).returning(User.id)
                )
            ).scalar_one_or_none()
            if user_id is not None:
                now = datetime.now(UTC)
                session.add(
                    Subscription(user_id=user_id, plan=Plan.TRIAL, starts_at=now, expires_at=now + TRIAL_DURATION)
                )
                return user_id

            user_update = (
                update(User)
                .where(User.telegram_id == identity.id)
                .values(username=identity.username, first_name=identity.first_name)
                .returning(User.id)
            )
            return (await session.execute(user_update)).scalar_one()

    async def get(self, user_id: int) -> Account | None:
        """Вернуть доменный профиль пользователя по первичному ключу."""
        async with self._sessions() as session:
            user = await session.get(User, user_id)
            return Account(user.id, user.telegram_id, user.username, user.first_name) if user else None

    async def get_usage(self, user_id: int) -> AccountUsage | None:
        """Прочитать подписку и число ответов с начала месяца UTC."""
        now = datetime.now(UTC)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        replies = (
            select(func.count(Feedback.id))
            .join(Product, Product.id == Feedback.product_id)
            .join(Shop, Shop.id == Product.shop_id)
            .where(Shop.user_id == user_id, Feedback.replied_at >= month_start)
            .scalar_subquery()
        )
        query = (
            select(Subscription.plan, Subscription.expires_at, replies)
            .select_from(User)
            .outerjoin(Subscription, Subscription.user_id == User.id)
            .where(User.id == user_id)
        )
        async with self._sessions() as session:
            row = (await session.execute(query)).one_or_none()
        if row is None:
            return None
        plan, expires_at, replies_used = row
        remaining = max(0, ceil((expires_at - now).total_seconds() / 86400)) if expires_at is not None else None
        return AccountUsage(Plan(plan) if plan is not None else None, expires_at, remaining, replies_used)
