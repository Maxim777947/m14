"""Reconcile pending payments and deliver durable billing notifications."""

import logging
from datetime import UTC, datetime
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import select, update

from app.application.billing import BillingError, BillingService, rubles
from app.infrastructure.db.models import BillingPayment, Subscription, User
from app.infrastructure.yookassa import YooKassaError

logger = logging.getLogger(__name__)


def register_billing_tasks(broker, service: BillingService) -> None:
    @broker.task(task_name="billing_payment_updates", schedule=[{"cron": "*/5 * * * *"}])
    async def payment_updates() -> None:
        if service.enabled:
            async with service.sessions() as db:
                pending = list(await db.scalars(
                    select(BillingPayment.yookassa_payment_id)
                    .where(BillingPayment.status == "pending", BillingPayment.yookassa_payment_id.is_not(None))
                    .order_by(BillingPayment.created_at).limit(100)
                ))
            for payment_id in pending:
                try:
                    remote = await service.provider.get(UUID(payment_id))
                    await service.apply_remote(remote)
                except (BillingError, YooKassaError) as error:
                    logger.warning("Billing reconciliation failed: %s", error)
                    break
        await send_payment_notices(service)

    @broker.task(task_name="billing_expired_subscriptions", schedule=[{"cron": "0 * * * *"}])
    async def expire_subscriptions() -> None:
        now = datetime.now(UTC)
        async with service.sessions.begin() as db:
            await db.execute(update(Subscription).where(
                Subscription.expires_at <= now, Subscription.expired_at.is_(None)
            ).values(expired_at=now))

        token = service.settings.bot_token.get_secret_value()
        if not token:
            return
        async with Bot(token) as bot:
            async with service.sessions.begin() as db:
                rows = (await db.execute(
                    select(Subscription, User.telegram_id)
                    .join(User, User.id == Subscription.user_id)
                    .where(Subscription.expires_at <= now, Subscription.expiry_notified_at.is_(None))
                    .order_by(Subscription.expires_at.desc()).limit(100)
                    .with_for_update(of=Subscription, skip_locked=True)
                )).all()
                for subscription, chat_id in rows:
                    try:
                        await bot.send_message(
                            chat_id,
                            "Подписка M14 истекла. Автоответы приостановлены. Продлить подписку можно через /billing.",
                        )
                    except TelegramAPIError as error:
                        logger.warning("Expiry notice failed for subscription %d (%s)", subscription.id,
                                       type(error).__name__)
                        continue
                    subscription.expiry_notified_at = datetime.now(UTC)


async def send_payment_notices(service: BillingService) -> None:
    token = service.settings.bot_token.get_secret_value()
    if not token:
        return
    async with Bot(token) as bot:
        async with service.sessions.begin() as db:
            rows = (await db.execute(
                select(BillingPayment, User.telegram_id)
                .join(User, User.id == BillingPayment.user_id)
                .where(BillingPayment.status == "succeeded", BillingPayment.notified_at.is_(None))
                .order_by(BillingPayment.created_at).limit(50)
                .with_for_update(of=BillingPayment, skip_locked=True)
            )).all()
            for payment, chat_id in rows:
                try:
                    await bot.send_message(
                        chat_id, f"Оплата M14 подтверждена\n{payment.title}\nСумма {rubles(payment.amount_kopecks)} ₽"
                    )
                except TelegramAPIError as error:
                    logger.warning("Payment notice failed for order %s (%s)", payment.id, type(error).__name__)
                    continue
                payment.notified_at = datetime.now(UTC)
