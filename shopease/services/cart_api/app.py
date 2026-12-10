"""cart-api: add, remove and view a cart by session id.

GET    /api/cart/{session_id}                     -> cart
POST   /api/cart/{session_id}/items               -> cart  (body: product_id, name,
                                                             price_cents, quantity)
DELETE /api/cart/{session_id}/items/{product_id}  -> cart
DELETE /api/cart/{session_id}                     -> 204
Optional env: CART_TABLE (DynamoDB table; unset = in memory), AWS_REGION.
"""
import asyncio

from fastapi import FastAPI, HTTPException, Path, Response
from pydantic import BaseModel, Field

from shopease.common.config import load_settings
from shopease.common.service import build_app
from shopease.services.cart_api.store import (
    CartStore,
    DynamoCartStore,
    MemoryCartStore,
    make_dynamo_client,
)

SERVICE = "cart-api"
MAX_QUANTITY = 20
SESSION_ID = Path(pattern=r"^[A-Za-z0-9_-]{8,64}$")


class AddItem(BaseModel):
    product_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    price_cents: int = Field(ge=0, le=10_000_000)
    quantity: int = Field(default=1, ge=1, le=MAX_QUANTITY)


def view(session_id: str, items: dict[str, dict]) -> dict:
    lines = sorted(items.values(), key=lambda i: i["product_id"])
    return {
        "session_id": session_id,
        "items": lines,
        "count": sum(i["quantity"] for i in lines),
        "total_cents": sum(i["price_cents"] * i["quantity"] for i in lines),
    }


def create_app(env=None, transport=None, log_stream=None, store: CartStore | None = None):
    settings = load_settings(SERVICE, optional=("CART_TABLE", "AWS_REGION"), env=env)
    if store is None:
        table = settings.extra.get("CART_TABLE")
        store = (
            DynamoCartStore(table, make_dynamo_client(settings.extra.get("AWS_REGION"),
                                                      settings.timeout_s))
            if table else MemoryCartStore()
        )

    async def storage():
        return await asyncio.to_thread(store.ping)

    app = build_app(settings, checks_factory=lambda _app: {"cart_storage": storage},
                    transport=transport, log_stream=log_stream, api_prefix="/api/cart")
    app.state.store = store

    async def run(fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except Exception as exc:  # noqa: BLE001 - storage failure is a 503, not a crash
            app.state.logger.error(
                "cart storage call failed", extra={"error": f"{type(exc).__name__}: {exc}"}
            )
            raise HTTPException(status_code=503, detail="cart storage unavailable") from exc

    @app.get("/api/cart/{session_id}")
    async def get_cart(session_id: str = SESSION_ID):
        return view(session_id, await run(store.get, session_id))

    @app.post("/api/cart/{session_id}/items")
    async def add_item(body: AddItem, session_id: str = SESSION_ID):
        items = await run(store.get, session_id)
        line = items.get(body.product_id)
        quantity = body.quantity + (line["quantity"] if line else 0)
        if quantity > MAX_QUANTITY:
            raise HTTPException(status_code=422, detail=f"max {MAX_QUANTITY} of one product")
        items[body.product_id] = {
            "product_id": body.product_id,
            "name": body.name,
            "price_cents": body.price_cents,
            "quantity": quantity,
        }
        await run(store.put, session_id, items)
        return view(session_id, items)

    @app.delete("/api/cart/{session_id}/items/{product_id}")
    async def remove_item(product_id: str, session_id: str = SESSION_ID):
        items = await run(store.get, session_id)
        items.pop(product_id, None)
        await run(store.put, session_id, items)
        return view(session_id, items)

    @app.delete("/api/cart/{session_id}", status_code=204)
    async def clear(session_id: str = SESSION_ID):
        await run(store.delete, session_id)
        return Response(status_code=204)

    return app
