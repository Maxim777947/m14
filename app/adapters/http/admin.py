"""Защищённая админ-панель пользователей и подписок."""

from secrets import compare_digest

from fastapi import FastAPI, Request
from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import DeclarativeBase

from app.domain.auth import Plan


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
        form_columns = ["plan", "expires_at"]
        form_choices = {"plan": [(plan.value, plan.value) for plan in Plan]}
        form_args = {"expires_at": {"description": "Укажите дату и время по UTC"}}
        can_create = can_delete = can_export = False

        async def on_model_change(self, data: dict, model: DeclarativeBase, is_created: bool, request: Request) -> None:
            """Проверить срок подписки перед записью."""
            if data["expires_at"] <= model.starts_at:
                raise ValueError("Окончание подписки должно быть позже её начала.")

    admin = Admin(app, engine=engine, authentication_backend=auth, title="M14")
    admin.add_view(UsersView)
    admin.add_view(SubscriptionsView)
