"""catalog-api: product list and detail from a seeded JSON file.

GET /api/catalog/products[?category=c]   -> {"products": [...]}
GET /api/catalog/products/{product_id}   -> product, or 404
Optional env: CATALOG_DATA (path to the JSON file; default: the bundled products.json).
"""
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException

from shopease.common.config import load_settings
from shopease.common.service import build_app

SERVICE = "catalog-api"
DEFAULT_DATA = Path(__file__).with_name("products.json")


def load_products(path: Path) -> list[dict]:
    products = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(products, list) or not products:
        raise ValueError(f"{path}: expected a non-empty list of products")
    return products


def create_app(env=None, transport=None, log_stream=None) -> FastAPI:
    settings = load_settings(SERVICE, optional=("CATALOG_DATA",), env=env)
    data_path = Path(settings.extra.get("CATALOG_DATA") or DEFAULT_DATA)
    products = load_products(data_path)
    by_id = {p["id"]: p for p in products}

    async def data_loaded():
        return None if by_id else "no products loaded"

    app = build_app(
        settings,
        checks_factory=lambda _app: {"catalog_data": data_loaded},
        transport=transport,
        log_stream=log_stream,
        api_prefix="/api/catalog",
    )

    @app.get("/api/catalog/products")
    async def list_products(category: str | None = None):
        items = [p for p in products if category is None or p["category"] == category]
        return {"products": items}

    @app.get("/api/catalog/products/{product_id}")
    async def get_product(product_id: str):
        product = by_id.get(product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="product not found")
        return product

    return app
