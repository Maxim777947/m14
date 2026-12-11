"""Точка входа процесса aiogram."""

import asyncio
import logging

from app.container import run_bot

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_bot())
