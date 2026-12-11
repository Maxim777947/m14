"""Read-only gateways for the WB and Ozon product catalogs."""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import jwt
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential
from tenacity.wait import wait_base


class MarketplaceError(Exception):
    """A safe error without upstream payloads or credentials."""


class InvalidCredentials(MarketplaceError):
    """Credentials or permissions were rejected by the marketplace."""


@dataclass(frozen=True, slots=True)
class CatalogItem:
    external_id: str
    article: str
    name: str
    photo_url: str | None
    marketplace_sku: str | None = None
    category: str | None = None
    characteristics: dict[str, str] = field(default_factory=dict)


def photo_url(value: object) -> str | None:
    if isinstance(value, str):
        try:
            url = urlsplit(value)
            if url.scheme == "https" and url.hostname and not url.username and not url.password:
                return value
        except ValueError:
            pass
    return None


def retry_delay(error: BaseException | None) -> int:
    if isinstance(error, httpx.HTTPStatusError):
        for name in ("Retry-After", "X-Ratelimit-Retry"):
            value = error.response.headers.get(name, "")
            if value.isascii() and value.isdecimal() and len(value) < 10:
                return int(value)
    return 0


def is_retryable(error: BaseException) -> bool:
    if isinstance(error, httpx.TransportError):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return (error.response.status_code == 429 or error.response.status_code >= 500) and retry_delay(error) <= 5
    return False


class MarketplaceWait(wait_base):
    def __call__(self, retry_state) -> float:
        delay = retry_delay(retry_state.outcome.exception()) if retry_state.outcome else 0
        return max(delay, wait_exponential(multiplier=1, max=4)(retry_state))


@retry(retry=retry_if_exception(is_retryable), wait=MarketplaceWait(), stop=stop_after_attempt(3), reraise=True)
async def post(client: httpx.AsyncClient, path: str, payload: dict) -> httpx.Response:
    response = await client.post(path, json=payload)
    return response.raise_for_status()


class CatalogClient:
    def __init__(self, base_url: str, headers: dict[str, str]) -> None:
        self.http = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=4.0)

    async def __aenter__(self):
        await self.http.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.http.__aexit__(*exc)

    async def request(self, path: str, payload: dict) -> dict:
        try:
            response = await post(self.http, path, payload)
            data = response.json()
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (401, 403):
                raise InvalidCredentials from None
            raise MarketplaceError from None
        except (httpx.RequestError, ValueError):
            raise MarketplaceError from None
        if not isinstance(data, dict):
            raise MarketplaceError
        return data


class WildberriesClient(CatalogClient):
    def __init__(self, api_key: str, sandbox: bool = False) -> None:
        domain = "content-api-sandbox" if sandbox else "content-api"
        super().__init__(f"https://{domain}.wildberries.ru", {"Authorization": api_key})
        self.api_key = api_key

    async def cards(self, cursor: dict) -> dict:
        data = await self.request(
            "/content/v2/get/cards/list",
            {"settings": {"cursor": cursor, "filter": {"withPhoto": -1}, "sort": {"ascending": True}}},
        )
        if not isinstance(data.get("cards"), list) or not isinstance(data.get("cursor"), dict):
            raise MarketplaceError
        return data

    async def validate(self) -> str:
        # WB authenticates the token before we use its documented seller ID to deduplicate connections.
        await self.cards({"limit": 1})
        try:
            claims = jwt.decode(self.api_key, options={"verify_signature": False})
            return str(UUID(claims["sid"]))
        except (jwt.PyJWTError, KeyError, TypeError, ValueError, AttributeError):
            raise InvalidCredentials from None

    async def pages(self) -> AsyncIterator[list[CatalogItem]]:
        cursor = {"limit": 100}
        while True:
            data = await self.cards(cursor)
            items = []
            for card in data["cards"]:
                external_id = str(card["nmID"])
                article = card.get("vendorCode") or external_id
                photos = card.get("photos") or []
                first_photo = photos[0] if photos else {}
                image = photo_url(first_photo.get("c246x328")) or photo_url(first_photo.get("big"))
                characteristics = {
                    str(item["name"])[:100]: str(item["value"])[:255]
                    for item in (card.get("characteristics") or [])[:20]
                    if item.get("name") and item.get("value")
                }
                items.append(
                    CatalogItem(
                        external_id,
                        article,
                        card.get("title") or article,
                        image,
                        category=card.get("subjectName"),
                        characteristics=characteristics,
                    )
                )
            yield items
            if len(items) < cursor["limit"]:
                return
            next_cursor = {**cursor, "updatedAt": data["cursor"]["updatedAt"], "nmID": data["cursor"]["nmID"]}
            if next_cursor == cursor:
                raise MarketplaceError
            cursor = next_cursor


class OzonClient(CatalogClient):
    def __init__(self, api_key: str, client_id: str) -> None:
        super().__init__("https://api-seller.ozon.ru", {"Api-Key": api_key, "Client-Id": client_id})
        self.client_id = client_id

    async def product_list(self, last_id: str, limit: int) -> dict:
        data = await self.request(
            "/v3/product/list", {"filter": {"visibility": "ALL"}, "last_id": last_id, "limit": limit}
        )
        result = data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            raise MarketplaceError
        return result

    async def product_details(self, items: list[dict]) -> list[dict]:
        data = await self.request("/v3/product/info/list", {"product_id": [str(item["product_id"]) for item in items]})
        if not isinstance(data.get("items"), list):
            raise MarketplaceError
        return data["items"]

    async def validate(self) -> str:
        result = await self.product_list("", 1)
        if result["items"]:
            await self.product_details(result["items"])
        return self.client_id

    async def product_attributes(self, items: list[dict]) -> dict[str, dict]:
        """Get trusted dimensions and attributes with the catalog's read-only scope."""
        try:
            data = await self.request(
                "/v4/product/info/attributes",
                {"filter": {"product_id": [str(item["product_id"]) for item in items]}, "limit": 100},
            )
        except MarketplaceError:
            return {}
        return {str(item["id"]): item for item in data.get("result", [])}

    async def pages(self) -> AsyncIterator[list[CatalogItem]]:
        last_id = ""
        while True:
            result = await self.product_list(last_id, 100)
            if not result["items"]:
                return
            items = []
            attributes = await self.product_attributes(result["items"])
            for product in await self.product_details(result["items"]):
                external_id = str(product["id"])
                article = product.get("offer_id") or external_id
                primary = product.get("primary_image") or []
                if isinstance(primary, str):
                    primary = [primary]
                photos = primary + (product.get("images") or [])
                image = next((url for image in photos if (url := photo_url(image))), None)
                info = attributes.get(external_id, {})
                characteristics = {}
                for label, key in (("Ширина", "width"), ("Высота", "height"), ("Длина", "depth")):
                    if info.get(key) and info.get("dimension_unit"):
                        characteristics[label] = f"{info[key]} {info['dimension_unit']}"
                if info.get("weight") and info.get("weight_unit"):
                    characteristics["Вес"] = f"{info['weight']} {info['weight_unit']}"
                sku = product.get("sku") or next(
                    (source.get("sku") for source in (product.get("sources") or []) if source.get("sku")), None
                )
                category = info.get("description_category_id") or product.get("description_category_id")
                items.append(
                    CatalogItem(
                        external_id,
                        article,
                        product.get("name") or article,
                        image,
                        str(sku) if sku else None,
                        str(category) if category else None,
                        characteristics,
                    )
                )
            yield items
            next_id = result.get("last_id")
            if not next_id:
                return
            if next_id == last_id:
                raise MarketplaceError
            last_id = next_id


def catalog_client(marketplace: str, api_key: str, external_id: str, sandbox: bool) -> WildberriesClient | OzonClient:
    if marketplace == "wb":
        return WildberriesClient(api_key, sandbox)
    if marketplace == "ozon":
        return OzonClient(api_key, external_id)
    raise MarketplaceError
