"""Owner-scoped settings, inbox and analytics endpoints."""

from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq.exceptions import SendTaskError

from app.adapters.http.auth import bearer, invalid_session
from app.adapters.http.catalog import MAX_ID, CatalogRoute, Marketplace, ResourceId
from app.application.auth import SessionService
from app.application.reviews import MOSCOW, ReviewError, ReviewService
from app.domain.reviews import Analysis, Kind, ReplyText, ReviewRules
from app.infrastructure.db.models import Review, ReviewPolicy, ReviewReport, Shop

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


def report_view(report: ReviewReport) -> ReportView:
    return ReportView(
        id=report.id,
        shop_id=report.shop_id,
        article=report.article,
        period_from=report.period_from,
        period_to=report.period_to,
        status=report.status,
        result=ReportResult.model_validate(report.result) if report.status == "ready" else None,
        error=(report.result or {}).get("error"),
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
    ) -> ReviewPage:
        query = (
            select(Review)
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
        if before is not None:
            query = query.where(Review.id < before)
        limit = 30
        rows = list(await db.scalars(query.order_by(Review.id.desc()).limit(limit + 1)))
        return ReviewPage(
            items=[ReviewView.model_validate(review) for review in rows[:limit]],
            next_before=rows[limit - 1].id if len(rows) > limit else None,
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
        return await workflow(service.edit(user_id, review_id, data.text))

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
        return [report_view(row) for row in rows]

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
