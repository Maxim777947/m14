"""Точка входа процесса aiogram."""

import asyncio

from app.container import run_bot

if __name__ == "__main__":
    asyncio.run(run_bot())
