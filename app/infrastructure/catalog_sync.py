"""Taskiq import of marketplace product cards into PostgreSQL."""

import logging
from itertools import batched

from cryptography.fernet import Fernet
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infrastructure.db.models import Product, Shop
from app.infrastructure.demo_catalog import DEMO_PRODUCTS, DEMO_SHOP_EXTERNAL_ID
from app.infrastructure.marketplaces import CatalogItem, catalog_client

logger = logging.getLogger(__name__)


async def fetch_catalog(shop: Shop, fernet: Fernet | None, mock_mode: bool) -> dict[str, CatalogItem]:
    """Load fixtures locally or fetch all pages from an authenticated marketplace."""
    is_demo = shop.external_id == DEMO_SHOP_EXTERNAL_ID
    if is_demo != mock_mode:
        raise ValueError("Shop belongs to a different marketplace mode")
    if is_demo:
        return {item.external_id: item for item in DEMO_PRODUCTS[shop.marketplace]}

    if fernet is None or shop.api_key_encrypted is None:
        raise ValueError("Shop encryption is unavailable")
    api_key = fernet.decrypt(shop.api_key_encrypted.encode()).decode()
    items: dict[str, CatalogItem] = {}
    async with catalog_client(shop.marketplace, api_key, shop.external_id, shop.sandbox) as client:
        async for page in client.pages():
            items.update((item.external_id, item) for item in page)
    return items


def register_catalog_sync(broker, sessions: async_sessionmaker, fernet: Fernet | None, *, mock_mode: bool = False):
    """Register the same task on the API producer and the Taskiq worker."""

    @broker.task(task_name="sync_shop_products")
    async def sync_shop_products(shop_id: int, sync_id: str) -> None:
        """Fetch all pages and update the catalog only if this import is still current."""
        active_shop = select(Shop).where(Shop.id == shop_id, Shop.sync_id == sync_id, Shop.sync_status == "pending")
        async with sessions() as session:
            shop = await session.scalar(active_shop)
        if shop is None:
            return

        try:
            items = await fetch_catalog(shop, fernet, mock_mode)
            async with sessions.begin() as session:
                current = await session.scalar(active_shop.with_for_update())
                if current is None:
                    return
                for batch in batched(items.values(), 500):
                    statement = insert(Product).values(
                        [
                            {
                                "shop_id": shop_id,
                                "external_id": item.external_id,
                                "article": item.article[:255],
                                "name": item.name[:255],
                                "photo_url": item.photo_url,
                                "marketplace_sku": item.marketplace_sku,
                                "category": item.category[:255] if item.category else None,
                                "characteristics": item.characteristics,
                            }
                            for item in batch
                        ]
                    )
                    await session.execute(
                        statement.on_conflict_do_update(
                            index_elements=[Product.shop_id, Product.external_id],
                            set_={
                                "article": statement.excluded.article,
                                "name": statement.excluded.name,
                                "photo_url": statement.excluded.photo_url,
                                "marketplace_sku": statement.excluded.marketplace_sku,
                                "category": statement.excluded.category,
                                "characteristics": statement.excluded.characteristics,
                            },
                        )
                    )
                current.sync_status = "ready"
        except Exception as error:
            logger.warning("Catalog sync failed for shop %d (%s)", shop_id, type(error).__name__)
            async with sessions.begin() as session:
                await session.execute(
                    update(Shop)
                    .where(Shop.id == shop_id, Shop.sync_id == sync_id, Shop.sync_status == "pending")
                    .values(sync_status="failed")
                )

    return sync_shop_products
