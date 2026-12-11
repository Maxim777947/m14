"""Deterministic marketplace fixtures for local development."""

from app.infrastructure.marketplaces import CatalogItem

DEMO_SHOP_EXTERNAL_ID = "demo:local"

DEMO_PRODUCTS = {
    "wb": (
        CatalogItem("100001", "WB-DEMO-001", "Термобутылка из стали, 500 мл", "/demo-products/bottle.webp"),
        CatalogItem("100002", "WB-DEMO-002", "Керамическая кружка, 350 мл", "/demo-products/mug.webp"),
        CatalogItem("100003", "WB-DEMO-003", "Набор многоразовых трубочек, 4 шт.", None),
    ),
    "ozon": (
        CatalogItem("200001", "OZON-DEMO-001", "Городской рюкзак, 16 л", "/demo-products/backpack.webp"),
        CatalogItem("200002", "OZON-DEMO-002", "Настольная лампа из дерева", "/demo-products/lamp.webp"),
        CatalogItem("200003", "OZON-DEMO-003", "Блокнот в точку, A5", None),
    ),
}
