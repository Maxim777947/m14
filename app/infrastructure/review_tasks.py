"""Taskiq schedules for review intake, moderation notifications and reporting."""

import logging
from datetime import UTC, datetime, time, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.adapters.telegram.reviews import send_moderation
from app.application.billing import active, subscription_for
from app.application.reviews import MOSCOW, ReviewError, ReviewService
from app.infrastructure.db.models import Review, ReviewDigest, ReviewReport, Shop, Subscription, User

logger = logging.getLogger(__name__)


async def send_notifications(service: ReviewService, user_id: int | None = None) -> None:
    """Deliver pending moderation cards and summaries in a bounded batch."""
    token = service.settings.bot_token.get_secret_value()
    if not token:
        return
    scope = service.shop_scope()
    if user_id is not None:
        scope = scope & (Shop.user_id == user_id)
    async with Bot(token) as bot:
        async with service.sessions() as db:
            drafts = list(
                await db.scalars(
                    select(Review.id)
                    .join(Shop, Shop.id == Review.shop_id)
                    .where(
                        scope,
                        Review.status == "draft_ready",
                        Review.routing == "telegram",
                        Review.notified_at.is_(None),
                    )
                    .order_by(Review.id)
                    .limit(100)
                )
            )
            reports = list(
                await db.scalars(
                    select(ReviewReport.id)
                    .join(Shop, Shop.id == ReviewReport.shop_id)
                    .where(
                        scope,
                        ReviewReport.status == "ready",
                        ReviewReport.notified_at.is_(None),
                    )
                    .order_by(ReviewReport.id)
                    .limit(100)
                )
            )
        for review_id in drafts:
            try:
                async with service.sessions.begin() as db:
                    row = (
                        await db.execute(
                            select(Review, Shop, User.telegram_id)
                            .join(Shop, Shop.id == Review.shop_id)
                            .join(User, User.id == Shop.user_id)
                            .where(
                                scope,
                                Review.id == review_id,
                                Review.notified_at.is_(None),
                                Review.status == "draft_ready",
                                Review.routing == "telegram",
                            )
                            .with_for_update(of=Review, skip_locked=True)
                        )
                    ).one_or_none()
                    if row:
                        review, shop, telegram_id = row
                        await send_moderation(bot, telegram_id, shop, review)
                        review.notified_at = datetime.now(UTC)
            except TelegramAPIError as error:
                logger.warning("Telegram review delivery failed (%s)", type(error).__name__)
        for report_id in reports:
            try:
                async with service.sessions.begin() as db:
                    row = (
                        await db.execute(
                            select(ReviewReport, Shop.name, User.telegram_id)
                            .join(Shop, Shop.id == ReviewReport.shop_id)
                            .join(User, User.id == Shop.user_id)
                            .where(scope, ReviewReport.id == report_id, ReviewReport.notified_at.is_(None))
                            .with_for_update(of=ReviewReport, skip_locked=True)
                        )
                    ).one_or_none()
                    if row:
                        report, name, telegram_id = row
                        reasons = (
                            "\n".join(f"• {item['percent']}% — {item['reason']}" for item in report.result["reasons"])
                            or "Причины не выделены."
                        )
                        recommendation = next(iter(report.result["recommendations"]), "")
                        await bot.send_message(
                            telegram_id,
                            f"Отчёт по негативу · {name}\n"
                            f"Проанализировано отзывов: {report.result['sample_size']}\n{reasons}\n{recommendation}",
                        )
                        report.notified_at = datetime.now(UTC)
            except TelegramAPIError as error:
                logger.warning("Telegram report delivery failed (%s)", type(error).__name__)


def register_review_tasks(broker, service: ReviewService):
    """Register matching jobs on the API producer, scheduler and worker."""

    @broker.task(task_name="poll_reviews", schedule=[{"cron": "* * * * *"}])
    async def poll_reviews(user_id: int | None = None) -> None:
        scope = service.shop_scope()
        if user_id is not None:
            scope = scope & (Shop.user_id == user_id)
        async with service.sessions() as db:
            shops = list(await db.scalars(select(Shop).where(scope).order_by(Shop.id)))
        for shop in shops:
            try:
                await service.poll_shop(shop)
                await service.reconcile(shop)
                await service.expire_generation(shop.id)
            except Exception as error:
                logger.warning("Review intake failed for shop %d (%s)", shop.id, type(error).__name__)
            async with service.sessions() as db:
                if not service.settings.marketplace_mock_mode:
                    if not active(await subscription_for(db, shop.user_id), datetime.now(UTC)):
                        continue
                pending = list(
                    await db.scalars(
                        select(Review.id)
                        .where(
                            Review.shop_id == shop.id,
                            Review.status == "new",
                        )
                        .order_by(Review.id)
                        .limit(100)
                    )
                )
            for review_id in pending:
                try:
                    await service.generate(review_id)
                except ReviewError:
                    continue
                except Exception as error:
                    logger.warning("Draft generation failed for review %d (%s)", review_id, type(error).__name__)
            async with service.sessions() as db:
                auto = list(
                    await db.scalars(
                        select(Review.id)
                        .where(
                            Review.shop_id == shop.id,
                            Review.status == "draft_ready",
                            Review.routing == "auto",
                        )
                        .order_by(Review.id)
                        .limit(100)
                    )
                )
            for review_id in auto:
                try:
                    review = await service.publish(review_id)
                except ReviewError:
                    continue
                if review.status == "draft_ready" and not service.settings.marketplace_mock_mode:
                    break
        async with service.sessions() as db:
            query = select(ReviewReport.id).join(Shop, Shop.id == ReviewReport.shop_id).where(
                scope, ReviewReport.status == "pending",
            )
            if not service.settings.marketplace_mock_mode:
                now = datetime.now(UTC)
                query = query.join(Subscription, Subscription.user_id == Shop.user_id).where(
                    Subscription.starts_at <= now, Subscription.expires_at > now,
                )
            pending_reports = list(await db.scalars(query.order_by(ReviewReport.id).limit(20)))
        for report_id in pending_reports:
            await service.run_report(report_id)
        await send_notifications(service, user_id)

    @broker.task(task_name="review_report")
    async def analyze_report(report_id: int) -> None:
        await service.run_report(report_id)
        await send_notifications(service)

    @broker.task(
        task_name="weekly_review_reports",
        schedule=[{"cron": "0 10 * * 1", "cron_offset": "Europe/Moscow"}],
    )
    async def weekly_report() -> None:
        now = datetime.now(MOSCOW)
        monday = now.date() - timedelta(days=now.weekday())
        end = datetime.combine(monday, time.min, tzinfo=MOSCOW)
        start = end - timedelta(days=7)
        async with service.sessions() as db:
            shops = list(await db.scalars(select(Shop).where(service.shop_scope())))
        for shop in shops:
            try:
                report_id = await service.request_report(shop.user_id, shop.id, "", start, end, scheduled=True)
            except ReviewError:
                continue
            await analyze_report.kiq(report_id)

    @broker.task(
        task_name="evening_review_digest",
        schedule=[{"cron": "0 19 * * *", "cron_offset": "Europe/Moscow"}],
    )
    async def evening_summary() -> None:
        token = service.settings.bot_token.get_secret_value()
        if not token:
            return
        day = datetime.now(MOSCOW).date()
        start = datetime.combine(day, time.min, tzinfo=MOSCOW)
        async with service.sessions() as db:
            rows = (
                await db.execute(
                    select(
                        User.id,
                        User.telegram_id,
                        func.count(Review.id),
                        func.count(Review.id).filter(Review.rating.between(1, 3)),
                        func.count(Review.id).filter(Review.status == "draft_ready"),
                    )
                    .join(Shop, Shop.user_id == User.id)
                    .join(Review, Review.shop_id == Shop.id)
                    .where(
                        service.shop_scope(),
                        Review.received_at >= start,
                        Review.received_at < start + timedelta(days=1),
                    )
                    .group_by(User.id, User.telegram_id)
                )
            ).all()
        async with Bot(token) as bot:
            for user_id, chat_id, count, negative, drafts in rows:
                try:
                    async with service.sessions.begin() as db:
                        marked = await db.scalar(
                            insert(ReviewDigest)
                            .values(
                                user_id=user_id,
                                day=day,
                                mock=service.settings.marketplace_mock_mode,
                            )
                            .on_conflict_do_nothing()
                            .returning(ReviewDigest.user_id)
                        )
                        if marked:
                            await bot.send_message(
                                chat_id,
                                f"Вечерняя сводка M14\nОбращений за день: {count}\n"
                                f"Оценок 1–3★: {negative}\nОжидают проверки: {drafts}",
                            )
                except TelegramAPIError as error:
                    logger.warning("Telegram summary delivery failed (%s)", type(error).__name__)

    return poll_reviews, analyze_report
