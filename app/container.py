"""Сборка зависимостей API, бота и фонового обработчика."""

from contextlib import asynccontextmanager
from dataclasses import dataclass

from aiogram import Bot, Dispatcher
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from taskiq_redis import RedisStreamBroker

from app.adapters.http.admin import AdminAuth, mount_admin
from app.adapters.http.auth import create_auth_router
from app.adapters.http.billing import create_billing_router
from app.adapters.http.catalog import create_catalog_router
from app.adapters.http.reviews import create_reviews_router
from app.adapters.telegram.billing import create_billing_telegram_router
from app.adapters.telegram.reviews import create_reviews_telegram_router
from app.adapters.telegram.router import create_telegram_router
from app.application.auth import AuthService, SessionService
from app.application.billing import BillingService
from app.application.reviews import ReviewService
from app.config import Settings
from app.infrastructure.catalog_sync import register_catalog_sync
from app.infrastructure.db import create_database_engine
from app.infrastructure.db.accounts import PostgresAccounts
from app.infrastructure.db.models import Subscription, User
from app.infrastructure.jwt import JwtAccessTokens
from app.infrastructure.redis_auth import RedisLoginStore
from app.infrastructure.review_tasks import register_review_tasks


@dataclass(slots=True)
class Container:
    """Общие зависимости и их жизненный цикл."""

    engine: AsyncEngine
    redis: Redis
    accounts: PostgresAccounts
    auth: AuthService

    async def close(self) -> None:
        """Освободить подключения к PostgreSQL и Redis."""
        try:
            await self.redis.aclose()
        finally:
            await self.engine.dispose()


def create_container(settings: Settings) -> Container:
    """Подключить реализации портов к сценарию входа."""
    if not settings.bot_username:
        raise ValueError("Укажите BOT_USERNAME.")
    engine = create_database_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    accounts = PostgresAccounts(async_sessionmaker(engine), settings)
    auth = AuthService(accounts, RedisLoginStore(redis), settings.bot_username, settings.telegram_auth_ttl_seconds)
    return Container(engine, redis, accounts, auth)


def create_app() -> FastAPI:
    """Собрать FastAPI со сценариями авторизации и SQLAdmin."""
    settings = Settings()
    jwt_secret = settings.jwt_secret.get_secret_value()
    admin_secret = settings.admin_session_secret.get_secret_value()
    admin_password = settings.admin_password.get_secret_value()
    if len(jwt_secret.encode()) < 32 or len(admin_secret.encode()) < 32 or jwt_secret == admin_secret:
        raise ValueError("Укажите разные JWT_SECRET и ADMIN_SESSION_SECRET длиной не менее 32 байт каждый.")
    if not settings.admin_username or not admin_password:
        raise ValueError("Укажите ADMIN_USERNAME и ADMIN_PASSWORD.")

    mock_mode = settings.marketplace_mock_mode
    fernet = None if mock_mode else settings.shop_cipher()
    container = create_container(settings)
    sessions = SessionService(
        container.accounts, JwtAccessTokens(jwt_secret, settings.jwt_ttl_seconds), container.auth.logins
    )
    database = async_sessionmaker(container.engine, expire_on_commit=False)
    broker = create_reviews_broker(settings)
    sync_shop_products = register_catalog_sync(broker, database, fernet, mock_mode=mock_mode)
    review_service = ReviewService(settings, database, container.redis, fernet)
    poll_reviews, analyze_report = register_review_tasks(broker, review_service)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        """Закрыть подключения при остановке API."""
        try:
            yield
        finally:
            try:
                await broker.shutdown()
            finally:
                await container.close()

    app = FastAPI(title="M14", lifespan=lifespan)
    app.include_router(create_auth_router(container.auth, sessions))
    app.include_router(create_catalog_router(sessions, database, fernet, sync_shop_products.kiq, mock_mode=mock_mode))
    app.include_router(create_reviews_router(sessions, review_service, poll_reviews.kiq, analyze_report.kiq))
    app.include_router(create_billing_router(sessions, BillingService(settings, database)))
    mount_admin(
        app,
        container.engine,
        AdminAuth(settings.admin_username, admin_password, admin_secret, settings.admin_https_only),
        User,
        Subscription,
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Проверить доступность зависимостей API."""
        async with container.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        await container.redis.ping()
        return {"status": "ok"}

    return app


async def run_bot() -> None:
    """Запустить отдельный процесс polling и закрыть ресурсы при остановке."""
    settings = Settings()
    async with Bot(settings.bot_token.get_secret_value()) as bot:
        profile = await bot.get_me()
        if (profile.username or "").casefold() != settings.bot_username.casefold():
            raise ValueError("BOT_USERNAME должен совпадать с именем бота для BOT_TOKEN.")
        container = create_container(settings)
        try:
            dispatcher = Dispatcher()
            dispatcher.include_router(create_telegram_router(container.auth))
            reviews = ReviewService(
                settings,
                async_sessionmaker(container.engine, expire_on_commit=False),
                container.redis,
                None if settings.marketplace_mock_mode else settings.shop_cipher(),
            )
            dispatcher.include_router(create_reviews_telegram_router(reviews))
            dispatcher.include_router(create_billing_telegram_router(
                BillingService(settings, reviews.sessions), container.redis,
            ))
            await dispatcher.start_polling(bot, close_bot_session=False)
        finally:
            await container.close()


def create_reviews_broker(settings: Settings) -> RedisStreamBroker:
    """Использовать отдельную очередь Redis для задач демокаталога."""
    queue = "catalog-mock" if settings.marketplace_mock_mode else "reviews"
    return RedisStreamBroker(settings.redis_url, queue_name=queue, consumer_group_name=queue, consumer_id="0")
