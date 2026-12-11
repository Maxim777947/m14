"""Запуск миграций онлайн через asyncpg или генерация SQL офлайн."""

import asyncio

from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from alembic import context
from app.config import Settings
from app.infrastructure.db.models import Base


def migrate(connection: Connection) -> None:
    """Сравнить метаданные или применить миграции через текущее соединение."""
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_online(url: str) -> None:
    """Запустить миграции с асинхронным движком PostgreSQL."""
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


url = Settings().database_url
if not url:
    raise ValueError("Укажите DATABASE_URL.")
if context.is_offline_mode():
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(run_online(url))
