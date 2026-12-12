"""Offer selection and direct YooKassa links inside the Telegram chat."""

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import TypeAdapter, ValidationError
from redis.asyncio import Redis
from sqlalchemy import select

from app.application.billing import TERMS, BillingError, BillingService, ReceiptEmail, discounted_price, rubles
from app.infrastructure.db.models import User

EMAIL = TypeAdapter(ReceiptEmail)


def create_billing_telegram_router(service: BillingService, redis: Redis) -> Router:
    router = Router()
    router.message.filter(F.chat.type == ChatType.PRIVATE)

    @router.message(Command("billing"))
    async def menu(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        if not service.enabled:
            await message.answer("Оплата пока не настроена.")
            return
        if service.settings.yookassa_send_receipt:
            key = f"billing-email:{message.from_user.id}"
            if command.args:
                try:
                    email = EMAIL.validate_python(command.args)
                except ValidationError:
                    await message.answer("Проверьте адрес электронной почты для чека.")
                    return
                await redis.set(key, email, ex=600)
            elif not await redis.get(key):
                await message.answer("Для чека укажите почту командой /billing email@example.ru")
                return

        async with service.sessions() as db:
            offers = await service.offers(db)
        rows = [
            [InlineKeyboardButton(
                text=f"{offer.title} · {months} мес. · {rubles(discounted_price(offer, months))} ₽"
                if offer.kind == "plan" else f"{offer.title} · {rubles(offer.price_kopecks)} ₽",
                callback_data=f"bill:{offer.code}:{months}",
            )]
            for offer in offers for months in (TERMS if offer.kind == "plan" else (1,))
        ]
        if not rows:
            await message.answer("Доступных предложений пока нет.")
            return
        await message.answer("Выберите тариф или доппакет.", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.regexp(r"^bill:(start|business|pro|credits|sku):(1|3|6|12)$"))
    async def checkout(query: CallbackQuery) -> None:
        await query.answer()
        if not isinstance(query.message, Message) or query.message.chat.type != ChatType.PRIVATE:
            return
        async with service.sessions() as db:
            user_id = await db.scalar(select(User.id).where(User.telegram_id == query.from_user.id))
        if user_id is None:
            await query.message.answer("Сначала войдите в кабинет M14.")
            return
        _, code, term = query.data.split(":")
        email = None
        if service.settings.yookassa_send_receipt:
            email = await redis.get(f"billing-email:{query.from_user.id}")
        try:
            payment = await service.checkout(user_id, code, int(term), email)
        except BillingError as error:
            await query.message.answer(str(error))
            return
        if payment.status == "succeeded":
            await query.message.answer("Платёж уже подтверждён.")
        elif payment.status == "pending" and payment.confirmation_url:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Оплатить в ЮKassa", url=payment.confirmation_url),
            ]])
            await query.message.answer(
                f"{payment.title}\nК оплате {rubles(payment.amount_kopecks)} ₽", reply_markup=markup,
            )
        else:
            await query.message.answer("Ссылка пока недоступна. Проверьте историю платежей в кабинете.")

    return router
