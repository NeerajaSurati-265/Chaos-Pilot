"""Builds the FastAPI app shell every service shares: logs, request ids, an HTTP client,
health routes and background log lines."""
import asyncio
import contextlib

import httpx
from fastapi import FastAPI

from shopease.common.config import Settings
from shopease.common.health import Check, add_health_routes
from shopease.common.http import make_client
from shopease.common.logs import RequestLogMiddleware, get_logger
from shopease.common.noise import run_noise


def build_app(
    settings: Settings,
    checks_factory=None,
    transport: httpx.AsyncBaseTransport | None = None,
    crawler_noise: bool = False,
    log_stream=None,
    title: str | None = None,
    error_response=None,
    api_prefix: str = "",
) -> FastAPI:
    """checks_factory(app) -> {name: Check}; called once the app (and its client) exist.
    api_prefix (e.g. /api/cart) adds {api_prefix}/health/live next to /health/live."""
    logger = get_logger(settings.service, settings.version, stream=log_stream)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        noise_task = None
        if settings.noise_interval_s > 0:
            noise_task = asyncio.create_task(
                run_noise(logger, settings.noise_interval_s, crawler_noise)
            )
        logger.info("started", extra={"event": "startup"})
        try:
            yield
        finally:
            if noise_task:
                noise_task.cancel()
            await app.state.client.aclose()

    app = FastAPI(title=title or settings.service, lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.logger = logger
    app.state.client = make_client(settings.timeout_s, transport)
    app.add_middleware(
        RequestLogMiddleware,
        logger=logger,
        error_response=error_response,
        skip_paths=("/health/live", f"{api_prefix}/health/live"),
    )
    checks: dict[str, Check] = checks_factory(app) if checks_factory else {}
    add_health_routes(app, settings, checks, prefix=api_prefix)
    return app
