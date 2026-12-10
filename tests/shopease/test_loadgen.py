"""The load generator's journey bookkeeping (pure Python; Locust itself is not imported)."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("journey", ROOT / "shopease/loadgen/journey.py")
journey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journey)


@pytest.mark.parametrize(
    "status, body, failed",
    [
        (200, "<body data-page=\"home\">", False),
        (404, "<body data-page=\"not-found\">", False),
        (503, "<body data-page=\"error\">", True),
        (500, "", True),
        (502, "", True),
        (0, "", True),                                  # connection error / timeout
        (200, "<body data-page=\"error\">", True),       # error page served with 200
    ],
)
def test_customer_visible_failure(status, body, failed):
    assert journey.customer_visible_failure(status, body) is failed


@pytest.mark.parametrize(
    "status, url, body, outcome",
    [
        (200, "http://shop/orders/ord_0123456789ab", "Thank you", "approved"),
        (200, "http://shop/checkout", '<div data-outcome="declined">', "declined"),
        (503, "http://shop/checkout", 'data-page="error"', "failed"),
        (0, "", "", "failed"),
        (200, "http://shop/checkout", '<div data-outcome="invalid">', "failed"),
    ],
)
def test_checkout_outcome(status, url, body, outcome):
    assert journey.checkout_outcome(status, url, body) == outcome


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def test_summary_counts_failures_by_step_and_checkouts(tmp_path):
    clock = Clock()
    stats = journey.JourneyStats("steady", "http://frontend:8000", clock=clock)
    stats.journey()
    stats.journey()
    stats.step("home", 200, "")
    stats.step("products", 200, "")
    stats.step("place_order", 503, 'data-page="error"')
    stats.step("place_order", 200, "")
    stats.checkout("failed")
    stats.checkout("approved")
    stats.checkout("declined")
    clock.now += timedelta(seconds=60)

    data = stats.write(tmp_path / "out" / "summary.json")

    assert data == json.loads((tmp_path / "out" / "summary.json").read_text())
    assert data["mode"] == "steady"
    assert data["duration_s"] == 60.0
    assert data["journeys_started"] == 2
    assert data["requests"] == 4
    assert data["customer_visible_failures"]["total"] == 1
    assert data["customer_visible_failures"]["by_step"]["place_order"] == 1
    assert set(data["customer_visible_failures"]["by_step"]) == set(journey.STEPS)
    assert data["failure_rate"] == 0.25
    assert data["checkouts"] == {"attempted": 3, "approved": 1, "declined": 1, "failed": 1}
    assert data["orders_placed"] == 1
    assert data["failed_checkouts"] == 1
    assert data["requests_per_s"] == round(4 / 60, 2)


def test_empty_run_summary_has_no_division_errors():
    data = journey.JourneyStats("peak", "x").summary()
    assert data["failure_rate"] == 0.0
    assert data["requests"] == 0


def test_locustfile_uses_the_shared_markers():
    text = (ROOT / "shopease/loadgen/locustfile.py").read_text()
    assert "from journey import JourneyStats, checkout_outcome" in text
    assert "SUMMARY_PATH" in text
    assert '"steady"' in text and '"peak"' in text
