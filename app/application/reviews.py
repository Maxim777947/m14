"""Shared review workflow for Taskiq, the dashboard and Telegram."""

import logging
import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from redis.asyncio import Redis
from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.billing import active, allowance, consume_credit, subscription_for
from app.config import Settings
from app.domain.reviews import IncomingReview, ReviewRules
from app.infrastructure.db.models import BillingOffer, Product, Review, ReviewPolicy, ReviewReport, Shop, Subscription
from app.infrastructure.demo_catalog import DEMO_SHOP_EXTERNAL_ID
from app.infrastructure.review_ai import AIError, ReviewAI, blocked, empty_template
from app.infrastructure.review_marketplaces import (
    AmbiguousWrite,
    Deferred,
    ReviewGateway,
    ReviewGatewayError,
    demo_page,
)

logger = logging.getLogger(__name__)
MOSCOW = ZoneInfo("Europe/Moscow")
EDITABLE = ("new", "draft_ready", "generation_error", "send_error")
SENDABLE = ("draft_ready", "send_error")
WB_SANDBOX_REVIEW_TEXT = re.compile(r"Текст отзыва с id=(\S+) для товара [cс] nmID=[0-9]+")
WB_SANDBOX_PROS = re.compile(r"Описание достоинств товара [cс] nmID=[0-9]+")
WB_SANDBOX_CONS = re.compile(r"Описание недостатков товара [cс] nmID=[0-9]+")


def review_content(shop: Shop, review: Review | IncomingReview) -> dict[str, str]:
    """Remove generated WB Sandbox placeholders without changing buyer-provided feedback."""
    fields = {"text": review.text, "pros": review.pros, "cons": review.cons}
    if shop.marketplace == "wb" and shop.sandbox and review.type == "review":
        match = WB_SANDBOX_REVIEW_TEXT.fullmatch(" ".join(review.text.split()))
        if match and match[1] == review.external_id:
            fields["text"] = ""
        if WB_SANDBOX_PROS.fullmatch(" ".join(review.pros.split())):
            fields["pros"] = ""
        if WB_SANDBOX_CONS.fullmatch(" ".join(review.cons.split())):
            fields["cons"] = ""
    return fields


class ReviewError(Exception):
    """A user-facing error in the review workflow."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class ReviewService:
    """Coordinate all review mutations and their transaction boundaries."""

    def __init__(
        self,
        settings: Settings,
        sessions: async_sessionmaker,
        redis: Redis,
        cipher: Fernet | None,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.redis = redis
        self.cipher = cipher
        self.ai = ReviewAI(settings)

    def shop_scope(self):
        demo = Shop.external_id == DEMO_SHOP_EXTERNAL_ID
        return demo if self.settings.marketplace_mock_mode else ~demo

    def gateway(self, shop: Shop) -> ReviewGateway:
        if not self.cipher or not shop.api_key_encrypted:
            raise ReviewGatewayError("У магазина отсутствует действительный API-ключ.")
        key = self.cipher.decrypt(shop.api_key_encrypted.encode()).decode()
        return ReviewGateway(
            self.redis,
            shop.marketplace,
            shop.external_id,
            key,
            shop.sandbox,
            self.settings.ozon_review_interval,
        )

    async def policies(self, db: AsyncSession, shop_id: int) -> ReviewRules:
        policy = await db.get(ReviewPolicy, shop_id)
        return ReviewRules.model_validate(policy.settings) if policy else ReviewRules()

    async def owned_shop(self, db: AsyncSession, user_id: int, shop_id: int) -> Shop:
        shop = await db.scalar(select(Shop).where(self.shop_scope(), Shop.user_id == user_id, Shop.id == shop_id))
        if shop is None:
            raise ReviewError("Магазин не найден.", 404)
        return shop

    async def get_review(
        self,
        db: AsyncSession,
        review_id: int,
        user_id: int | None,
        *,
        lock: bool = False,
    ) -> tuple[Review, Shop]:
        query = (
            select(Review, Shop)
            .join(Shop, Shop.id == Review.shop_id)
            .where(
                self.shop_scope(),
                Review.id == review_id,
            )
        )
        if user_id is not None:
            query = query.where(Shop.user_id == user_id)
        if lock:
            query = query.with_for_update(of=Review)
        row = (await db.execute(query)).one_or_none()
        if row is None:
            raise ReviewError("Обращение не найдено.", 404)
        return row[0], row[1]

    async def find_product(
        self,
        db: AsyncSession,
        shop: Shop,
        article: str,
        product_ref: str,
    ) -> Product | None:
        matches = []
        if product_ref:
            column = Product.marketplace_sku if shop.marketplace == "ozon" else Product.external_id
            matches.append(column == product_ref)
        if article:
            matches.append(Product.article == article)
        if not matches:
            return None
        return await db.scalar(select(Product).where(Product.shop_id == shop.id, or_(*matches)).order_by(Product.id))

    async def ingest(self, shop: Shop, incoming: list[IncomingReview]) -> None:
        """Insert once across pollers and reuse known catalog identifiers."""
        async with self.sessions.begin() as db:
            for item in incoming:
                product = await self.find_product(db, shop, item.article, item.product_ref)
                values = item.model_dump()
                values.update(review_content(shop, item))
                if product:
                    values.update(article=product.article, product_name=product.name)
                await db.execute(
                    insert(Review)
                    .values(shop_id=shop.id, **values)
                    .on_conflict_do_nothing(index_elements=[Review.shop_id, Review.external_id, Review.type])
                )

    async def poll_shop(self, shop: Shop) -> None:
        if self.settings.marketplace_mock_mode:
            await self.ingest(shop, demo_page(shop.marketplace))
            return
        gateway = self.gateway(shop)
        kinds = ("review", "question")
        if gateway.base_wb:
            # One request per 12 minutes for a WB Base token without service secret.
            kinds = (kinds[int(datetime.now(UTC).timestamp()) // 720 % 2],)
        async with gateway.http:
            for kind in kinds:
                try:
                    async for page in gateway.pages(kind):
                        await self.ingest(shop, page)
                except Deferred:
                    return
                except Exception as error:
                    logger.warning("Review polling failed for shop %d (%s: %s)", shop.id, kind, type(error).__name__)

    async def check_quota(self, db: AsyncSession, user_id: int) -> Subscription | None:
        if self.settings.marketplace_mock_mode:
            return None
        now = datetime.now(UTC)
        subscription = await subscription_for(db, user_id, lock=True)
        if subscription is None or not active(subscription, now):
            raise AIError("Для генерации нужна активная подписка.")
        if not allowance(subscription, now, self.settings)[1] and not subscription.bonus_ai_replies_left:
            raise AIError("Квота ИИ-ответов исчерпана.")
        return subscription

    async def generate(self, review_id: int, user_id: int | None = None) -> Review:
        """Reserve generation durably before calling the LLM and charge on a saved result."""
        async with self.sessions.begin() as db:
            review, shop = await self.get_review(db, review_id, user_id, lock=True)
            manual = user_id is not None
            if (manual and review.status not in EDITABLE) or (not manual and review.status != "new"):
                raise ReviewError("Обращение уже обработано.")
            if not manual and not self.settings.marketplace_mock_mode:
                if not active(await subscription_for(db, shop.user_id), datetime.now(UTC)):
                    raise ReviewError("Автоответы приостановлены до оплаты подписки.")
            rules = await self.policies(db, shop.id)
            product = await self.find_product(db, shop, review.article, review.product_ref)
            route = rules.route(review.rating, product.article if product else review.article)
            if route == "ignore":
                if manual:
                    raise ReviewError("Для обращения включено правило «Игнорировать».")
                review.routing, review.status = "ignore", "ignored"
                return review
            for field, value in review_content(shop, review).items():
                setattr(review, field, value)
            if not manual:
                review.routing = route
            elif review.routing != "manual":
                review.routing = "telegram"
            review.status, review.generation_started_at = "generating", datetime.now(UTC)
        async with self.sessions.begin() as db:
            review, shop = await self.get_review(db, review_id, user_id, lock=True)
            if review.status != "generating":
                return review
            try:
                template = empty_template(review, rules)
                subscription = None
                if shop.marketplace == "wb" and shop.sandbox and review.rating == 5:
                    logger.info(
                        "WB Sandbox review %d: templates_enabled=%s has_text=%s has_pros=%s has_cons=%s source=%s",
                        review.id, rules.templates_enabled, bool(review.text.strip()), bool(review.pros.strip()),
                        bool(review.cons.strip()), "template" if template is not None else "ai",
                    )
                if template is None:
                    subscription = await self.check_quota(db, shop.user_id)
                    template = await self.ai.reply(review, product, rules)
                if subscription is not None:
                    consume_credit(subscription, datetime.now(UTC), self.settings)
                review.draft, review.status, review.error = template, "draft_ready", None
                review.notified_at = None
            except AIError as error:
                review.error = str(error)
                review.status = "draft_ready" if review.draft else "generation_error"
                logger.warning("Review generation failed for review %d: %s", review.id, review.error)
            return review

    async def expire_generation(self, shop_id: int) -> None:
        """Expose abandoned generation attempts for an explicit user retry."""
        async with self.sessions.begin() as db:
            abandoned = (
                select(Review.id)
                .where(
                    Review.shop_id == shop_id,
                    Review.status == "generating",
                    Review.generation_started_at < datetime.now(UTC) - timedelta(minutes=10),
                )
                .with_for_update(skip_locked=True)
            )
            await db.execute(
                update(Review)
                .where(Review.id.in_(abandoned))
                .values(
                    status="generation_error",
                    error="Генерация прервалась. Можно запустить её вручную.",
                )
            )

    async def edit(self, user_id: int, review_id: int, text: str, *, allow_skipped: bool = False) -> Review:
        async with self.sessions.begin() as db:
            review, shop = await self.get_review(db, review_id, user_id, lock=True)
            restoring_skipped = allow_skipped and review.status == "ignored"
            if review.status not in EDITABLE and not restoring_skipped:
                raise ReviewError("Ответ уже недоступен для правки.")
            if blocked(text, (await self.policies(db, shop.id)).stop_words):
                raise ReviewError("Текст содержит стоп-слово.", 422)
            review.draft, review.status, review.error = text, "draft_ready", None
            review.routing = "manual" if restoring_skipped or review.routing == "manual" else "telegram"
            return review

    async def skip(self, user_id: int, review_id: int) -> Review:
        async with self.sessions.begin() as db:
            review, _ = await self.get_review(db, review_id, user_id, lock=True)
            if review.status not in EDITABLE:
                raise ReviewError("Обращение уже обработано.")
            review.status, review.error = "ignored", None
            return review

    async def publish(self, review_id: int, user_id: int | None = None) -> Review:
        """Reserve a send before network IO. Ambiguous writes never retry automatically."""
        async with self.sessions.begin() as db:
            review, shop = await self.get_review(db, review_id, user_id, lock=True)
            if review.status == "published":
                return review
            if not review.draft or review.status not in SENDABLE or (user_id is None and review.routing != "auto"):
                raise ReviewError("Доступного для отправки черновика нет.")
            if user_id is None and not self.settings.marketplace_mock_mode:
                if not active(await subscription_for(db, shop.user_id), datetime.now(UTC)):
                    raise ReviewError("Автопубликация приостановлена до оплаты подписки.")
            if blocked(review.draft, (await self.policies(db, shop.id)).stop_words):
                raise ReviewError("Текст содержит стоп-слово.", 422)
            review.status, review.sending_at, review.error = "sending", datetime.now(UTC), None
            if user_id is not None and review.routing != "manual":
                review.routing = "telegram"
        simulated = self.settings.marketplace_mock_mode or shop.reviews_mode != "live"
        status, message = "published", None
        if not simulated:
            wrote = False
            try:
                gateway = self.gateway(shop)
                async with gateway.http:
                    if not await gateway.already_answered(review.type, review.external_id, review.product_ref):
                        wrote = True
                        await gateway.publish(review.type, review.external_id, review.product_ref, review.draft)
                    else:
                        message = "На площадке уже есть ответ продавца."
            except Deferred as error:
                status, message = "draft_ready", str(error)
            except AmbiguousWrite:
                status, message = "send_unknown", "Площадка могла принять ответ. Повторная отправка заблокирована."
            except ReviewGatewayError as error:
                status, message = "send_error", str(error) or "Не удалось связаться с площадкой."
            except Exception:
                status = "send_unknown" if wrote else "send_error"
                message = "Не удалось подтвердить результат отправки."
        async with self.sessions.begin() as db:
            await db.execute(
                update(Review)
                .where(Review.id == review_id, Review.status == "sending")
                .values(
                    status=status,
                    error=message,
                    simulated=simulated and status == "published",
                    sent_at=datetime.now(UTC) if status == "published" else None,
                )
            )
            current, _ = await self.get_review(db, review_id, user_id)
            return current

    async def reconcile(self, shop: Shop) -> None:
        """Resolve old in-flight writes by reading marketplace state, without sending again."""
        if self.settings.marketplace_mock_mode or shop.reviews_mode != "live":
            return
        cutoff = datetime.now(UTC) - timedelta(minutes=15)
        async with self.sessions() as db:
            pending = list(
                await db.scalars(
                    select(Review)
                    .where(
                        Review.shop_id == shop.id,
                        Review.status.in_(("sending", "send_unknown")),
                        Review.sending_at < cutoff,
                    )
                    .order_by(Review.sending_at)
                    .limit(10)
                )
            )
        if not pending:
            return
        gateway = self.gateway(shop)
        async with gateway.http:
            for review in pending:
                try:
                    answered = not gateway.base_wb and await gateway.already_answered(
                        review.type,
                        review.external_id,
                        review.product_ref,
                    )
                except ReviewGatewayError:
                    return
                async with self.sessions.begin() as db:
                    await db.execute(
                        update(Review)
                        .where(
                            Review.id == review.id,
                            Review.status.in_(("sending", "send_unknown")),
                        )
                        .values(
                            status="published" if answered else "send_unknown",
                            sent_at=datetime.now(UTC) if answered else None,
                            error="Ответ подтверждён площадкой."
                            if answered
                            else "Результат отправки неизвестен. Проверьте ответ в кабинете площадки.",
                        )
                    )

    async def request_report(
        self,
        user_id: int,
        shop_id: int,
        article: str,
        start: datetime,
        end: datetime,
        *,
        scheduled: bool = False,
    ) -> int:
        async with self.sessions.begin() as db:
            await self.owned_shop(db, user_id, shop_id)
            values = dict(shop_id=shop_id, article=article, period_from=start, period_to=end, scheduled=scheduled)
            now = datetime.now(UTC)
            subscription = None
            report_hours = 0
            if not self.settings.marketplace_mock_mode:
                subscription = await subscription_for(db, user_id, lock=True)
                if subscription is None or not active(subscription, now):
                    raise ReviewError("Для отчёта нужна активная подписка.", 403)
                offer = await db.get(BillingOffer, subscription.plan)
                report_hours = offer.report_hours if offer else 168
            statement = insert(ReviewReport).values(**values).on_conflict_do_nothing().returning(ReviewReport.id)
            report_id = await db.scalar(statement)
            if report_id is None:
                existing = await db.scalar(select(ReviewReport).filter_by(**values).with_for_update())
                if existing.status == "failed":
                    existing.status = "pending"
                report_id = existing.id
            elif subscription is not None:
                if not report_hours or (subscription.report_allowed_at and now < subscription.report_allowed_at):
                    raise ReviewError("Лимит отчётов по тарифу исчерпан.", 429)
                if report_hours in (24, 168):
                    day = now.astimezone(MOSCOW).date()
                    days = 1 if report_hours == 24 else 7 - day.weekday()
                    next_day = day + timedelta(days=days)
                    subscription.report_allowed_at = datetime.combine(next_day, time.min, tzinfo=MOSCOW)
                else:
                    subscription.report_allowed_at = now + timedelta(hours=report_hours)
            return report_id

    async def run_report(self, report_id: int) -> None:
        async with self.sessions.begin() as db:
            report = await db.scalar(
                select(ReviewReport)
                .join(Shop, Shop.id == ReviewReport.shop_id)
                .where(
                    self.shop_scope(),
                    ReviewReport.id == report_id,
                    ReviewReport.status == "pending",
                )
                .with_for_update(of=ReviewReport, skip_locked=True)
            )
            if report is None:
                return
            if not self.settings.marketplace_mock_mode:
                owner = await db.scalar(select(Shop.user_id).where(Shop.id == report.shop_id))
                if not active(await subscription_for(db, owner), datetime.now(UTC)):
                    return
            query = select(Review).where(
                Review.shop_id == report.shop_id,
                Review.rating.between(1, 3),
                Review.received_at >= report.period_from,
                Review.received_at < report.period_to,
            )
            if report.article:
                query = query.where(Review.article == report.article)
            try:
                batches = []
                rows = await db.stream_scalars(query.order_by(Review.id).execution_options(yield_per=80))
                try:
                    async for reviews in rows.partitions(80):
                        batches.append(
                            await self.ai.analyze(
                                [
                                    {
                                        "rating": review.rating,
                                        "returned": review.returned,
                                        "text": review.text[:420],
                                        "pros": review.pros[:150],
                                        "cons": review.cons[:150],
                                    }
                                    for review in reviews
                                ]
                            )
                        )
                finally:
                    await rows.close()
                result = await self.ai.merge_reports(batches)
                report.result = {**result.model_dump(), "total_reviews": result.sample_size}
                report.status = "ready"
            except AIError as error:
                report.status = "failed"
                report.result = {"error": str(error)}
