"""Точка входа Taskiq для очереди отзывов."""

from app.container import create_reviews_broker

broker = create_reviews_broker()
