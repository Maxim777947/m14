"""Интерфейсы хранилищ и токенов авторизации."""

from typing import Protocol

from app.domain.auth import Account, AccountUsage, TelegramIdentity


class Accounts(Protocol):
    """Хранилище пользователей."""

    async def get_or_register(self, identity: TelegramIdentity) -> int:
        """Вернуть ID пользователя, выдав trial при регистрации."""

    async def get(self, user_id: int) -> Account | None:
        """Получить пользователя по ID."""

    async def get_usage(self, user_id: int) -> AccountUsage | None:
        """Получить подписку и использованные ответы пользователя."""


class LoginStore(Protocol):
    """Хранилище одноразовых запросов на вход."""

    async def create(self, token: str, exchange_digest: str, ttl: int) -> bool:
        """Сохранить новый запрос, если ключ свободен."""

    async def claim(self, token: str, telegram_id: int) -> bool:
        """Закрепить запрос за аккаунтом Telegram."""

    async def confirm(self, token: str, telegram_id: int, user_id: int) -> bool:
        """Опубликовать ID зарегистрированного пользователя."""

    async def exchange(self, token: str, exchange_digest: str) -> tuple[str, int | None]:
        """Атомарно получить результат и погасить подтверждённый запрос."""


class AccessTokens(Protocol):
    """Выпуск и проверка токенов доступа."""

    def issue(self, user_id: int) -> str:
        """Выпустить токен для пользователя."""

    def subject(self, token: str) -> int | None:
        """Вернуть ID пользователя из действительного токена."""
