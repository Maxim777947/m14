"""Защищённая админ-панель пользователей и подписок."""

from datetime import UTC
from decimal import Decimal
from re import fullmatch
from secrets import compare_digest

from fastapi import FastAPI, Request
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from wtforms import Field
from wtforms.widgets import TextInput

from app.application.billing import rubles
from app.domain.auth import Plan
from app.infrastructure.db.models import BillingOffer, BillingPayment


class RublePriceField(Field):
    """Edit a ruble amount while passing integer kopecks to SQLAdmin."""

    widget = TextInput()

    def _value(self) -> str:
        if self.raw_data:
            return self.raw_data[0]
        return rubles(self.data).replace(".", ",") if self.data is not None else ""

    def process_formdata(self, valuelist: list[str]) -> None:
        if not valuelist:
            return
        value = valuelist[0].strip()
        if not fullmatch(r"[0-9]{1,7}(?:[.,][0-9]{1,2})?", value):
            raise ValueError("Укажите цену в рублях, например 990 или 990,50.")
        amount = Decimal(value.replace(",", "."))
        if not 1 <= amount <= 1_000_000:
            raise ValueError("Цена должна быть от 1 до 1 000 000 ₽.")
        self.data = int(amount * 100)


def format_ruble_amount(model: BillingOffer | BillingPayment, attribute: str) -> str:
    return f"{rubles(getattr(model, attribute)).replace('.', ',')} ₽"


class AdminAuth(AuthenticationBackend):
    """Отдельная сессия администратора с учётными данными из окружения."""

    def __init__(self, username: str, password: str, secret: str, https_only: bool) -> None:
        """Настроить подписанную cookie-сессию SQLAdmin."""
        super().__init__(secret, session_cookie="m14_admin", path="/admin", max_age=3600, https_only=https_only)
        self._username = username.encode()
        self._password = password.encode()

    async def login(self, request: Request) -> bool:
        """Проверить административные учётные данные."""
        async with request.form() as form:
            username_matches = compare_digest(str(form.get("username", "")).encode(), self._username)
            password_matches = compare_digest(str(form.get("password", "")).encode(), self._password)
        if username_matches and password_matches:
            request.session.clear()
            request.session["user_id"] = self._username.decode()
            return True
        return False

    async def logout(self, request: Request) -> bool:
        """Завершить административную сессию."""
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        """Проверить сессию перед открытием страницы админ-панели."""
        return request.session.get("user_id") == self._username.decode()


def mount_admin(
    app: FastAPI,
    engine: AsyncEngine,
    auth: AdminAuth,
    user_model: type[DeclarativeBase],
    subscription_model: type[DeclarativeBase],
) -> None:
    """Зарегистрировать страницы просмотра пользователей и управления подписками."""

    class UsersView(ModelView, model=user_model):
        """Список пользователей и поиск по имени Telegram."""

        name = "Пользователь"
        name_plural = "Пользователи"
        column_list = ["id", "telegram_id", "username", "first_name", "created_at"]
        column_searchable_list = ["username", "first_name"]
        can_create = can_edit = can_delete = can_export = False

    class SubscriptionsView(ModelView, model=subscription_model):
        """Список подписок с редактированием тарифа и срока действия."""

        name = "Подписка"
        name_plural = "Подписки"
        column_list = ["id", "user_id", "plan", "starts_at", "expires_at"]
        column_sortable_list = ["id", "user_id", "expires_at"]
        form_columns = [
            "plan", "expires_at", "monthly_ai_replies_limit", "monthly_ai_replies_left", "bonus_ai_replies_left",
            "next_credit_at", "sku_addon_slots", "sku_addon_expires_at",
        ]
        form_choices = {"plan": [(plan.value, plan.value) for plan in Plan]}
        form_args = {"expires_at": {"description": "Укажите дату и время по UTC"}}
        can_create = can_delete = can_export = False

        async def on_model_change(self, data: dict, model: DeclarativeBase, is_created: bool, request: Request) -> None:
            """Проверить срок подписки перед записью."""
            for name in ("expires_at", "next_credit_at", "sku_addon_expires_at"):
                value = data.get(name)
                if value is not None and value.tzinfo is None:
                    data[name] = value.replace(tzinfo=UTC)
            if data["expires_at"] <= model.starts_at:
                raise ValueError("Окончание подписки должно быть позже её начала.")
            for name in ("monthly_ai_replies_limit", "monthly_ai_replies_left", "bonus_ai_replies_left",
                         "sku_addon_slots"):
                if data.get(name) is not None and data[name] < 0:
                    raise ValueError("Лимиты и остатки должны быть неотрицательными.")
            if data["plan"] != model.plan:
                async with AsyncSession(engine) as db:
                    offer = await db.get(BillingOffer, data["plan"])
                if offer is not None and data["monthly_ai_replies_limit"] == model.monthly_ai_replies_limit:
                    data["monthly_ai_replies_limit"] = offer.credits
                    data["monthly_ai_replies_left"] = offer.credits

    class OffersView(ModelView, model=BillingOffer):
        name = "Тариф или пакет"
        name_plural = "Тарифы и доппакеты"
        can_create = can_delete = can_export = False
        column_list = ["code", "title", "enabled", "price_kopecks", "shops", "sku", "credits"]
        form_excluded_columns = ["code", "kind"]
        form_overrides = {"price_kopecks": RublePriceField}
        form_widget_args = {"price_kopecks": {"inputmode": "decimal"}}
        column_formatters = {"price_kopecks": format_ruble_amount}
        column_formatters_detail = column_formatters
        column_labels = {
            "title": "Название", "enabled": "Доступен для покупки", "price_kopecks": "Цена, ₽",
            "shops": "Лимит магазинов", "sku": "Активные SKU", "scan_minutes": "Проверка цен, минут",
            "credits": "Количество ИИ-ответов", "report_hours": "Интервал отчётов, часов (0 — отключить)",
            "report_export": "Экспорт отчётов", "discount_3": "Скидка за 3 месяца, %",
            "discount_6": "Скидка за 6 месяцев, %", "discount_12": "Скидка за 12 месяцев, %",
        }

    class PaymentsView(ModelView, model=BillingPayment):
        name = "Платёж"
        name_plural = "Платежи ЮKassa"
        can_create = can_edit = can_delete = can_export = False
        column_list = ["id", "user_id", "title", "amount_kopecks", "status", "created_at", "yookassa_payment_id"]
        column_labels = {"amount_kopecks": "Сумма, ₽"}
        column_formatters = {"amount_kopecks": format_ruble_amount}
        column_formatters_detail = column_formatters
        column_details_exclude_list = ["terms", "confirmation_url"]
        column_default_sort = [("created_at", True)]

    admin = Admin(app, engine=engine, authentication_backend=auth, title="M14")
    admin.add_view(UsersView)
    admin.add_view(SubscriptionsView)
    admin.add_view(OffersView)
    admin.add_view(PaymentsView)
