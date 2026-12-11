"""Обработка подтверждений входа в личном чате с ботом."""

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import Message

from app.application.auth import AuthService
from app.domain.auth import TelegramIdentity


def create_telegram_router(auth: AuthService) -> Router:
    """Зарегистрировать /start и обработчик диплинка."""
    router = Router()
    router.message.filter(F.chat.type == ChatType.PRIVATE)

    @router.message(CommandStart())
    async def start(message: Message, command: CommandObject) -> None:
        """Подтвердить запрос для отправителя Telegram update."""
        args = command.args or ""
        if not args.startswith("auth_") or message.from_user is None:
            await message.answer("Откройте ссылку для входа, которую вы получили в приложении.")
            return

        user = message.from_user
        identity = TelegramIdentity(user.id, user.username, user.first_name)
        if await auth.confirm(args.removeprefix("auth_"), identity):
            await message.answer("Вход подтверждён. Вернитесь в приложение.")
        else:
            await message.answer("Ссылка уже использована или недействительна. Запросите новую в приложении.")

    return router
