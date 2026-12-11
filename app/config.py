"""Настройки API, бота и фонового обработчика."""

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Подключения и параметры авторизации из окружения или .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str | None = None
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
    shop_fernet_key: SecretStr = SecretStr("")
    marketplace_mock_mode: bool = False

    def shop_cipher(self) -> Fernet | None:
        """Прочитать общий ключ шифрования магазинов для API и Taskiq."""
        key = self.shop_fernet_key.get_secret_value()
        if not key:
            return None
        try:
            return Fernet(key.encode())
        except ValueError:
            raise ValueError("Укажите действительный SHOP_FERNET_KEY.") from None
