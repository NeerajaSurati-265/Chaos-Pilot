"""ShopEase "customers": browse -> product -> add to cart -> checkout.

LOADGEN_MODE=steady (default): a few relaxed shoppers, low RPS.
LOADGEN_MODE=peak: many fast shoppers.
User counts and duration are set by entrypoint.sh. At the end a JSON summary with the
customer-visible failure counter is written to SUMMARY_PATH (default
/results/summary.json) and printed.
"""
import json
import os
import random
import re

from locust import HttpUser, between, events, task

from journey import JourneyStats, checkout_outcome

MODE = os.getenv("LOADGEN_MODE", "steady")
SUMMARY_PATH = os.getenv("SUMMARY_PATH", "/results/summary.json")
APPROVE_CARD = "4242 4242 4242 4242"
DECLINE_CARD = "4000 0000 0000 0002"
DECLINE_SHARE = 0.05      # shoppers whose card is declined
CHECKOUT_SHARE = 0.6      # shoppers who go on to pay (the rest abandon the cart)
PRODUCT_LINK = re.compile(r'data-product-id="([A-Za-z0-9_-]+)"')
CRAWLER_PATHS = ("/wp-login.php", "/xmlrpc.php", "/.git/config", "/admin.php")

WAITS = {"steady": between(2, 5), "peak": between(0.2, 1.0)}
stats: JourneyStats | None = None


@events.init.add_listener
def _init(environment, **_kwargs):
    global stats
    stats = JourneyStats(MODE, environment.host or "")


@events.quitting.add_listener
def _stop(environment, **_kwargs):
    if stats is None:
        return
    summary = stats.write(SUMMARY_PATH)
    print("LOADGEN SUMMARY " + json.dumps(summary))


class Shopper(HttpUser):
    weight = 10
    wait_time = WAITS.get(MODE, WAITS["steady"])

    def _page(self, step: str, method: str, path: str, **kwargs):
        with self.client.request(method, path, name=step, catch_response=True,
                                 **kwargs) as response:
            status = response.status_code or 0
            body = response.text or ""
            if stats.step(step, status, body):
                response.failure(f"customer saw an error ({status})")
            else:
                response.success()
            return response, status, body

    @task
    def shop(self):
        stats.journey()
        _, status, _ = self._page("home", "GET", "/")
        if status != 200:
            return
        _, status, body = self._page("products", "GET", "/products")
        ids = PRODUCT_LINK.findall(body) if status == 200 else []
        if not ids:
            return
        product_id = random.choice(ids)
        _, status, _ = self._page("product", "GET", f"/products/{product_id}")
        if status != 200:
            return
        _, status, _ = self._page("add_to_cart", "POST", "/cart/add",
                                  data={"product_id": product_id,
                                        "quantity": random.randint(1, 2)})
        if status != 200:
            return
        if random.random() > CHECKOUT_SHARE:
            self._page("cart", "GET", "/cart")
            return
        _, status, _ = self._page("checkout_page", "GET", "/checkout")
        if status != 200:
            return
        card = DECLINE_CARD if random.random() < DECLINE_SHARE else APPROVE_CARD
        response, status, body = self._page(
            "place_order", "POST", "/checkout",
            data={"email": "shopper@example.com", "card_number": card},
        )
        stats.checkout(checkout_outcome(status, response.url or "", body))


class Crawler(HttpUser):
    """A search-engine crawler probing paths that don't exist (harmless 404 noise)."""
    weight = 1
    wait_time = between(10, 20)

    @task
    def probe(self):
        path = random.choice(CRAWLER_PATHS)
        with self.client.get(path, name="crawler", catch_response=True,
                             headers={"User-Agent": "Mozilla/5.0 (compatible; AhrefsBot/7.0)"}
                             ) as response:
            if response.status_code == 404:
                response.success()
