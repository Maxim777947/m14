"""Сценарии входа, регистрации и проверки доступа."""

import re
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_urlsafe

from app.domain.auth import Account, AccountUsage, TelegramIdentity
from app.domain.ports import AccessTokens, Accounts, LoginStore

SECRET_PATTERN = r"^[A-Za-z0-9_-]{43}$"


@dataclass(frozen=True, slots=True)
class LoginRequest:
    """Ссылка для Telegram и секрет клиента, начавшего вход."""

    token: str
    exchange_secret: str
    telegram_url: str
    expires_in: int


@dataclass(frozen=True, slots=True)
class AuthService:
    """Оркестрация входа через Telegram."""

    accounts: Accounts
    logins: LoginStore
    bot_username: str
    login_ttl: int

    async def start(self) -> LoginRequest:
        """Создать запрос на вход с ограниченным сроком действия."""
        exchange_secret = token_urlsafe(32)
        exchange_digest = sha256(exchange_secret.encode()).hexdigest()
        while True:
            token = token_urlsafe(32)
            if await self.logins.create(token, exchange_digest, self.login_ttl):
                return LoginRequest(
                    token, exchange_secret, f"https://t.me/{self.bot_username}?start=auth_{token}", self.login_ttl
                )

    async def confirm(self, token: str, identity: TelegramIdentity) -> bool:
        """Привязать запрос к отправителю и зарегистрировать его при первом входе."""
        if not re.fullmatch(SECRET_PATTERN, token) or not await self.logins.claim(token, identity.id):
            return False
        user_id = await self.accounts.get_or_register(identity)
        return await self.logins.confirm(token, identity.id, user_id)


@dataclass(frozen=True, slots=True)
class SessionService:
    """Сценарии работы с токенами доступа."""

    accounts: Accounts
    tokens: AccessTokens
    logins: LoginStore

    async def exchange(self, token: str, exchange_secret: str) -> tuple[str, str | None]:
        """Погасить подтверждённый запрос и выпустить JWT."""
        state, user_id = await self.logins.exchange(token, sha256(exchange_secret.encode()).hexdigest())
        return state, self.tokens.issue(user_id) if user_id is not None else None

    async def current_account(self, token: str) -> Account | None:
        """Найти пользователя по действительному JWT."""
        user_id = self.tokens.subject(token)
        return await self.accounts.get(user_id) if user_id is not None else None

    async def current_usage(self, token: str) -> AccountUsage | None:
        """Прочитать подписку и использованные ответы по действительному JWT."""
        user_id = self.tokens.subject(token)
        return await self.accounts.get_usage(user_id) if user_id is not None else None
