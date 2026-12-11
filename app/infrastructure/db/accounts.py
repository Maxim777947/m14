"""Транзакции регистрации и чтения аккаунта в PostgreSQL."""

from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.auth import TRIAL_DURATION, Account, Plan, TelegramIdentity
from app.infrastructure.db.models import Subscription, User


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
