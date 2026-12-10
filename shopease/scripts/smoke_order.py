#!/usr/bin/env python3
"""Place one real order through the ShopEase frontend (stdlib only).

Usage: python3 scripts/smoke_order.py [BASE_URL]      (default http://localhost:8080)
Steps: frontend /health -> home -> product list -> add to cart -> checkout -> order page.
Exit 0 and print the order id on success; exit 1 with the failing step otherwise.
"""
import http.cookiejar
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

APPROVE_CARD = "4242 4242 4242 4242"


def main(base: str) -> int:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def fetch(step, path, form=None):
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        try:
            with opener.open(base + path, data=data, timeout=10) as response:
                return response.status, response.geturl(), response.read().decode()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            raise SystemExit(f"FAIL {step}: HTTP {exc.code} {body[:200]!r}") from exc
        except OSError as exc:
            raise SystemExit(f"FAIL {step}: {exc}") from exc

    _, _, body = fetch("health", "/health")
    health = json.loads(body)
    print(f"health: {health['status']} {health['dependencies']}")
    fetch("home", "/")
    _, _, body = fetch("products", "/products")
    ids = re.findall(r'data-product-id="([A-Za-z0-9_-]+)"', body)
    if not ids:
        raise SystemExit("FAIL products: no products listed")
    fetch("product", f"/products/{ids[0]}")
    _, url, body = fetch("add_to_cart", "/cart/add", {"product_id": ids[0], "quantity": 1})
    if "Go to checkout" not in body:
        raise SystemExit(f"FAIL add_to_cart: cart page did not show the item ({url})")
    fetch("checkout_page", "/checkout")
    _, url, body = fetch("place_order", "/checkout",
                         {"email": "smoke@example.com", "card_number": APPROVE_CARD})
    match = re.search(r"/orders/(ord_[0-9a-f]+)$", url)
    if not match or "Your order is confirmed" not in body:
        raise SystemExit(f"FAIL place_order: ended at {url}")
    print(f"OK order placed: {match.group(1)} ({ids[0]})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8080"))
