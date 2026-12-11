"""Токены доступа JWT."""

from datetime import UTC, datetime, timedelta

import jwt
from jwt.exceptions import InvalidTokenError


class JwtAccessTokens:
    """Выпускает и валидирует JWT для HTTP API."""

    def __init__(self, secret: str, ttl: int) -> None:
        """Задать ключ подписи и срок действия токена."""
        self._secret = secret
        self._ttl = ttl

    def issue(self, user_id: int) -> str:
        """Подписать токен с ID пользователя и сроком действия."""
        now = datetime.now(UTC)
        return jwt.encode(
            {"sub": str(user_id), "iat": now, "exp": now + timedelta(seconds=self._ttl), "iss": "m14"},
            self._secret,
            algorithm="HS256",
        )

    def subject(self, token: str) -> int | None:
        """Извлечь ID пользователя после проверки подписи, издателя и срока."""
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=["HS256"],
                issuer="m14",
                options={"require": ["sub", "iat", "exp", "iss"]},
            )
            user_id = int(claims["sub"])
        except (InvalidTokenError, ValueError):
            return None
        return user_id if 0 < user_id < 2**63 else None
