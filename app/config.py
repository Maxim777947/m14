"""Настройки API, бота и фонового обработчика."""

from typing import Literal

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
    review_ai_provider: Literal["openai", "deepseek", "yandex"] = "openai"
    review_ai_key: SecretStr = SecretStr("")
    review_ai_base_url: str = ""
    review_ai_model: str = ""
    review_ai_project: str = ""
    review_trial_limit: int = Field(default=50, ge=0)
    review_paid_limit: int = Field(default=1000, ge=0)
    ozon_review_interval: float = Field(default=1.0, ge=0.1)
    yookassa_shop_id: str = ""
    yookassa_secret_key: SecretStr = SecretStr("")
    yookassa_return_url: str = ""
    yookassa_send_receipt: bool = False
    yookassa_vat_code: int = Field(default=1, ge=1, le=12)

    def shop_cipher(self) -> Fernet | None:
        """Прочитать общий ключ шифрования магазинов для API и Taskiq."""
        key = self.shop_fernet_key.get_secret_value()
        if not key:
            return None
        try:
            return Fernet(key.encode())
        except ValueError:
            raise ValueError("Укажите действительный SHOP_FERNET_KEY.") from None
