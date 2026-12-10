"""payments-api: fake payment approve/decline with 50-150 ms of latency.

POST /api/payments/charges  body {order_id, amount_cents, card_number}
  -> 200 {"payment_id", "status": "approved"|"declined", "reason"}
  -> 502 {"error": "provider_unavailable"} if the configured provider can't be reached

The decision comes from a simulated provider:
- PAYMENT_PROVIDER_URL unset: the built-in fake. Declines a card number that fails the
  Luhn check (invalid_card), a card ending in 0002 (card_declined), or an amount above
  PAYMENT_MAX_AMOUNT_CENTS (amount_limit). Everything else is approved.
- PAYMENT_PROVIDER_URL set: POST {url}/charge with {amount_cents, card_last4}; expects
  {"status": "approved"|"declined", "reason"}.
Optional env: PAYMENT_LATENCY_MS_MIN / _MAX (default 50 / 150), PAYMENT_MAX_AMOUNT_CENTS.
The full card number is never logged or returned.
"""
import asyncio
import random
import uuid

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from shopease.common.config import load_settings
from shopease.common.health import http_dependency
from shopease.common.http import UpstreamError, call
from shopease.common.service import build_app

SERVICE = "payments-api"
DECLINE_SUFFIX = "0002"
DEFAULT_MAX_AMOUNT_CENTS = 500_000


class Charge(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(gt=0)
    card_number: str = Field(min_length=12, max_length=23)


def digits_of(card_number: str) -> str:
    return "".join(ch for ch in card_number if ch.isdigit())


def luhn_ok(digits: str) -> bool:
    if not 12 <= len(digits) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def builtin_decision(digits: str, amount_cents: int, max_amount: int) -> tuple[str, str | None]:
    if not luhn_ok(digits):
        return "declined", "invalid_card"
    if digits.endswith(DECLINE_SUFFIX):
        return "declined", "card_declined"
    if amount_cents > max_amount:
        return "declined", "amount_limit"
    return "approved", None


def create_app(env=None, transport=None, log_stream=None, rng: random.Random | None = None):
    settings = load_settings(
        SERVICE,
        optional=("PAYMENT_PROVIDER_URL", "PAYMENT_LATENCY_MS_MIN", "PAYMENT_LATENCY_MS_MAX",
                  "PAYMENT_MAX_AMOUNT_CENTS"),
        env=env,
    )
    provider_url = settings.extra.get("PAYMENT_PROVIDER_URL", "").rstrip("/")
    latency_min = int(settings.extra.get("PAYMENT_LATENCY_MS_MIN", 50))
    latency_max = int(settings.extra.get("PAYMENT_LATENCY_MS_MAX", 150))
    max_amount = int(settings.extra.get("PAYMENT_MAX_AMOUNT_CENTS", DEFAULT_MAX_AMOUNT_CENTS))
    rng = rng or random.Random()

    def checks(app):
        if not provider_url:
            return {}
        return {"payment_provider": http_dependency(lambda: app.state.client, provider_url)}

    app = build_app(settings, checks_factory=checks, transport=transport, log_stream=log_stream,
                    api_prefix="/api/payments")

    @app.post("/api/payments/charges")
    async def charge(body: Charge):
        await asyncio.sleep(rng.uniform(latency_min, latency_max) / 1000)
        digits = digits_of(body.card_number)
        if provider_url:
            try:
                response = await call(
                    app.state.client, "payment_provider", "POST", f"{provider_url}/charge",
                    json={"amount_cents": body.amount_cents, "card_last4": digits[-4:]},
                )
                result = response.json()
                status, reason = result["status"], result.get("reason")
                if status not in ("approved", "declined"):
                    raise ValueError(f"unexpected provider status {status!r}")
            except (UpstreamError, ValueError, KeyError) as exc:
                app.state.logger.error(
                    "payment provider call failed",
                    extra={"error": str(exc), "upstream": "payment_provider",
                           "order_id": body.order_id},
                )
                return JSONResponse({"error": "provider_unavailable"}, status_code=502)
        else:
            status, reason = builtin_decision(digits, body.amount_cents, max_amount)

        payment_id = f"pay_{uuid.uuid4().hex[:12]}"
        app.state.logger.info(
            f"payment {status}",
            extra={"order_id": body.order_id, "payment_status": status,
                   "error": reason if status == "declined" else None},
        )
        return {"payment_id": payment_id, "status": status, "reason": reason}

    return app
