"""Health endpoints.

/health/live  - the process is up (used by the load balancer and compose healthchecks, so a
                downstream outage does not make every upstream service restart).
/health       - real dependency checks; 503 with per-dependency detail if any is down.
{prefix}/health/live - the same liveness answer under an API's own path prefix (e.g.
                /api/cart/health/live), so it can be reached through the load balancer's
                path rules. Dependency checks use this path.
"""
from typing import Awaitable, Callable

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from shopease.common.config import Settings

Check = Callable[[], Awaitable[str | None]]  # returns None if healthy, else a short reason


def http_dependency(client_getter, base_url: str, prefix: str = "") -> Check:
    """Healthy if GET {base_url}{prefix}/health/live answers 200 within the client's
    timeout. `prefix` is the dependency's API prefix, e.g. /api/cart."""

    async def check():
        try:
            response = await client_getter().get(f"{base_url}{prefix}/health/live")
        except httpx.HTTPError as exc:
            return f"unreachable ({type(exc).__name__})"
        if response.status_code != 200:
            return f"HTTP {response.status_code}"
        return None

    return check


def add_health_routes(app: FastAPI, settings: Settings, checks: dict[str, Check],
                      prefix: str = ""):
    async def live():
        return {"status": "ok", "service": settings.service, "version": settings.version}

    app.add_api_route("/health/live", live, methods=["GET"], include_in_schema=False)
    if prefix:
        app.add_api_route(f"{prefix}/health/live", live, methods=["GET"],
                          include_in_schema=False)

    @app.get("/health", include_in_schema=False)
    async def health():
        results = {}
        for name, check in checks.items():
            try:
                problem = await check()
            except Exception as exc:  # noqa: BLE001 - a check that raises means unhealthy
                problem = f"{type(exc).__name__}: {exc}"
            results[name] = "ok" if problem is None else problem
        healthy = all(value == "ok" for value in results.values())
        return JSONResponse(
            {
                "status": "ok" if healthy else "unhealthy",
                "service": settings.service,
                "version": settings.version,
                "dependencies": results,
            },
            status_code=200 if healthy else 503,
        )
