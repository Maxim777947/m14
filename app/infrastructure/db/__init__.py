"""Подключение к PostgreSQL для API, бота и фоновых задач."""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_database_engine(url: str | None) -> AsyncEngine:
    """Создать подключение с общей настройкой часового пояса."""
    if not url:
        raise ValueError("Укажите DATABASE_URL.")
    return create_async_engine(url, pool_pre_ping=True, connect_args={"server_settings": {"timezone": "UTC"}})
