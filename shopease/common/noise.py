"""Harmless background log lines, so real logs contain red herrings.

Every ~NOISE_INTERVAL_S seconds (jittered) a service logs one line from NOISE_LINES:
library deprecation warnings and, for the frontend, a crawler probing a path that does not
exist (logged as a 404). None of them affect customers. NOISE_INTERVAL_S=0 turns it off.
"""
import asyncio
import logging
import random

DEPRECATIONS = (
    "DeprecationWarning: datetime.datetime.utcnow() is deprecated and scheduled for removal "
    "in a future version. Use timezone-aware objects to represent datetimes in UTC.",
    "DeprecationWarning: pkg_resources is deprecated as an API.",
    "PendingDeprecationWarning: the 'app.state.db' attribute will be renamed in v2.0.",
    "DeprecationWarning: The 'warn' method is deprecated, use 'warning' instead.",
)
CRAWLER_PATHS = ("/wp-login.php", "/xmlrpc.php", "/.git/config", "/admin.php", "/phpmyadmin/")
CRAWLER_AGENTS = (
    "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)",
    "Mozilla/5.0 (compatible; SemrushBot/7~bl; +http://www.semrush.com/bot.html)",
    "python-requests/2.31.0",
)


def emit_one(logger: logging.Logger, crawler_lines: bool, rng: random.Random = random):
    if crawler_lines and rng.random() < 0.5:
        path = rng.choice(CRAWLER_PATHS)
        logger.warning(
            f"GET {path} 404",
            extra={
                "route": path, "method": "GET", "status": 404,
                "latency_ms": round(rng.uniform(0.4, 2.5), 1),
                "user_agent": rng.choice(CRAWLER_AGENTS), "event": "request",
            },
        )
    else:
        logger.warning(rng.choice(DEPRECATIONS), extra={"event": "library_warning"})


async def run_noise(logger: logging.Logger, interval_s: float, crawler_lines: bool):
    if interval_s <= 0:
        return
    while True:
        await asyncio.sleep(interval_s * random.uniform(0.5, 1.5))
        emit_one(logger, crawler_lines)
