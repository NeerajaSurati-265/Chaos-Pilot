import re

import pytest

from tests.shopease.conftest import APPROVE_CARD, DECLINE_CARD, Handler, Shop, parse_logs


def add_to_cart(browser, product_id="p-1003", quantity=1):
    response = browser.post("/cart/add", data={"product_id": product_id, "quantity": quantity})
    assert response.status_code == 303
    assert response.headers["location"] == "/cart"
    return response


def test_pages_render_from_the_catalog(shop):
    browser = shop.browser()
    home = browser.get("/")
    assert home.status_code == 200
    assert 'data-page="home"' in home.text
    assert home.text.count('class="card"') == 4

    listing = browser.get("/products")
    assert listing.status_code == 200
    assert len(re.findall(r'data-product-id="p-\d+"', listing.text)) == 12

    kitchen = browser.get("/products?category=kitchen")
    assert "Cast Iron Skillet" in kitchen.text
    assert "Mechanical Keyboard" not in kitchen.text

    detail = browser.get("/products/p-1004")
    assert "Cast Iron Skillet" in detail.text
    assert "$42.00" in detail.text
    assert 'data-section="recommendations"' not in detail.text


def test_session_cookie_is_set_once_and_keys_the_cart(shop):
    browser = shop.browser()
    first = browser.get("/")
    sid = first.cookies.get("shopease_sid")
    assert sid and len(sid) == 32
    add_to_cart(browser, "p-1003", 2)
    cart = browser.get("/cart")
    assert "Ceramic Pour-Over Set" in cart.text
    assert "$76.00" in cart.text
    assert "Cart (2)" in cart.text
    other = shop.browser().get("/cart")  # a different visitor
    assert "Your cart is empty" in other.text


def test_remove_from_cart(shop):
    browser = shop.browser()
    browser.get("/")
    add_to_cart(browser, "p-1003")
    browser.post("/cart/remove", data={"product_id": "p-1003"})
    assert "Your cart is empty" in browser.get("/cart").text


def test_full_order_through_the_frontend(shop):
    browser = shop.browser()
    browser.get("/")
    add_to_cart(browser, "p-1001")
    add_to_cart(browser, "p-1011", 2)
    checkout = browser.get("/checkout")
    assert checkout.status_code == 200
    assert "$99.00" in checkout.text

    placed = browser.post("/checkout", data={"email": "a@example.com",
                                             "card_number": APPROVE_CARD})
    assert placed.status_code == 303
    location = placed.headers["location"]
    assert re.fullmatch(r"/orders/ord_[0-9a-f]{12}", location)

    page = browser.get(location)
    assert page.status_code == 200
    assert "Thank you! Your order is confirmed." in page.text
    assert "$99.00" in page.text
    assert "Your cart is empty" in browser.get("/cart").text


def test_declined_payment_shows_a_message_and_keeps_the_cart(shop):
    browser = shop.browser()
    browser.get("/")
    add_to_cart(browser)
    response = browser.post("/checkout", data={"card_number": DECLINE_CARD})
    assert response.status_code == 200
    assert 'data-outcome="declined"' in response.text
    assert "Your payment was declined" in response.text
    assert "Ceramic Pour-Over Set" in browser.get("/cart").text


def test_checkout_with_empty_cart_redirects_to_cart(shop):
    browser = shop.browser()
    assert browser.get("/checkout").headers["location"] == "/cart"
    assert browser.post("/checkout", data={"card_number": APPROVE_CARD}) \
        .headers["location"] == "/cart"


@pytest.mark.parametrize("failure", ["down", "timeout"])
def test_friendly_error_page_when_checkout_api_is_down(failure):
    shop = Shop()
    browser = shop.browser()
    browser.get("/")
    add_to_cart(browser)
    shop.transport.routes["checkout"] = failure

    response = browser.post("/checkout", data={"card_number": APPROVE_CARD})

    assert response.status_code == 503
    assert 'data-page="error"' in response.text
    assert "Your card has not been charged" in response.text
    assert "Traceback" not in response.text and "ConnectError" not in response.text
    reference = response.headers["X-Request-ID"]
    assert reference in response.text
    # The cart survives, and the failure is logged with the upstream and request id.
    shop.transport.routes["checkout"] = shop.checkout
    assert "Ceramic Pour-Over Set" in browser.get("/cart").text
    [line] = [l for l in parse_logs(shop.logs["frontend"])
              if l.get("route") == "/checkout" and l.get("method") == "POST"]
    assert line["status"] == 503
    assert line["request_id"] == reference
    assert line["error"].startswith("checkout-api:")


def test_friendly_error_page_when_payments_fail_behind_checkout():
    shop = Shop(down=("payments",))
    browser = shop.browser()
    browser.get("/")
    add_to_cart(browser)
    response = browser.post("/checkout", data={"card_number": APPROVE_CARD})
    assert response.status_code == 503
    assert "Your card has not been charged" in response.text


def test_friendly_error_page_when_catalog_is_down():
    shop = Shop(down=("catalog",))
    response = shop.browser().get("/products")
    assert response.status_code == 503
    assert 'data-page="error"' in response.text
    assert "temporarily unavailable" in response.text


def test_unknown_pages_and_products_get_a_friendly_404(shop):
    browser = shop.browser()
    for path in ("/wp-login.php", "/products/p-9999", "/products/..%2Fetc"):
        response = browser.get(path)
        assert response.status_code == 404
        assert "We couldn't find that page" in response.text


def test_unexpected_error_gets_a_friendly_500():
    def explode(request):
        raise RuntimeError("unexpected")

    shop = Shop(routes_override={"cart": Handler(explode)})
    response = shop.browser().get("/")
    assert response.status_code == 500
    assert 'data-page="error"' in response.text
    assert "RuntimeError" not in response.text


def test_recommendations_feature_flag():
    from tests.shopease.conftest import env
    from shopease.services.frontend.app import create_app

    shop = Shop()
    shop.frontend = create_app(env(FEATURE_RECOMMENDATIONS="true"), transport=shop.transport)
    page = shop.browser().get("/products/p-1009")
    assert 'data-section="recommendations"' in page.text
    assert "Mechanical Keyboard" in page.text


def test_health_reports_each_dependency():
    healthy = Shop().browser().get("/health")
    assert healthy.status_code == 200
    assert healthy.json()["dependencies"] == {
        "catalog-api": "ok", "cart-api": "ok", "checkout-api": "ok",
    }

    down = Shop(down=("checkout",)).browser().get("/health")
    assert down.status_code == 503
    assert down.json()["status"] == "unhealthy"
    assert down.json()["dependencies"]["checkout-api"].startswith("unreachable")

    live = Shop(down=("checkout",)).browser().get("/health/live")
    assert live.status_code == 200
