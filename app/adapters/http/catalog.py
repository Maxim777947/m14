"""Owner-scoped endpoints for shop connections and the product catalog."""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq.exceptions import SendTaskError

from app.adapters.http.auth import bearer, invalid_session
from app.application.auth import SessionService
from app.application.billing import active, subscription_for
from app.infrastructure.db.models import BillingOffer, Product, Shop, User
from app.infrastructure.demo_catalog import DEMO_SHOP_EXTERNAL_ID
from app.infrastructure.marketplaces import InvalidCredentials, MarketplaceError, catalog_client

logger = logging.getLogger(__name__)
Marketplace = Literal["wb", "ozon"]
ReviewsMode = Literal["test", "live"]
ShopName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
MAX_ID = 2**63 - 1
ResourceId = Annotated[int, Path(gt=0, le=MAX_ID)]


class CatalogRoute(APIRoute):
    """Keep submitted secrets out of validation responses."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError as error:
                response = JSONResponse(
                    {
                        "detail": [
                            {"loc": item["loc"], "msg": item["msg"], "type": item["type"]} for item in error.errors()
                        ]
                    },
                    status_code=422,
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return route


class ShopCreate(BaseModel):
    """Credentials and display name for a new connection."""

    name: ShopName
    marketplace: Marketplace
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    client_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")
    sandbox: bool = False


class ShopUpdate(BaseModel):
    """Settings and optional replacement key for the same seller account."""

    name: ShopName | None = None
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    reviews_mode: ReviewsMode | None = None


class ShopView(BaseModel):
    """Public shop data with a masked credential."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    marketplace: Marketplace
    sandbox: bool
    api_key_masked: str | None
    reviews_mode: ReviewsMode
    repricer_mode: Literal["coming_soon"] = "coming_soon"
    sync_status: Literal["idle", "pending", "ready", "failed"]


class CatalogConfig(BaseModel):
    """Marketplaces mode used by the dashboard and worker."""

    mock_mode: bool


class ProductView(BaseModel):
    """A synced product and locally edited keywords."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    external_id: str
    name: str
    article: str
    photo_url: str | None
    seo_keywords: list[str]


class ProductPage(BaseModel):
    """A page of matching products with numbered pagination and a legacy cursor."""

    items: list[ProductView]
    next_after: int | None
    page: int | None = None
    total_pages: int | None = None
    total: int | None = None


class ProductUpdate(BaseModel):
    """Keywords supplied to the AI for this product."""

    seo_keywords: list[Keyword] = Field(max_length=5)

    @field_validator("seo_keywords")
    @classmethod
    def check_keyword_count(cls, keywords: list[str]) -> list[str]:
        phrases = list(dict.fromkeys(keywords))
        if len(phrases) == 1:
            raise ValueError("Укажите 2–5 разных SEO-фраз или очистите список.")
        return phrases


async def validate_key(marketplace: str, api_key: str, client_id: str, sandbox: bool) -> str:
    """Verify access at the selected marketplace and obtain the seller identifier."""
    if not api_key or any(not 33 <= ord(character) <= 126 for character in api_key):
        raise HTTPException(422, "Проверьте формат API-ключа.")
    try:
        async with catalog_client(marketplace, api_key, client_id, sandbox) as client:
            return await client.validate()
    except InvalidCredentials:
        raise HTTPException(422, "Маркетплейс отклонил ключ. Проверьте права доступа и данные подключения.") from None
    except MarketplaceError:
        raise HTTPException(502, "Не удалось проверить ключ через маркетплейс. Повторите попытку позже.") from None


def create_catalog_router(
    auth: SessionService,
    sessions: async_sessionmaker,
    fernet: Fernet | None,
    enqueue: Callable[[int, str], Awaitable[object]],
    *,
    mock_mode: bool = False,
) -> APIRouter:
    """Build the shop and product routes with the shared account session."""
    router = APIRouter(prefix="/api/v1", route_class=CatalogRoute)

    async def owner(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> int:
        account = await auth.current_account(credentials.credentials) if credentials else None
        if account is None:
            raise invalid_session()
        return account.id

    async def database():
        async with sessions() as session:
            yield session

    Owner = Annotated[int, Depends(owner)]
    Database = Annotated[AsyncSession, Depends(database)]

    def owned_shops(user_id: int):
        demo_shop = Shop.external_id == DEMO_SHOP_EXTERNAL_ID
        return select(Shop).where(Shop.user_id == user_id, demo_shop if mock_mode else ~demo_shop)

    async def get_owned_shop(db: AsyncSession, user_id: int, shop_id: int, *, lock: bool = False) -> Shop:
        query = owned_shops(user_id).where(Shop.id == shop_id)
        shop = await db.scalar(query.with_for_update() if lock else query)
        if shop is None:
            raise HTTPException(404, "Магазин не найден.")
        return shop

    def cipher() -> Fernet:
        if fernet is None:
            raise HTTPException(503, "Хранилище ключей магазинов не настроено.")
        return fernet

    async def schedule(db: AsyncSession, shop: Shop) -> Shop:
        """Publish the committed job and expose any enqueue failure for retry."""
        sync_id = shop.sync_id
        if sync_id is not None:
            try:
                await enqueue(shop.id, sync_id)
            except SendTaskError:
                logger.warning("Could not enqueue catalog sync for shop %d", shop.id)
                await db.execute(
                    update(Shop)
                    .where(Shop.id == shop.id, Shop.sync_id == sync_id, Shop.sync_status == "pending")
                    .values(sync_status="failed")
                )
                await db.commit()
        return shop

    def set_key(shop: Shop, api_key: str, encryption: Fernet) -> None:
        shop.api_key_encrypted = encryption.encrypt(api_key.encode()).decode()
        shop.api_key_masked = f"{api_key[:6]}...{api_key[-3:]}" if len(api_key) > 12 else "***"

    def prepare_sync(shop: Shop) -> None:
        shop.sync_id = uuid4().hex
        shop.sync_status = "pending"

    @router.get("/catalog/config", tags=["shops"])
    async def catalog_config(_user_id: Owner) -> CatalogConfig:
        return CatalogConfig(mock_mode=mock_mode)

    @router.get("/shops", tags=["shops"])
    async def list_shops(user_id: Owner, db: Database) -> list[ShopView]:
        return list(await db.scalars(owned_shops(user_id).order_by(Shop.id)))

    @router.post("/shops", status_code=201, tags=["shops"])
    async def create_shop(data: ShopCreate, user_id: Owner, db: Database) -> ShopView:
        shop = Shop(
            user_id=user_id,
            marketplace=data.marketplace,
            name=data.name,
            reviews_mode="test",
            sandbox=data.sandbox,
        )
        if mock_mode:
            if data.api_key is not None or data.client_id is not None or data.sandbox:
                raise HTTPException(422, "Для демомагазина достаточно выбрать площадку и указать название.")
            shop.external_id = DEMO_SHOP_EXTERNAL_ID
        else:
            if data.api_key is None:
                raise HTTPException(422, "Укажите API-ключ магазина.")
            if data.marketplace == "ozon" and (data.client_id is None or data.sandbox):
                raise HTTPException(422, "Для Ozon укажите Client ID. Песочница доступна для Wildberries.")
            if data.marketplace == "wb" and data.client_id is not None:
                raise HTTPException(422, "Wildberries не использует Client ID.")
            encryption = cipher()
            api_key = data.api_key.get_secret_value().strip()
            seller_id = await validate_key(data.marketplace, api_key, data.client_id or "", data.sandbox)
            # Keep WB sandbox and production connections distinct even when WB returns the same seller ID.
            shop.external_id = f"sandbox:{seller_id}" if data.sandbox else seller_id
            set_key(shop, api_key, encryption)
        prepare_sync(shop)
        if not mock_mode:
            await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
            subscription = await subscription_for(db, user_id)
            if subscription is None or not active(subscription, datetime.now(UTC)):
                raise HTTPException(403, "Для подключения магазина нужна активная подписка.")
            offer = await db.get(BillingOffer, subscription.plan)
            if offer is not None:
                connected = await db.scalar(select(func.count()).select_from(owned_shops(user_id).subquery()))
                if connected >= offer.shops:
                    raise HTTPException(409, "Достигнут лимит магазинов по тарифу.")
        statement = insert(Shop).values(
            user_id=shop.user_id,
            marketplace=shop.marketplace,
            external_id=shop.external_id,
            name=shop.name,
            sandbox=shop.sandbox,
            api_key_encrypted=shop.api_key_encrypted,
            api_key_masked=shop.api_key_masked,
            sync_status=shop.sync_status,
            sync_id=shop.sync_id,
        )
        created = await db.scalar(
            statement.on_conflict_do_nothing(
                index_elements=[Shop.user_id, Shop.marketplace, Shop.external_id]
            ).returning(Shop)
        )
        if created is None:
            if mock_mode:
                raise HTTPException(409, "Демомагазин этой площадки уже подключён.")
            raise HTTPException(409, "Этот магазин уже подключён.")
        await db.commit()
        return await schedule(db, created)

    @router.get("/shops/{shop_id}", tags=["shops"])
    async def read_shop(shop_id: ResourceId, user_id: Owner, db: Database) -> ShopView:
        return await get_owned_shop(db, user_id, shop_id)

    @router.patch("/shops/{shop_id}", tags=["shops"])
    async def update_shop(shop_id: ResourceId, data: ShopUpdate, user_id: Owner, db: Database) -> ShopView:
        if data.api_key is not None:
            if mock_mode:
                raise HTTPException(422, "Демомагазину не нужен API-ключ.")
            encryption = cipher()
            shop = await get_owned_shop(db, user_id, shop_id)
            marketplace, external_id, sandbox = shop.marketplace, shop.external_id, shop.sandbox
            await db.rollback()
            api_key = data.api_key.get_secret_value().strip()
            seller_id = await validate_key(marketplace, api_key, external_id, sandbox)
            if (f"sandbox:{seller_id}" if sandbox else seller_id) != external_id:
                raise HTTPException(422, "API-ключ принадлежит другому магазину.")
        shop = await get_owned_shop(db, user_id, shop_id, lock=True)
        if data.api_key is not None:
            set_key(shop, api_key, encryption)
            prepare_sync(shop)
        if data.name is not None:
            shop.name = data.name
        if data.reviews_mode is not None:
            shop.reviews_mode = data.reviews_mode
        await db.commit()
        return await schedule(db, shop) if data.api_key is not None else shop

    @router.delete("/shops/{shop_id}", status_code=204, tags=["shops"])
    async def delete_shop(shop_id: ResourceId, user_id: Owner, db: Database) -> None:
        shop = await get_owned_shop(db, user_id, shop_id, lock=True)
        await db.delete(shop)
        await db.commit()

    @router.post("/shops/{shop_id}/sync", status_code=202, tags=["shops"])
    async def retry_sync(shop_id: ResourceId, user_id: Owner, db: Database) -> ShopView:
        shop = await get_owned_shop(db, user_id, shop_id, lock=True)
        if not mock_mode:
            cipher()
            if shop.api_key_encrypted is None:
                raise HTTPException(409, "Сначала укажите ключ магазина.")
        prepare_sync(shop)
        await db.commit()
        return await schedule(db, shop)

    @router.get("/products", tags=["products"])
    async def list_products(
        user_id: Owner,
        db: Database,
        q: Annotated[str, Query(max_length=255)] = "",
        shop_id: Annotated[int | None, Query(gt=0, le=MAX_ID)] = None,
        after: Annotated[int, Query(ge=0, le=MAX_ID)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        page: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    ) -> ProductPage:
        shops = owned_shops(user_id)
        if shop_id is not None:
            shops = shops.where(Shop.id == shop_id)
        query = select(Product).where(Product.shop_id.in_(shops.with_only_columns(Shop.id)))
        if article := q.strip():
            query = query.where(
                or_(
                    Product.article.icontains(article, autoescape=True),
                    Product.external_id.icontains(article, autoescape=True),
                )
            )
        total = total_pages = current_page = None
        if page is not None or after:
            matching_ids = query.with_only_columns(Product.id).subquery()
            counts = select(func.count(), func.count().filter(matching_ids.c.id <= after)).select_from(matching_ids)
            total, preceding = (await db.execute(counts)).one()
            total_pages = (total + limit - 1) // limit
            current_page = min(page if page is not None else preceding // limit + 1, max(total_pages, 1))

        if page is None:
            query = query.where(Product.id > after)
        else:
            query = query.offset((current_page - 1) * limit)
        products = list(await db.scalars(query.order_by(Product.id).limit(limit + 1)))
        return ProductPage(
            items=[ProductView.model_validate(product) for product in products[:limit]],
            next_after=products[limit - 1].id if len(products) > limit else None,
            page=current_page,
            total_pages=total_pages,
            total=total,
        )

    @router.patch("/products/{product_id}", tags=["products"])
    async def update_product(product_id: ResourceId, data: ProductUpdate, user_id: Owner, db: Database) -> ProductView:
        shop_ids = owned_shops(user_id).with_only_columns(Shop.id)
        product = await db.scalar(
            update(Product)
            .where(Product.id == product_id, Product.shop_id.in_(shop_ids))
            .values(seo_keywords=data.seo_keywords)
            .returning(Product)
        )
        if product is None:
            raise HTTPException(404, "Товар не найден.")
        await db.commit()
        return product

    return router
