"""Customer journey bookkeeping for the load generator.

Plain Python with no Locust import, so it can run without Locust installed.

A customer-visible failure is what a shopper would notice: a 5xx, a connection error or
timeout (status 0), or the shop's friendly error page (data-page="error"). A declined
card is a normal outcome, not a failure. Crawler 404s are not counted.
"""
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

STEPS = ("home", "products", "product", "add_to_cart", "cart", "checkout_page", "place_order")
ERROR_MARKER = 'data-page="error"'
DECLINED_MARKER = 'data-outcome="declined"'
ORDER_PATH = "/orders/ord_"


def customer_visible_failure(status: int, body: str) -> bool:
    return status == 0 or status >= 500 or ERROR_MARKER in (body or "")


def checkout_outcome(status: int, final_url: str, body: str) -> str:
    """approved | declined | failed"""
    if customer_visible_failure(status, body):
        return "failed"
    if status == 200 and ORDER_PATH in (final_url or ""):
        return "approved"
    if status == 200 and DECLINED_MARKER in (body or ""):
        return "declined"
    return "failed"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class JourneyStats:
    def __init__(self, mode: str, target: str, clock=_now):
        self.mode = mode
        self.target = target
        self._clock = clock
        self._lock = threading.Lock()
        self.started_at = clock()
        self.requests = 0
        self.failures_by_step = {step: 0 for step in STEPS}
        self.journeys_started = 0
        self.checkouts = {"attempted": 0, "approved": 0, "declined": 0, "failed": 0}

    def journey(self):
        with self._lock:
            self.journeys_started += 1

    def step(self, name: str, status: int, body: str) -> bool:
        """Record one page load; returns True if the customer saw a failure."""
        failed = customer_visible_failure(status, body)
        with self._lock:
            self.requests += 1
            if failed:
                self.failures_by_step[name] = self.failures_by_step.get(name, 0) + 1
        return failed

    def checkout(self, outcome: str):
        with self._lock:
            self.checkouts["attempted"] += 1
            self.checkouts[outcome] += 1

    def summary(self) -> dict:
        with self._lock:
            ended = self._clock()
            failures = sum(self.failures_by_step.values())
            duration = max((ended - self.started_at).total_seconds(), 0.0)
            return {
                "mode": self.mode,
                "target": self.target,
                "started_at": self.started_at.isoformat(timespec="seconds"),
                "ended_at": ended.isoformat(timespec="seconds"),
                "duration_s": round(duration, 1),
                "journeys_started": self.journeys_started,
                "requests": self.requests,
                "requests_per_s": round(self.requests / duration, 2) if duration else 0.0,
                "customer_visible_failures": {
                    "total": failures,
                    "by_step": dict(self.failures_by_step),
                },
                "failure_rate": round(failures / self.requests, 4) if self.requests else 0.0,
                "checkouts": dict(self.checkouts),
                "orders_placed": self.checkouts["approved"],
                "failed_checkouts": self.checkouts["failed"],
            }

    def write(self, path: str | Path) -> dict:
        data = self.summary()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return data
