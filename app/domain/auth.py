"""Данные пользователя и правила пробной подписки."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

TRIAL_DURATION = timedelta(days=5)


class Plan(StrEnum):
    """Тарифы подписки."""

    TRIAL = "trial"
    PAID = "paid"
    START = "start"
    BUSINESS = "business"
    PRO = "pro"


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


@dataclass(frozen=True, slots=True)
class AccountUsage:
    """Подписка и использованные ответы владельца аккаунта."""

    plan: Plan | None
    subscription_expires_at: datetime | None
    subscription_days_remaining: int | None
    replies_used: int
    replies_limit: int | None = None
    monthly_ai_replies_left: int = 0
    bonus_ai_replies_left: int = 0
    subscription_status: str = "expired"
