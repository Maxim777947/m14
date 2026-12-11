"""Данные пользователя и правила пробной подписки."""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

TRIAL_DURATION = timedelta(days=5)


class Plan(StrEnum):
    """Тарифы подписки."""

    TRIAL = "trial"
    PAID = "paid"


@dataclass(frozen=True, slots=True)
class TelegramIdentity:
    """Профиль из доверенного Telegram update."""

    id: int
    username: str | None
    first_name: str


@dataclass(frozen=True, slots=True)
class Account:
    """Пользователь приложения."""

    id: int
    telegram_id: int
    username: str | None
    first_name: str
