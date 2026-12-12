"""Telegram moderation and edit flows for authenticated shop owners."""

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select

from app.application.reviews import ReviewError, ReviewService, review_content
from app.domain.reviews import ReplyText
from app.infrastructure.db.models import Review, Shop, User

TEXT = TypeAdapter(ReplyText)


def moderation_buttons(review_id: int) -> InlineKeyboardMarkup:
    """Pick compact callback data; all operations still verify ownership."""
    buttons = [
        ("✅ Опубликовать", "publish"),
        ("🔄 Перегенерировать", "generate"),
        ("✏️ Изменить текст", "edit"),
        ("⏭ Пропустить", "skip"),
    ]
    rows = [
        [
            InlineKeyboardButton(text=text, callback_data=f"rv:{action}:{review_id}")
            for text, action in buttons[i : i + 2]
        ]
        for i in (0, 2)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_moderation(bot: Bot, chat_id: int, shop: Shop, review: Review) -> None:
    marker = f"{review.rating}★" if review.rating else "Вопрос о товаре"
    fields = review_content(shop, review)
    lines = [fields["text"].strip()]
    if pros := fields["pros"].strip():
        lines.append(f"Плюсы: {pros}")
    if cons := fields["cons"].strip():
        lines.append(f"Минусы: {cons}")
    body = "\n".join(filter(None, lines))[:700] or "Без текста"
    await bot.send_message(
        chat_id,
        f"{shop.name[:160]} · {marker}\n{review.product_name or review.article}\n\n"
        f"{body}\n\nЧерновик ответа\n{(review.draft or '')[:2500]}",
        reply_markup=moderation_buttons(review.id),
    )


async def seller_id(service: ReviewService, telegram_id: int) -> int:
    async with service.sessions() as db:
        user_id = await db.scalar(select(User.id).where(User.telegram_id == telegram_id))
    if user_id is None:
        raise ReviewError("Сначала войдите в кабинет M14.", 404)
    return user_id


class PendingEdit(Filter):
    """Pass private messages only when the seller started an edit."""

    def __init__(self, service: ReviewService) -> None:
        self.service = service

    async def __call__(self, message: Message):
        if not message.from_user or not message.text or message.text.startswith("/"):
            return False
        key = f"review-edit:{message.from_user.id}:{int(self.service.settings.marketplace_mock_mode)}"
        review_id = await self.service.redis.get(key)
        return {"draft_id": int(review_id), "edit_key": key} if review_id else False


def create_reviews_telegram_router(service: ReviewService) -> Router:
    router = Router()
    router.message.filter(F.chat.type == ChatType.PRIVATE)

    @router.callback_query(F.data.regexp(r"^rv:(publish|generate|edit|skip):[0-9]{1,19}$"))
    async def moderate(query: CallbackQuery) -> None:
        if not isinstance(query.message, Message) or query.message.chat.type != ChatType.PRIVATE:
            await query.answer()
            return
        await query.answer()
        _, action, ident = query.data.split(":")
        review_id = int(ident)
        try:
            user_id = await seller_id(service, query.from_user.id)
            if action == "edit":
                async with service.sessions() as db:
                    await service.get_review(db, review_id, user_id)
                key = f"review-edit:{query.from_user.id}:{int(service.settings.marketplace_mock_mode)}"
                await service.redis.set(key, str(review_id), ex=600)
                await query.message.answer("Пришлите новый текст одним сообщением. Он сохранится как черновик.")
            elif action == "generate":
                review = await service.generate(review_id, user_id)
                if review.error:
                    await query.message.answer(review.error)
                else:
                    await query.message.edit_text(
                        f"Обновлённый черновик\n\n{review.draft}",
                        reply_markup=moderation_buttons(review_id),
                    )
            elif action == "publish":
                review = await service.publish(review_id, user_id)
                if review.status == "published":
                    await query.message.edit_reply_markup(reply_markup=None)
                    await query.message.answer(
                        "Ответ отправлен в тестовом режиме." if review.simulated else "Площадка приняла ответ."
                    )
                else:
                    await query.message.answer(review.error or "Не удалось отправить ответ.")
            else:
                await service.skip(user_id, review_id)
                await query.message.edit_reply_markup(reply_markup=None)
                await query.message.answer("Обращение пропущено.")
        except ReviewError as error:
            await query.message.answer(str(error))

    @router.message(PendingEdit(service))
    async def edit_text(message: Message, draft_id: int, edit_key: str) -> None:
        try:
            text = TEXT.validate_python(message.text)
            await service.edit(await seller_id(service, message.from_user.id), draft_id, text)
        except ValidationError:
            await message.answer("Текст должен содержать от 2 до 3000 символов.")
        except ReviewError as error:
            await message.answer(str(error))
        else:
            await service.redis.delete(edit_key)
            await message.answer("Черновик сохранён.", reply_markup=moderation_buttons(draft_id))

    return router
