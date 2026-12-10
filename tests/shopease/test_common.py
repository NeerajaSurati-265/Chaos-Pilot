import io
import json
import random

import pytest
from fastapi.testclient import TestClient

from shopease.common.config import MissingConfig, load_settings
from shopease.common.logs import REQUIRED_FIELDS, get_logger
from shopease.common.noise import emit_one
from shopease.services.catalog_api.app import create_app as catalog_app
from shopease.services.checkout_api.app import create_app as checkout_app
from shopease.services.frontend.app import create_app as frontend_app
from tests.shopease.conftest import BASE_ENV, URLS, Shop, env, parse_logs


# ------------------------------------------------------------------ JSON log format

def test_every_request_log_line_has_the_required_fields():
    stream = io.StringIO()
    client = TestClient(catalog_app(env(), log_stream=stream))
    client.get("/api/catalog/products/p-1001")
    client.get("/api/catalog/products/p-0000")
    lines = [l for l in parse_logs(stream) if l.get("route")]
    assert len(lines) == 2
    for line in lines:
        assert set(REQUIRED_FIELDS) <= set(line)
        assert line["service"] == "catalog-api"
        assert line["version"] == "v1.4.2"
        assert line["route"] == "/api/catalog/products/{product_id}"  # template, not raw path
        assert line["method"] == "GET"
        assert isinstance(line["latency_ms"], (int, float))
        assert len(line["request_id"]) == 32
    assert [l["status"] for l in lines] == [200, 404]
    assert [l["level"] for l in lines] == ["info", "warning"]
    assert lines[0]["error"] is None


def test_log_lines_are_single_line_json_with_iso_utc_timestamps():
    stream = io.StringIO()
    log = get_logger("cart-api", "v1.4.2", stream=stream)
    log.info("hello\nworld")
    raw = stream.getvalue()
    assert raw.count("\n") == 1
    line = json.loads(raw)
    assert line["ts"].endswith("+00:00")
    assert line["msg"] == "hello\nworld"
    assert set(REQUIRED_FIELDS) <= set(line)


def test_health_live_is_not_logged_but_health_is():
    stream = io.StringIO()
    client = TestClient(catalog_app(env(), log_stream=stream))
    client.get("/health/live")
    client.get("/health")
    routes = [l.get("route") for l in parse_logs(stream)]
    assert "/health" in routes and "/health/live" not in routes


# ------------------------------------------------------------------ request id

def test_request_id_is_echoed_and_propagated_to_every_upstream_call():
    shop = Shop()
    browser = shop.browser()
    browser.get("/")
    browser.post("/cart/add", data={"product_id": "p-1003"})
    response = browser.post("/checkout", data={"card_number": "4242424242424242"},
                            headers={"X-Request-ID": "req-abc-123"})
    assert response.headers["X-Request-ID"] == "req-abc-123"
    hops = [r for r in shop.transport.seen if r.headers.get("X-Request-ID") == "req-abc-123"]
    hosts = {r.url.host for r in hops}
    assert {"checkout", "cart", "payments"} <= hosts      # frontend -> checkout -> cart/payments
    for service in ("frontend", "checkout", "payments", "cart"):
        assert any(l.get("request_id") == "req-abc-123"
                   for l in parse_logs(shop.logs[service])), service


def test_missing_or_unusable_request_id_gets_a_fresh_one():
    client = TestClient(catalog_app(env()))
    generated = client.get("/health/live").headers["X-Request-ID"]
    assert len(generated) == 32
    too_long = client.get("/health/live", headers={"X-Request-ID": "x" * 200})
    assert too_long.headers["X-Request-ID"] != "x" * 200


# ------------------------------------------------------------------ config

@pytest.mark.parametrize(
    "factory, missing",
    [
        (frontend_app, "CATALOG_URL"),
        (frontend_app, "CHECKOUT_URL"),
        (checkout_app, "PAYMENTS_URL"),
        (checkout_app, "CART_URL"),
    ],
)
def test_missing_required_env_var_fails_fast_with_a_clear_log_line(capsys, factory, missing):
    broken_env = env()
    del broken_env[missing]
    with pytest.raises(MissingConfig, match=missing):
        factory(broken_env)
    out = capsys.readouterr().out.strip().splitlines()
    line = json.loads(out[-1])
    assert line["level"] == "error"
    assert missing in line["msg"] and "missing required environment variable" in line["msg"]
    assert set(REQUIRED_FIELDS) <= set(line)


def test_blank_required_var_counts_as_missing():
    with pytest.raises(MissingConfig, match="CART_URL"):
        checkout_app({**BASE_ENV, **URLS, "CART_URL": "  "})


@pytest.mark.parametrize("name, value", [("TIMEOUT_MS", "soon"), ("TIMEOUT_MS", "0"),
                                         ("NOISE_INTERVAL_S", "often")])
def test_invalid_numbers_fail_fast(name, value):
    with pytest.raises(MissingConfig):
        catalog_app(env(**{name: value}))


def test_settings_defaults_and_feature_flags():
    settings = load_settings("catalog-api", env={"FEATURE_RECOMMENDATIONS": "true",
                                                 "FEATURE_GIFT_WRAP": "no"})
    assert settings.version == "v1.4.2"
    assert settings.timeout_ms == 2000
    assert settings.feature("recommendations") is True
    assert settings.feature("gift_wrap") is False
    assert settings.feature("unknown") is False


def test_service_urls_lose_trailing_slashes():
    settings = load_settings("checkout-api", ("CART_URL",), env={"CART_URL": "http://cart/"})
    assert settings.urls["CART_URL"] == "http://cart"


# ------------------------------------------------------------------ health paths

@pytest.mark.parametrize(
    "attr, prefix",
    [("catalog", "/api/catalog"), ("cart", "/api/cart"), ("payments", "/api/payments"),
     ("checkout", "/api/checkout")],
)
def test_each_api_answers_liveness_under_its_own_prefix(attr, prefix):
    """On AWS, calls go through the ALB path rules, so /api/<name>/health/live must exist."""
    client = TestClient(getattr(Shop(), attr))
    for path in ("/health/live", f"{prefix}/health/live"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.json()["status"] == "ok"


def test_dependency_checks_use_the_prefixed_liveness_path():
    shop = Shop()
    shop.browser().get("/health")
    TestClient(shop.checkout).get("/health")
    paths = {(r.url.host, r.url.path) for r in shop.transport.seen}
    assert paths == {
        ("catalog", "/api/catalog/health/live"),
        ("cart", "/api/cart/health/live"),
        ("checkout", "/api/checkout/health/live"),
        ("payments", "/api/payments/health/live"),
    }


# ------------------------------------------------------------------ background noise

def test_noise_lines_are_harmless_json_and_mention_nothing_alarming():
    stream = io.StringIO()
    log = get_logger("frontend", "v1.4.2", stream=stream)
    rng = random.Random(7)
    for _ in range(40):
        emit_one(log, crawler_lines=True, rng=rng)
    lines = parse_logs(stream)
    assert len(lines) == 40
    crawler = [l for l in lines if l.get("status") == 404]
    warnings = [l for l in lines if "Deprecation" in l["msg"]]
    assert crawler and warnings
    assert all(l["level"] == "warning" for l in lines)
    for line in crawler:
        assert set(REQUIRED_FIELDS) <= set(line)
        assert line["route"].startswith("/")


def test_backend_noise_has_no_crawler_lines():
    stream = io.StringIO()
    log = get_logger("cart-api", "v1.4.2", stream=stream)
    for _ in range(20):
        emit_one(log, crawler_lines=False, rng=random.Random(1))
    assert all(l.get("status") is None for l in parse_logs(stream))
