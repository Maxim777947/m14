"""Настройки API, бота и фонового обработчика."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Подключения и параметры авторизации из окружения или .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://m14:m14@localhost:5432/m14"
    redis_url: str = "redis://localhost:6379/0"
    bot_username: str = Field(default="", pattern=r"^(?:[A-Za-z0-9_]{5,32})?$")
    bot_token: SecretStr = SecretStr("")
    telegram_auth_ttl_seconds: int = Field(default=300, gt=0)
    jwt_secret: SecretStr = SecretStr("")
    jwt_ttl_seconds: int = Field(default=3600, gt=0)
    admin_username: str = "admin"
    admin_password: SecretStr = SecretStr("")
    admin_session_secret: SecretStr = SecretStr("")
    admin_https_only: bool = True
