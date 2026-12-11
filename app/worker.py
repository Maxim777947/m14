"""Точка входа Taskiq для фоновых задач магазинов."""

from sqlalchemy.ext.asyncio import async_sessionmaker
from taskiq import TaskiqEvents, TaskiqState

from app.config import Settings
from app.container import create_reviews_broker
from app.infrastructure.catalog_sync import register_catalog_sync
from app.infrastructure.db import create_database_engine

settings = Settings()
engine = create_database_engine(settings.database_url)
broker = create_reviews_broker(settings)
mock_mode = settings.marketplace_mock_mode
fernet = None if mock_mode else settings.shop_cipher()
register_catalog_sync(broker, async_sessionmaker(engine), fernet, mock_mode=mock_mode)


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def close_database(_: TaskiqState) -> None:
    """Закрыть пул PostgreSQL при остановке обработчика."""
    await engine.dispose()
