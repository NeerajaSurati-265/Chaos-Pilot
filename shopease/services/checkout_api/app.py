"""checkout-api: creates an order. Calls cart-api and payments-api.

POST /api/checkout/orders  body {session_id, card_number, email}
  201 order                                  payment approved; cart cleared
  400 {"error": "cart_empty"}
  402 {"error": "payment_declined", "reason"} cart kept so the customer can retry
  502 {"error": "cart_unavailable" | "payment_unavailable"}
GET  /api/checkout/orders/{order_id}         -> order, or 404
Required env: CART_URL, PAYMENTS_URL. Orders are kept in memory.
"""
import threading
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from shopease.common.config import load_settings
from shopease.common.health import http_dependency
from shopease.common.http import UpstreamError, call
from shopease.common.service import build_app

SERVICE = "checkout-api"


class PlaceOrder(BaseModel):
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    card_number: str = Field(min_length=12, max_length=23)
    email: str = Field(default="", max_length=200)


def create_app(env=None, transport=None, log_stream=None) -> FastAPI:
    settings = load_settings(SERVICE, required_urls=("CART_URL", "PAYMENTS_URL"), env=env)
    cart_url = settings.urls["CART_URL"]
    payments_url = settings.urls["PAYMENTS_URL"]
    orders: dict[str, dict] = {}
    lock = threading.Lock()

    app = build_app(
        settings,
        checks_factory=lambda app: {
            "cart-api": http_dependency(lambda: app.state.client, cart_url, "/api/cart"),
            "payments-api": http_dependency(lambda: app.state.client, payments_url,
                                           "/api/payments"),
        },
        transport=transport,
        log_stream=log_stream,
        api_prefix="/api/checkout",
    )
    log = app.state.logger

    def failed(error: str, exc: UpstreamError, order_id: str | None = None):
        log.error(
            f"checkout failed: {error}",
            extra={"error": exc.detail, "upstream": exc.upstream, "order_id": order_id},
        )
        return JSONResponse({"error": error}, status_code=502)

    @app.post("/api/checkout/orders")
    async def place_order(body: PlaceOrder):
        client = app.state.client
        try:
            cart = (await call(client, "cart-api", "GET",
                               f"{cart_url}/api/cart/{body.session_id}")).json()
        except UpstreamError as exc:
            return failed("cart_unavailable", exc)
        if not cart.get("items"):
            return JSONResponse({"error": "cart_empty"}, status_code=400)

        order_id = f"ord_{uuid.uuid4().hex[:12]}"
        try:
            payment = await call(
                client, "payments-api", "POST", f"{payments_url}/api/payments/charges",
                json={"order_id": order_id, "amount_cents": cart["total_cents"],
                      "card_number": body.card_number},
            )
        except UpstreamError as exc:
            return failed("payment_unavailable", exc, order_id)
        if payment.status_code != 200:
            exc = UpstreamError("payments-api", f"HTTP {payment.status_code}",
                                payment.status_code)
            return failed("payment_unavailable", exc, order_id)
        result = payment.json()
        if result.get("status") != "approved":
            log.warning("payment declined",
                        extra={"order_id": order_id, "payment_status": "declined",
                               "error": result.get("reason")})
            return JSONResponse(
                {"error": "payment_declined", "reason": result.get("reason")}, status_code=402
            )

        order = {
            "order_id": order_id,
            "status": "confirmed",
            "items": cart["items"],
            "total_cents": cart["total_cents"],
            "payment_id": result.get("payment_id"),
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with lock:
            orders[order_id] = order
        try:
            await call(client, "cart-api", "DELETE", f"{cart_url}/api/cart/{body.session_id}")
        except UpstreamError as exc:
            # The order is paid and stored; a cart that was not emptied is only cosmetic.
            log.warning("could not clear cart after order",
                        extra={"error": exc.detail, "upstream": exc.upstream,
                               "order_id": order_id})
        log.info("order placed", extra={"order_id": order_id, "payment_status": "approved"})
        return JSONResponse(order, status_code=201)

    @app.get("/api/checkout/orders/{order_id}")
    async def get_order(order_id: str):
        with lock:
            order = orders.get(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        return order

    return app
