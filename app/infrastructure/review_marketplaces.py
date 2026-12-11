"""Marketplace feedback transport, rate limits and conservative write handling."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import jwt
from redis.asyncio import Redis
from tenacity import RetryCallState, retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.domain.reviews import IncomingReview, Kind
from app.infrastructure.marketplaces import retry_delay


class ReviewGatewayError(Exception):
    """External API rejected or could not complete the request."""


class Deferred(ReviewGatewayError):
    """The local or upstream rate limiter rejected the request before processing."""


class AmbiguousWrite(ReviewGatewayError):
    """A submitted response may have reached the marketplace."""


class RetryableRead(ReviewGatewayError):
    """A temporary upstream read failure."""


def retry_wait(state: RetryCallState) -> float:
    return wait_exponential(multiplier=1, max=4)(state)


DEMO_REVIEWS = (
    (1, 2, "Упаковка помялась при доставке.", "", "Коробка порвана", True),
    (2, 1, "Ожидала другой размер. На фото выглядит больше.", "", "", False),
    (3, 3, "Товар хороший, но упаковку нужно усилить.", "Приятный цвет", "", False),
    (4, 5, "", "", "", False),
    (5, 5, "Хорошее качество, спасибо!", "", "", False),
)


def demo_page(marketplace: str) -> list[IncomingReview]:
    """Return stable fixtures that are safe to poll repeatedly."""
    prefix = "WB" if marketplace == "wb" else "OZON"
    date = datetime.now(UTC)
    return [
        IncomingReview(
            external_id=f"demo-{index}",
            type="review",
            rating=rating,
            buyer="Анна",
            article=f"{prefix}-DEMO-00{1 + (index - 1) % 3}",
            text=text,
            pros=pros,
            cons=cons,
            returned=returned,
            received_at=date - timedelta(hours=index),
        )
        for index, rating, text, pros, cons, returned in DEMO_REVIEWS
    ] + [
        IncomingReview(
            external_id="demo-1",
            type="question",
            article=f"{prefix}-DEMO-001",
            text="Какие размеры у товара?",
            received_at=date,
            buyer="Ирина",
        )
    ]


class ReviewGateway:
    """Use seller-scoped Redis throttling across API and worker processes."""

    def __init__(
        self,
        redis: Redis,
        marketplace: str,
        seller: str,
        api_key: str,
        sandbox: bool,
        ozon_interval: float,
    ) -> None:
        self.redis = redis
        self.marketplace = marketplace
        self.base_wb = False
        if marketplace == "wb":
            domain = "feedbacks-api-sandbox" if sandbox else "feedbacks-api"
            url, headers = f"https://{domain}.wildberries.ru", {"Authorization": api_key}
            claims = jwt.decode(api_key, options={"verify_signature": False})
            self.base_wb = not sandbox and claims.get("acc", 1) == 1
            self.interval = 720 if self.base_wb else 1.01 if sandbox else 0.35
        else:
            url, headers = "https://api-seller.ozon.ru", {"Client-Id": seller, "Api-Key": api_key}
            self.interval = ozon_interval
        self.key = f"reviews:rate:{marketplace}:{seller}"
        self.http = httpx.AsyncClient(base_url=url, headers=headers, timeout=12)

    async def throttle(self) -> None:
        """Reserve a request slot or defer a long wait to the scheduled worker."""
        for _ in range(3):
            if await self.redis.set(self.key, "1", nx=True, px=int(self.interval * 1000)):
                return
            delay = await self.redis.pttl(self.key)
            if delay > 5000:
                break
            await asyncio.sleep(max(0.01, delay / 1000))
        raise Deferred("Пауза по лимиту запросов площадки.")

    async def request(self, method: str, path: str, *, write: bool = False, **kwargs) -> dict:
        await self.throttle()
        try:
            response = await self.http.request(method, path, **kwargs)
        except httpx.RequestError:
            if write:
                raise AmbiguousWrite from None
            raise RetryableRead from None
        if response.status_code == 429:
            error = httpx.HTTPStatusError("Rate limit", request=response.request, response=response)
            delay = max(self.interval, retry_delay(error) or 1)
            await self.redis.set(self.key, "1", px=int(delay * 1000))
            raise Deferred("Площадка ограничила частоту запросов.")
        if response.status_code >= 500:
            if write:
                raise AmbiguousWrite
            raise RetryableRead
        if response.is_error or response.is_redirect:
            raise ReviewGatewayError(f"Площадка отклонила запрос (HTTP {response.status_code}).")
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError:
            if write:
                raise AmbiguousWrite from None
            raise ReviewGatewayError("Площадка вернула непонятный ответ.") from None
        if payload.get("error"):
            raise ReviewGatewayError("Площадка отклонила действие.")
        return payload

    @retry(
        retry=retry_if_exception_type((RetryableRead, Deferred)),
        wait=retry_wait,
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def read(self, method: str, path: str, **kwargs) -> dict:
        return await self.request(method, path, **kwargs)

    async def pages(self, kind: Kind) -> AsyncIterator[list[IncomingReview]]:
        if self.marketplace == "wb":
            awaitable = self.wb_pages(kind)
        else:
            awaitable = self.ozon_pages(kind)
        async for page in awaitable:
            yield page

    async def wb_pages(self, kind: Kind) -> AsyncIterator[list[IncomingReview]]:
        field = "feedbacks" if kind == "review" else "questions"
        limit = 100
        cursor_key = f"{self.key}:poll:{kind}"
        start = int(await self.redis.get(cursor_key) or 0) if self.base_wb else 0
        for offset in range(start, 10000 if field == "feedbacks" else 1000, limit):
            result = await self.read(
                "GET",
                f"/api/v1/{field}",
                params={"isAnswered": "false", "take": limit, "skip": offset, "order": "dateDesc"},
            )
            rows = result["data"][field]
            yield [
                IncomingReview(
                    external_id=row["id"],
                    type=kind,
                    received_at=row["createdDate"],
                    product_ref=str(row.get("productDetails", {}).get("nmId") or ""),
                    article=(row.get("productDetails", {}).get("supplierArticle") or "")[:255],
                    product_name=(row.get("productDetails", {}).get("productName") or "")[:255],
                    text=row.get("text") or "",
                    pros=row.get("pros") or "",
                    cons=row.get("cons") or "",
                    rating=row.get("productValuation") if kind == "review" else None,
                    buyer=(row.get("userName") or "")[:255],
                    returned=row.get("orderStatus") == "returned",
                )
                for row in rows
                if not row.get("answer")
            ]
            if self.base_wb:
                await self.redis.set(cursor_key, offset + limit if len(rows) == limit else 0)
                break
            if len(rows) < limit:
                break

    async def ozon_pages(self, kind: Kind) -> AsyncIterator[list[IncomingReview]]:
        states = ("NEW", "VIEWED") if kind == "review" else ("UNPROCESSED",)
        for state in states:
            async for page in self.ozon_status_pages(kind, state):
                yield page

    async def ozon_status_pages(self, kind: Kind, state: str) -> AsyncIterator[list[IncomingReview]]:
        last_id = ""
        field = "reviews" if kind == "review" else "questions"
        path = "/v2/review/list" if kind == "review" else "/v1/question/list"
        while True:
            payload = {"last_id": last_id, "limit": 100}
            if kind == "review":
                payload.update(filters={"status": state}, sort_dir="DESC")
            else:
                payload["filter"] = {"status": state}
            result = await self.read("POST", path, json=payload)
            yield [
                IncomingReview(
                    external_id=row.get("id") or row["question_id"],
                    type=kind,
                    received_at=row.get("published_at") or row["created_at"],
                    product_ref=str(row.get("sku") or ""),
                    text=row.get("text") or "",
                    article=(row.get("offer_id") or "")[:255],
                    buyer=(row.get("author_name") or "")[:255],
                    product_name=(row.get("product_name") or "")[:255],
                    pros=row.get("pros") or "",
                    cons=row.get("cons") or "",
                    returned=str(row.get("order_status", "")).casefold() == "returned",
                    rating=row.get("rating") if kind == "review" else None,
                )
                for row in result[field]
            ]
            cursor = result.get("last_id")
            if not cursor or result.get("has_next") is False:
                break
            if cursor == last_id:
                raise ReviewGatewayError("Повторяющийся курсор площадки.")
            last_id = cursor

    async def already_answered(self, kind: str, external_id: str, product_ref: str) -> bool:
        """Check seller-authored responses before writing to the marketplace."""
        if self.marketplace == "wb":
            if self.base_wb:
                # The answer call must fit into the single request slot. WB limits replies to one per item.
                return False
            data = await self.read(
                "GET", f"/api/v1/{kind if kind == 'question' else 'feedback'}", params={"id": external_id}
            )
            return bool(data["data"].get("answer"))
        if kind == "review":
            offset = 0
            while True:
                data = await self.read(
                    "POST",
                    "/v1/review/comment/list",
                    json={"review_id": external_id, "limit": 100, "offset": offset, "sort_dir": "DESC"},
                )
                if any(comment.get("is_owner") for comment in data["comments"]):
                    return True
                next_offset = data.get("offset", 0)
                if len(data["comments"]) < 100 or next_offset <= offset:
                    return False
                offset = next_offset
        data = await self.read(
            "POST", "/v1/question/answer/list", json={"question_id": external_id, "sku": product_ref}
        )
        return any(answer.get("is_owner") or answer.get("author_type") == "SELLER" for answer in data["answers"])

    @retry(
        retry=retry_if_exception_type(Deferred),
        wait=retry_wait,
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def publish(self, kind: str, external_id: str, product_ref: str, text: str) -> None:
        """Retry confirmed rate-limit rejections. Transport errors and 5xx stay ambiguous."""
        if self.marketplace == "wb":
            if kind == "review":
                await self.request(
                    "POST", "/api/v1/feedbacks/answer", write=True, json={"id": external_id, "text": text}
                )
            else:
                await self.request(
                    "PATCH",
                    "/api/v1/questions",
                    write=True,
                    json={"id": external_id, "state": "wbRu", "answer": {"text": text}},
                )
        elif kind == "review":
            await self.request(
                "POST",
                "/v1/review/comment/create",
                write=True,
                json={"review_id": external_id, "text": text, "mark_review_as_processed": True},
            )
        else:
            await self.request(
                "POST",
                "/v1/question/answer/create",
                write=True,
                json={"question_id": external_id, "sku": product_ref, "text": text},
            )
