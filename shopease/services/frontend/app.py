"""frontend: server-rendered shop pages (Jinja). Calls the APIs over HTTP with timeouts.

Pages: /  /products  /products/{id}  /cart  /checkout  /orders/{order_id}
Forms: POST /cart/add  POST /cart/remove  POST /checkout
Customers never see a stack trace: an upstream failure renders a friendly error page
(HTTP 503, marked data-page="error") with a reference code (the request id).
Required env: CATALOG_URL, CART_URL, CHECKOUT_URL.
Feature flag: FEATURE_RECOMMENDATIONS=true shows related products on the product page.
"""
import re
import uuid
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from shopease.common.config import load_settings
from shopease.common.health import http_dependency
from shopease.common.http import UpstreamError, call
from shopease.common.logs import request_id_var
from shopease.common.service import build_app

SERVICE = "frontend"
SESSION_COOKIE = "shopease_sid"
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
PRODUCT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FEATURED_COUNT = 4

templates = Jinja2Templates(directory=str(Path(__file__).with_name("templates")))
templates.env.filters["money"] = lambda cents: f"${cents / 100:,.2f}"


class NotFound(Exception):
    pass


class SessionMiddleware(BaseHTTPMiddleware):
    """Gives every visitor an opaque session id cookie (the cart key)."""

    async def dispatch(self, request: Request, call_next):
        sid = request.cookies.get(SESSION_COOKIE, "")
        new = not SESSION_RE.match(sid)
        if new:
            sid = uuid.uuid4().hex
        request.state.sid = sid
        response = await call_next(request)
        if new:
            response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax",
                                max_age=7 * 24 * 3600)
        return response


async def form_data(request: Request) -> dict[str, str]:
    """application/x-www-form-urlencoded only (no multipart dependency needed)."""
    body = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}


def error_page(request: Request, request_id: str | None, status: int = 503,
               checkout: bool = False) -> Response:
    return templates.TemplateResponse(
        request,
        "error.html",
        {"reference": request_id or request_id_var.get(), "checkout": checkout,
         "cart_count": None},
        status_code=status,
    )


def create_app(env=None, transport=None, log_stream=None) -> FastAPI:
    settings = load_settings(
        SERVICE, required_urls=("CATALOG_URL", "CART_URL", "CHECKOUT_URL"), env=env
    )
    catalog = settings.urls["CATALOG_URL"]
    cart = settings.urls["CART_URL"]
    checkout = settings.urls["CHECKOUT_URL"]

    app = build_app(
        settings,
        checks_factory=lambda app: {
            "catalog-api": http_dependency(lambda: app.state.client, catalog, "/api/catalog"),
            "cart-api": http_dependency(lambda: app.state.client, cart, "/api/cart"),
            "checkout-api": http_dependency(lambda: app.state.client, checkout,
                                           "/api/checkout"),
        },
        transport=transport,
        crawler_noise=True,
        log_stream=log_stream,
        error_response=lambda request, rid: error_page(request, rid, status=500),
    )
    app.add_middleware(SessionMiddleware)
    recommendations = settings.feature("recommendations")

    def client():
        return app.state.client

    async def get_json(upstream: str, url: str):
        return (await call(client(), upstream, "GET", url)).json()

    async def products(category: str | None = None) -> list[dict]:
        params = {"category": category} if category else None
        response = await call(client(), "catalog-api", "GET",
                              f"{catalog}/api/catalog/products", params=params)
        return response.json()["products"]

    async def product(product_id: str) -> dict:
        if not PRODUCT_RE.match(product_id):
            raise NotFound()
        response = await call(client(), "catalog-api", "GET",
                              f"{catalog}/api/catalog/products/{product_id}")
        if response.status_code == 404:
            raise NotFound()
        return response.json()

    async def current_cart(request: Request) -> dict:
        return await get_json("cart-api", f"{cart}/api/cart/{request.state.sid}")

    def page(request: Request, name: str, cart_view: dict | None = None, status: int = 200,
             **context):
        context["cart_count"] = cart_view["count"] if cart_view else None
        return templates.TemplateResponse(request, name, context, status_code=status)

    @app.exception_handler(UpstreamError)
    async def upstream_failed(request: Request, exc: UpstreamError):
        request.state.error = f"{exc.upstream}: {exc.detail}"
        return error_page(request, request_id_var.get(),
                          checkout=request.url.path.startswith("/checkout"))

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound):
        return templates.TemplateResponse(request, "not_found.html", {"cart_count": None},
                                          status_code=404)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return await not_found(request, NotFound())
        return error_page(request, request_id_var.get(), status=exc.status_code)

    @app.get("/")
    async def home(request: Request):
        items = await products()
        return page(request, "home.html", await current_cart(request),
                    products=items[:FEATURED_COUNT])

    @app.get("/products")
    async def product_list(request: Request, category: str | None = None):
        items = await products(category)
        return page(request, "products.html", await current_cart(request), products=items,
                    category=category)

    @app.get("/products/{product_id}")
    async def product_detail(request: Request, product_id: str):
        item = await product(product_id)
        related = []
        if recommendations:
            related = [p for p in await products(item["category"]) if p["id"] != item["id"]]
        return page(request, "product.html", await current_cart(request), product=item,
                    related=related[:3])

    @app.post("/cart/add")
    async def cart_add(request: Request):
        form = await form_data(request)
        item = await product(form.get("product_id", ""))
        try:
            quantity = max(1, min(int(form.get("quantity") or 1), 10))
        except ValueError:
            quantity = 1
        response = await call(
            client(), "cart-api", "POST", f"{cart}/api/cart/{request.state.sid}/items",
            json={"product_id": item["id"], "name": item["name"],
                  "price_cents": item["price_cents"], "quantity": quantity},
        )
        if response.status_code == 422:
            return RedirectResponse("/cart?notice=limit", status_code=303)
        return RedirectResponse("/cart", status_code=303)

    @app.post("/cart/remove")
    async def cart_remove(request: Request):
        form = await form_data(request)
        product_id = form.get("product_id", "")
        if PRODUCT_RE.match(product_id):
            await call(client(), "cart-api", "DELETE",
                       f"{cart}/api/cart/{request.state.sid}/items/{product_id}")
        return RedirectResponse("/cart", status_code=303)

    @app.get("/cart")
    async def cart_page(request: Request, notice: str | None = None):
        view = await current_cart(request)
        return page(request, "cart.html", view, cart=view,
                    notice="You can buy at most 20 of one product." if notice else None)

    @app.get("/checkout")
    async def checkout_page(request: Request):
        view = await current_cart(request)
        if not view["items"]:
            return RedirectResponse("/cart", status_code=303)
        return page(request, "checkout.html", view, cart=view, message=None, email="")

    @app.post("/checkout")
    async def checkout_submit(request: Request):
        form = await form_data(request)
        email = form.get("email", "").strip()[:200]
        response = await call(
            client(), "checkout-api", "POST", f"{checkout}/api/checkout/orders",
            json={"session_id": request.state.sid,
                  "card_number": form.get("card_number", "").strip(),
                  "email": email},
        )
        if response.status_code == 201:
            return RedirectResponse(f"/orders/{response.json()['order_id']}", status_code=303)
        if response.status_code == 400:
            return RedirectResponse("/cart", status_code=303)
        view = await current_cart(request)
        if response.status_code == 402:
            message = ("Your payment was declined. Please check your card details or try "
                       "a different card.")
            outcome = "declined"
        elif response.status_code == 422:
            message = "Please enter a valid card number."
            outcome = "invalid"
        else:
            raise UpstreamError("checkout-api", f"HTTP {response.status_code}",
                                response.status_code)
        return page(request, "checkout.html", view, cart=view, message=message,
                    outcome=outcome, email=email)

    @app.get("/orders/{order_id}")
    async def order_page(request: Request, order_id: str):
        if not PRODUCT_RE.match(order_id):
            raise NotFound()
        response = await call(client(), "checkout-api", "GET",
                              f"{checkout}/api/checkout/orders/{order_id}")
        if response.status_code == 404:
            raise NotFound()
        return page(request, "order.html", None, order=response.json())

    return app
