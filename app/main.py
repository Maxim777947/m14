"""Точка входа ASGI для Uvicorn."""

from app.container import create_app

__all__ = ["create_app"]
