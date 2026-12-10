"""Shared fixtures: build ShopEase apps wired together in-process.

RouterTransport sends each outgoing call to another service's ASGI app by host name
(http://catalog, http://cart, ...), or fails it like a down service. No network is used.
"""
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from shopease.services.cart_api.app import create_app as cart_app
from shopease.services.catalog_api.app import create_app as catalog_app
from shopease.services.checkout_api.app import create_app as checkout_app
from shopease.services.frontend.app import create_app as frontend_app
from shopease.services.payments_api.app import create_app as payments_app

BASE_ENV = {"SERVICE_VERSION": "v1.4.2", "NOISE_INTERVAL_S": "0", "TIMEOUT_MS": "1000"}
URLS = {
    "CATALOG_URL": "http://catalog",
    "CART_URL": "http://cart",
    "CHECKOUT_URL": "http://checkout",
    "PAYMENTS_URL": "http://payments",
}
APPROVE_CARD = "4242 4242 4242 4242"
DECLINE_CARD = "4000 0000 0000 0002"


class Handler:
    """Route target that answers with fn(request) -> httpx.Response (or raises)."""

    def __init__(self, fn):
        self.fn = fn


class RouterTransport(httpx.AsyncBaseTransport):
    def __init__(self, routes: dict[str, object]):
        self.routes = routes  # host -> ASGI app, Handler, "down" or "timeout"
        self.seen: list[httpx.Request] = []

    async def handle_async_request(self, request):
        self.seen.append(request)
        target = self.routes.get(request.url.host, "down")
        if isinstance(target, str):
            if target == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            raise httpx.ConnectError("connection refused", request=request)
        if isinstance(target, Handler):
            return target.fn(request)
        return await httpx.ASGITransport(app=target).handle_async_request(request)


def env(**extra):
    return {**BASE_ENV, **URLS, **{k: str(v) for k, v in extra.items()}}


def parse_logs(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


class Shop:
    """All five services, wired through one RouterTransport. Mark any host 'down'."""

    def __init__(self, down=(), routes_override=None):
        self.logs = {name: io.StringIO() for name in
                     ("catalog", "cart", "payments", "checkout", "frontend")}
        payments_env = env(PAYMENT_LATENCY_MS_MIN=0, PAYMENT_LATENCY_MS_MAX=0)
        self.catalog = catalog_app(env(), log_stream=self.logs["catalog"])
        self.cart = cart_app(env(), log_stream=self.logs["cart"])
        self.payments = payments_app(payments_env, log_stream=self.logs["payments"])
        self.transport = RouterTransport({})
        self.checkout = checkout_app(env(), transport=self.transport,
                                     log_stream=self.logs["checkout"])
        self.frontend = frontend_app(env(), transport=self.transport,
                                     log_stream=self.logs["frontend"])
        routes = {"catalog": self.catalog, "cart": self.cart, "payments": self.payments,
                  "checkout": self.checkout}
        routes.update(routes_override or {})
        for host in down:
            routes[host] = "down"
        self.transport.routes = routes

    def browser(self) -> TestClient:
        return TestClient(self.frontend, follow_redirects=False)


@pytest.fixture
def shop():
    return Shop()
