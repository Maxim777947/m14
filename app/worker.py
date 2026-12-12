"""Точка входа Taskiq для фоновых задач магазинов."""

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker
from taskiq import TaskiqEvents, TaskiqScheduler, TaskiqState
from taskiq.schedule_sources import LabelScheduleSource

from app.application.billing import BillingService
from app.application.reviews import ReviewService
from app.config import Settings
from app.container import create_reviews_broker
from app.infrastructure.billing_tasks import register_billing_tasks
from app.infrastructure.catalog_sync import register_catalog_sync
from app.infrastructure.db import create_database_engine
from app.infrastructure.review_tasks import register_review_tasks

settings = Settings()
engine = create_database_engine(settings.database_url)
broker = create_reviews_broker(settings)
mock_mode = settings.marketplace_mock_mode
fernet = None if mock_mode else settings.shop_cipher()
sessions = async_sessionmaker(engine, expire_on_commit=False)
redis = Redis.from_url(settings.redis_url, decode_responses=True)
register_catalog_sync(broker, sessions, fernet, mock_mode=mock_mode)
register_review_tasks(broker, ReviewService(settings, sessions, redis, fernet))
register_billing_tasks(broker, BillingService(settings, sessions))
scheduler = TaskiqScheduler(broker, sources=[LabelScheduleSource(broker)])


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def close_database(_: TaskiqState) -> None:
    """Закрыть пул PostgreSQL при остановке обработчика."""
    try:
        await redis.aclose()
    finally:
        await engine.dispose()
