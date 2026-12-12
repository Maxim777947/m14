"""Owner-scoped settings, inbox and analytics endpoints."""

import csv
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq.exceptions import SendTaskError

from app.adapters.http.auth import bearer, invalid_session
from app.adapters.http.catalog import MAX_ID, CatalogRoute, Marketplace, ResourceId
from app.application.auth import SessionService
from app.application.billing import active, subscription_for
from app.application.reviews import MOSCOW, ReviewError, ReviewService, review_content
from app.domain.reviews import Analysis, Kind, ReplyText, ReviewRules
from app.infrastructure.db.models import BillingOffer, Review, ReviewPolicy, ReviewReport, Shop

ReviewStatus = Literal[
    "new",
    "generating",
    "draft_ready",
    "published",
    "generation_error",
    "send_error",
    "sending",
    "send_unknown",
    "ignored",
]


class ReviewView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    type: Kind
    article: str
    product_name: str
    buyer: str
    rating: int | None
    text: str
    pros: str
    cons: str
    returned: bool
    received_at: datetime
    status: ReviewStatus
    draft: str | None
    error: str | None
    simulated: bool


class ReviewPage(BaseModel):
    items: list[ReviewView]
    next_before: int | None
    page: int | None = None
    total_pages: int | None = None
    total: int | None = None


class DraftInput(BaseModel):
    text: ReplyText


class ReportInput(BaseModel):
    shop_id: int = Field(gt=0, le=MAX_ID)
    article: str = Field(default="", max_length=255)
    date_from: date
    date_to: date


class ReportResult(Analysis):
    total_reviews: int = 0


class ReportView(BaseModel):
    id: int
    shop_id: int
    article: str
    period_from: datetime
    period_to: datetime
    status: Literal["pending", "ready", "failed"]
    result: ReportResult | None
    error: str | None
    can_export: bool = False


def report_view(report: ReviewReport, *, can_export: bool = False) -> ReportView:
    return ReportView(
        id=report.id,
        shop_id=report.shop_id,
        article=report.article,
        period_from=report.period_from,
        period_to=report.period_to,
        status=report.status,
        result=ReportResult.model_validate(report.result) if report.status == "ready" else None,
        error=(report.result or {}).get("error"),
        can_export=can_export and report.status == "ready",
    )


async def workflow[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except ReviewError as error:
        raise HTTPException(error.status, str(error)) from None


def create_reviews_router(
    auth: SessionService,
    service: ReviewService,
    enqueue_poll: Callable[..., Awaitable[object]],
    enqueue_report: Callable[[int], Awaitable[object]],
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", route_class=CatalogRoute, tags=["reviews"])

    async def owner(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> int:
        account = await auth.current_account(credentials.credentials) if credentials else None
        if account is None:
            raise invalid_session()
        return account.id

    async def database():
        async with service.sessions() as db:
            yield db

    Owner = Annotated[int, Depends(owner)]
    Database = Annotated[AsyncSession, Depends(database)]

    async def export_allowed(db: AsyncSession, user_id: int) -> bool:
        subscription = await subscription_for(db, user_id)
        if subscription is None or not active(subscription, datetime.now(UTC)):
            return False
        offer = await db.get(BillingOffer, subscription.plan)
        return offer is not None and offer.report_export

    @router.get("/shops/{shop_id}/review-rules")
    async def read_rules(shop_id: ResourceId, user_id: Owner, db: Database) -> ReviewRules:
        await workflow(service.owned_shop(db, user_id, shop_id))
        return await service.policies(db, shop_id)

    @router.put("/shops/{shop_id}/review-rules")
    async def write_rules(shop_id: ResourceId, data: ReviewRules, user_id: Owner, db: Database) -> ReviewRules:
        await workflow(service.owned_shop(db, user_id, shop_id))
        statement = insert(ReviewPolicy).values(shop_id=shop_id, settings=data.model_dump())
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[ReviewPolicy.shop_id],
                set_={"settings": statement.excluded.settings},
            )
        )
        await db.commit()
        return data

    @router.get("/reviews")
    async def list_reviews(
        user_id: Owner,
        db: Database,
        shop_id: Annotated[int | None, Query(gt=0, le=MAX_ID)] = None,
        marketplace: Marketplace | None = None,
        rating: Annotated[int | None, Query(ge=1, le=5)] = None,
        kind: Kind | None = None,
        status: ReviewStatus | None = None,
        before: Annotated[int | None, Query(gt=0, le=MAX_ID)] = None,
        page: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    ) -> ReviewPage:
        query = (
            select(Review, Shop)
            .join(Shop, Shop.id == Review.shop_id)
            .where(
                service.shop_scope(),
                Shop.user_id == user_id,
            )
        )
        for field, value in (
            (Shop.id, shop_id),
            (Shop.marketplace, marketplace),
            (Review.rating, rating),
            (Review.type, kind),
            (Review.status, status),
        ):
            if value is not None:
                query = query.where(field == value)
        limit = 30
        total = total_pages = current_page = None
        if page is not None or before is not None:
            matching_ids = query.with_only_columns(Review.id).subquery()
            counts = select(func.count()).select_from(matching_ids)
            if before is not None:
                counts = counts.add_columns(func.count().filter(matching_ids.c.id >= before))
            total, *preceding = (await db.execute(counts)).one()
            total_pages = (total + limit - 1) // limit
            requested_page = page if page is not None else preceding[0] // limit + 1
            current_page = min(requested_page, max(1, total_pages))
            if page is not None:
                query = query.offset((current_page - 1) * limit)
            else:
                query = query.where(Review.id < before)
        rows = (await db.execute(query.order_by(Review.id.desc()).limit(limit + 1))).all()
        return ReviewPage(
            items=[
                ReviewView.model_validate(review).model_copy(update=review_content(shop, review))
                for review, shop in rows[:limit]
            ],
            next_before=rows[limit - 1][0].id if len(rows) > limit else None,
            page=current_page,
            total_pages=total_pages,
            total=total,
        )

    @router.post("/reviews/poll", status_code=202)
    async def poll_demo(user_id: Owner) -> dict[str, bool]:
        if not service.settings.marketplace_mock_mode:
            raise HTTPException(404, "Ручной импорт доступен в деморежиме.")
        try:
            await enqueue_poll(user_id=user_id)
        except SendTaskError:
            raise HTTPException(503, "Очередь отзывов временно недоступна.") from None
        return {"queued": True}

    @router.patch("/reviews/{review_id}/draft")
    async def edit_review(review_id: ResourceId, data: DraftInput, user_id: Owner) -> ReviewView:
        return await workflow(service.edit(user_id, review_id, data.text, allow_skipped=True))

    @router.post("/reviews/{review_id}/regenerate")
    async def generate_review(review_id: ResourceId, user_id: Owner) -> ReviewView:
        return await workflow(service.generate(review_id, user_id))

    @router.post("/reviews/{review_id}/publish")
    async def publish_review(review_id: ResourceId, user_id: Owner) -> ReviewView:
        return await workflow(service.publish(review_id, user_id))

    @router.post("/reviews/{review_id}/skip")
    async def skip_review(review_id: ResourceId, user_id: Owner) -> ReviewView:
        return await workflow(service.skip(user_id, review_id))

    @router.get("/review-reports")
    async def list_reports(user_id: Owner, db: Database) -> list[ReportView]:
        can_export = await export_allowed(db, user_id)
        rows = await db.scalars(
            select(ReviewReport)
            .join(Shop, Shop.id == ReviewReport.shop_id)
            .where(
                service.shop_scope(),
                Shop.user_id == user_id,
            )
            .order_by(ReviewReport.id.desc())
            .limit(30)
        )
        return [report_view(row, can_export=can_export) for row in rows]

    @router.get("/review-reports/{report_id}/export", response_class=Response,
                responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}})
    async def export_report(report_id: ResourceId, user_id: Owner, db: Database) -> Response:
        report = await db.scalar(select(ReviewReport).join(Shop, Shop.id == ReviewReport.shop_id).where(
            ReviewReport.id == report_id, Shop.user_id == user_id, service.shop_scope(), ReviewReport.status == "ready",
        ))
        if report is None:
            raise HTTPException(404, "Готовый отчёт не найден.")
        if not await export_allowed(db, user_id):
            raise HTTPException(403, "Экспорт недоступен на текущем тарифе.")
        result = ReportResult.model_validate(report.result)
        output = StringIO()
        writer = csv.writer(output, delimiter=";")
        writer.writerow(["Причина", "Отзывы", "Доля, %"])
        for reason in result.reasons:
            writer.writerow([csv_text(reason.reason), reason.count, reason.percent])
        writer.writerow(["Рекомендации"])
        writer.writerows([csv_text(item)] for item in result.recommendations)
        return Response(
            "\ufeff" + output.getvalue(), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="m14-report-{report_id}.csv"',
                     "Cache-Control": "no-store"},
        )

    @router.post("/review-reports", status_code=202)
    async def create_report(data: ReportInput, user_id: Owner) -> dict[str, int]:
        if not date(2000, 1, 1) <= data.date_from <= data.date_to < date.max:
            raise HTTPException(422, "Проверьте даты отчёта.")
        start = datetime.combine(data.date_from, time.min, tzinfo=MOSCOW)
        end = datetime.combine(data.date_to + timedelta(days=1), time.min, tzinfo=MOSCOW)
        report_id = await workflow(service.request_report(user_id, data.shop_id, data.article.strip(), start, end))
        try:
            await enqueue_report(report_id)
        except SendTaskError:
            # Periodic polling also picks up durable pending reports.
            pass
        return {"id": report_id}

    return router


def csv_text(value: str) -> str:
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
