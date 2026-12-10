"""Unit tests for catalog-api, cart-api, payments-api and checkout-api."""
import httpx
import pytest
from botocore.stub import Stubber
from fastapi.testclient import TestClient

from shopease.services.cart_api.app import create_app as cart_app
from shopease.services.cart_api.store import DynamoCartStore, make_dynamo_client
from shopease.services.catalog_api.app import create_app as catalog_app
from shopease.services.checkout_api.app import create_app as checkout_app
from shopease.services.payments_api.app import builtin_decision, luhn_ok
from shopease.services.payments_api.app import create_app as payments_app
from tests.shopease.conftest import (
    APPROVE_CARD,
    DECLINE_CARD,
    Handler,
    RouterTransport,
    Shop,
    env,
    parse_logs,
)

SID = "session-0001"


# ------------------------------------------------------------------ catalog-api

def test_catalog_lists_twelve_products_and_filters():
    client = TestClient(catalog_app(env()))
    products = client.get("/api/catalog/products").json()["products"]
    assert len(products) == 12
    assert len({p["id"] for p in products}) == 12
    assert all({"id", "name", "category", "price_cents", "description"} <= set(p)
               for p in products)
    tech = client.get("/api/catalog/products", params={"category": "tech"}).json()["products"]
    assert {p["category"] for p in tech} == {"tech"}


def test_catalog_detail_and_404():
    client = TestClient(catalog_app(env()))
    assert client.get("/api/catalog/products/p-1009").json()["name"] == "Wireless Earbuds"
    assert client.get("/api/catalog/products/p-0000").status_code == 404


def test_catalog_health():
    client = TestClient(catalog_app(env()))
    assert client.get("/health").json()["dependencies"] == {"catalog_data": "ok"}


# ------------------------------------------------------------------ cart-api

def item(product_id="p-1003", price=3800, quantity=1):
    return {"product_id": product_id, "name": "Thing", "price_cents": price,
            "quantity": quantity}


def test_cart_add_increment_remove_clear():
    client = TestClient(cart_app(env()))
    assert client.get(f"/api/cart/{SID}").json() == {
        "session_id": SID, "items": [], "count": 0, "total_cents": 0,
    }
    client.post(f"/api/cart/{SID}/items", json=item())
    cart = client.post(f"/api/cart/{SID}/items", json=item(quantity=2)).json()
    assert cart["count"] == 3
    assert cart["total_cents"] == 3 * 3800
    cart = client.post(f"/api/cart/{SID}/items", json=item("p-1011", 1500)).json()
    assert [i["product_id"] for i in cart["items"]] == ["p-1003", "p-1011"]
    cart = client.delete(f"/api/cart/{SID}/items/p-1003").json()
    assert cart["total_cents"] == 1500
    assert client.delete(f"/api/cart/{SID}").status_code == 204
    assert client.get(f"/api/cart/{SID}").json()["items"] == []


@pytest.mark.parametrize(
    "path, body",
    [
        ("/api/cart/short/items", item()),                       # session id too short
        ("/api/cart/has%20space1/items", item()),                # invalid characters
        (f"/api/cart/{SID}/items", item(quantity=0)),
        (f"/api/cart/{SID}/items", item(quantity=21)),
        (f"/api/cart/{SID}/items", item(price=-1)),
        (f"/api/cart/{SID}/items", {"product_id": "p-1"}),
    ],
)
def test_cart_validation(path, body):
    assert TestClient(cart_app(env())).post(path, json=body).status_code == 422


def test_cart_caps_quantity_per_product():
    client = TestClient(cart_app(env()))
    client.post(f"/api/cart/{SID}/items", json=item(quantity=15))
    assert client.post(f"/api/cart/{SID}/items", json=item(quantity=6)).status_code == 422


def dynamo():
    return make_dynamo_client("eu-west-1", 1.0)


def test_dynamo_store_round_trip_with_stubbed_dynamodb():
    client = dynamo()
    store = DynamoCartStore("shopease-staging-carts", client)
    with Stubber(client) as stub:
        stub.add_response("get_item", {}, {
            "TableName": "shopease-staging-carts",
            "Key": {"session_id": {"S": SID}}, "ConsistentRead": True,
        })
        stub.add_response("put_item", {})
        stub.add_response("get_item", {"Item": {
            "session_id": {"S": SID},
            "items_json": {"S": '{"p-1003": {"product_id": "p-1003", "name": "Thing", '
                                '"price_cents": 3800, "quantity": 1}}'},
        }})
        app = cart_app(env(), store=store)
        http = TestClient(app)
        assert http.post(f"/api/cart/{SID}/items", json=item()).json()["count"] == 1
        assert http.get(f"/api/cart/{SID}").json()["total_cents"] == 3800
        stub.assert_no_pending_responses()


def test_cart_uses_dynamodb_when_cart_table_is_set():
    app = cart_app(env(CART_TABLE="shopease-staging-carts", AWS_REGION="eu-west-1"))
    assert isinstance(app.state.store, DynamoCartStore)
    assert app.state.store.table == "shopease-staging-carts"
    assert type(cart_app(env()).state.store).__name__ == "MemoryCartStore"


def test_cart_storage_down_is_503_and_unhealthy():
    client = dynamo()
    store = DynamoCartStore("shopease-staging-carts", client)
    with Stubber(client) as stub:
        stub.add_client_error("get_item", "ResourceNotFoundException", "table gone")
        stub.add_client_error("describe_table", "ResourceNotFoundException", "table gone")
        http = TestClient(cart_app(env(), store=store))
        assert http.get(f"/api/cart/{SID}").status_code == 503
        health = http.get("/health")
        assert health.status_code == 503
        assert "ResourceNotFoundException" in health.json()["dependencies"]["cart_storage"]


def test_dynamo_health_ok_when_table_active():
    client = dynamo()
    with Stubber(client) as stub:
        stub.add_response("describe_table", {"Table": {"TableStatus": "ACTIVE"}})
        assert DynamoCartStore("t", client).ping() is None


# ------------------------------------------------------------------ payments-api

def charge_body(card=APPROVE_CARD, amount=5000):
    return {"order_id": "ord_1", "amount_cents": amount, "card_number": card}


def fast_payments(**extra):
    return payments_app(env(PAYMENT_LATENCY_MS_MIN=0, PAYMENT_LATENCY_MS_MAX=0, **extra))


@pytest.mark.parametrize(
    "card, amount, expected",
    [
        (APPROVE_CARD, 5000, ("approved", None)),
        ("5555555555554444", 5000, ("approved", None)),
        (DECLINE_CARD, 5000, ("declined", "card_declined")),
        ("4242424242424241", 5000, ("declined", "invalid_card")),
        ("1234", 5000, ("declined", "invalid_card")),
        (APPROVE_CARD, 500_001, ("declined", "amount_limit")),
    ],
)
def test_builtin_decision(card, amount, expected):
    digits = "".join(c for c in card if c.isdigit())
    assert builtin_decision(digits, amount, 500_000) == expected


def test_luhn():
    assert luhn_ok("4242424242424242")
    assert not luhn_ok("4242424242424243")


def test_charge_approve_and_decline_never_echo_the_card_number(capsys):
    import io

    stream = io.StringIO()
    app = payments_app(env(PAYMENT_LATENCY_MS_MIN=0, PAYMENT_LATENCY_MS_MAX=0),
                       log_stream=stream)
    client = TestClient(app)
    ok = client.post("/api/payments/charges", json=charge_body())
    no = client.post("/api/payments/charges", json=charge_body(DECLINE_CARD))
    assert ok.json()["status"] == "approved" and ok.json()["payment_id"].startswith("pay_")
    assert no.json() == {**no.json(), "status": "declined", "reason": "card_declined"}
    text = stream.getvalue() + ok.text + no.text
    for secret in ("4242424242424242", "4242 4242 4242 4242", "4000000000000002"):
        assert secret not in text


def test_charge_latency_is_within_50_to_150_ms(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("shopease.services.payments_api.app.asyncio.sleep", fake_sleep)
    client = TestClient(payments_app(env()))
    for _ in range(20):
        client.post("/api/payments/charges", json=charge_body())
    assert len(sleeps) == 20
    assert all(0.05 <= s <= 0.15 for s in sleeps)


def test_external_provider_is_used_when_configured():
    calls = []

    def provider(request: httpx.Request):
        calls.append(request)
        if request.url.path == "/health/live":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(200, json={"status": "declined", "reason": "insufficient_funds"})

    transport = RouterTransport({"provider": Handler(provider)})
    app = payments_app(env(PAYMENT_PROVIDER_URL="http://provider", PAYMENT_LATENCY_MS_MIN=0,
                           PAYMENT_LATENCY_MS_MAX=0), transport=transport)
    client = TestClient(app)
    result = client.post("/api/payments/charges", json=charge_body()).json()
    assert result["status"] == "declined" and result["reason"] == "insufficient_funds"
    sent = calls[0]
    assert sent.url.path == "/charge"
    assert b"4242424242424242" not in sent.content and b'"card_last4":"4242"' in sent.content
    assert client.get("/health").json()["dependencies"] == {"payment_provider": "ok"}


@pytest.mark.parametrize("failure", ["down", "timeout"])
def test_unreachable_provider_is_502_and_unhealthy(failure):
    transport = RouterTransport({"provider": failure})
    app = payments_app(env(PAYMENT_PROVIDER_URL="http://provider", PAYMENT_LATENCY_MS_MIN=0,
                           PAYMENT_LATENCY_MS_MAX=0), transport=transport)
    client = TestClient(app)
    response = client.post("/api/payments/charges", json=charge_body())
    assert response.status_code == 502
    assert response.json() == {"error": "provider_unavailable"}
    assert client.get("/health").status_code == 503


def test_builtin_provider_health_has_no_dependencies():
    health = TestClient(fast_payments()).get("/health").json()
    assert health["status"] == "ok" and health["dependencies"] == {}


# ------------------------------------------------------------------ checkout-api

def fill_cart(shop, *items):
    cart = TestClient(shop.cart)
    for body in items or (item(),):
        cart.post(f"/api/cart/{SID}/items", json=body)


def place(shop, card=APPROVE_CARD):
    return TestClient(shop.checkout).post(
        "/api/checkout/orders", json={"session_id": SID, "card_number": card}
    )


def test_checkout_happy_path_charges_total_and_clears_cart():
    shop = Shop()
    fill_cart(shop, item(), item("p-1011", 1500, 2))
    response = place(shop)
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "confirmed"
    assert order["total_cents"] == 3800 + 3000
    assert order["payment_id"].startswith("pay_")
    assert TestClient(shop.cart).get(f"/api/cart/{SID}").json()["items"] == []
    fetched = TestClient(shop.checkout).get(f"/api/checkout/orders/{order['order_id']}")
    assert fetched.json() == order
    charge = [r for r in shop.transport.seen if r.url.host == "payments"][0]
    assert b'"amount_cents":6800' in charge.content.replace(b" ", b"")


def test_checkout_decline_path_is_402_and_keeps_the_cart():
    shop = Shop()
    fill_cart(shop)
    response = place(shop, DECLINE_CARD)
    assert response.status_code == 402
    assert response.json() == {"error": "payment_declined", "reason": "card_declined"}
    assert TestClient(shop.cart).get(f"/api/cart/{SID}").json()["count"] == 1


def test_checkout_empty_cart_is_400():
    response = place(Shop())
    assert response.status_code == 400
    assert response.json() == {"error": "cart_empty"}


@pytest.mark.parametrize("down, error", [("payments", "payment_unavailable"),
                                         ("cart", "cart_unavailable")])
def test_checkout_dependency_down_is_502(down, error):
    shop = Shop()
    fill_cart(shop)
    shop.transport.routes[down] = "down"
    response = place(shop)
    assert response.status_code == 502
    assert response.json() == {"error": error}
    line = [l for l in parse_logs(shop.logs["checkout"]) if l["msg"].startswith("checkout failed")]
    assert line and line[0]["upstream"] == f"{down}-api"


def test_checkout_order_succeeds_even_if_cart_clear_fails():
    shop = Shop()
    fill_cart(shop)
    real_cart = shop.cart

    async def cart_proxy(scope, receive, send):
        """ASGI app: forward to the real cart app, except DELETE answers 500."""
        if scope["type"] == "http" and scope["method"] == "DELETE":
            from starlette.responses import JSONResponse
            await JSONResponse({"error": "x"}, status_code=500)(scope, receive, send)
            return
        await real_cart(scope, receive, send)

    shop.transport.routes["cart"] = cart_proxy
    assert place(shop).status_code == 201
    assert any(l["msg"] == "could not clear cart after order"
               for l in parse_logs(shop.logs["checkout"]))


def test_checkout_unknown_order_is_404():
    assert TestClient(Shop().checkout).get("/api/checkout/orders/ord_nope").status_code == 404


def test_checkout_rejects_bad_input():
    client = TestClient(Shop().checkout)
    assert client.post("/api/checkout/orders",
                       json={"session_id": "x", "card_number": APPROVE_CARD}).status_code == 422
    assert client.post("/api/checkout/orders",
                       json={"session_id": SID, "card_number": "1"}).status_code == 422


def test_checkout_health_unhealthy_when_payments_down():
    assert TestClient(Shop().checkout).get("/health").status_code == 200
    health = TestClient(Shop(down=("payments",)).checkout).get("/health")
    assert health.status_code == 503
    assert health.json()["dependencies"]["cart-api"] == "ok"
    assert health.json()["dependencies"]["payments-api"].startswith("unreachable")
