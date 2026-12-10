"""Structured JSON logs on stdout and the X-Request-ID middleware.

Every request produces one line with at least:
    ts, level, service, version, request_id, route, method, status, latency_ms, error, msg
Other events (startup, background lines) use the same base fields.
"""
import contextvars
import json
import logging
import sys
import time
import uuid
from datetime import datetime, timezone

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

REQUEST_ID_HEADER = "X-Request-ID"
REQUIRED_FIELDS = (
    "ts", "level", "service", "version", "request_id", "route", "method", "status",
    "latency_ms", "error", "msg",
)

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)

# Fields copied from `extra=` into the JSON object when present.
_EXTRA_FIELDS = ("route", "method", "status", "latency_ms", "error", "event", "user_agent",
                 "upstream", "order_id", "payment_status")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, version: str):
        super().__init__()
        self.service = service
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname.lower(),
            "service": self.service,
            "version": self.version,
            "request_id": getattr(record, "request_id", None) or request_id_var.get(),
            "route": None,
            "method": None,
            "status": None,
            "latency_ms": None,
            "error": None,
            "msg": record.getMessage(),
        }
        for name in _EXTRA_FIELDS:
            if hasattr(record, name):
                line[name] = getattr(record, name)
        return json.dumps(line, separators=(",", ":"), default=str)


def get_logger(service: str, version: str, stream=None) -> logging.Logger:
    """One logger per service, writing JSON lines to stdout (or `stream`)."""
    logger = logging.getLogger(f"shopease.{service}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    # Rebind on every call: one app per process in production, several in one process during development.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(service, version))
    logger.addHandler(handler)
    return logger


def new_request_id() -> str:
    return uuid.uuid4().hex


class RequestLogMiddleware(BaseHTTPMiddleware):
    """Reads or creates X-Request-ID, logs one JSON line per request, echoes the header.

    An unhandled exception is logged with status 500 and its error text, and turned into a
    plain 500 response; services that want a friendlier page handle errors themselves.
    """

    def __init__(self, app, logger: logging.Logger, skip_paths=("/health/live",),
                 error_response=None):
        super().__init__(app)
        self.logger = logger
        self.skip_paths = set(skip_paths)
        # error_response(request, request_id) -> Response, for unhandled exceptions.
        self.error_response = error_response

    async def dispatch(self, request: Request, call_next) -> Response:
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = incoming if 0 < len(incoming) <= 64 and incoming.isprintable() \
            else new_request_id()
        token = request_id_var.set(request_id)
        start = time.perf_counter()
        error = None
        try:
            try:
                response = await call_next(request)
            except Exception as exc:  # noqa: BLE001 - logged and turned into a 500
                error = f"{type(exc).__name__}: {exc}"
                response = (
                    self.error_response(request, request_id) if self.error_response
                    else JSONResponse({"error": "internal_error"}, status_code=500)
                )
            route = request.scope.get("route")
            path = getattr(route, "path", None) or request.url.path
            if path not in self.skip_paths:
                status = response.status_code
                level = logging.ERROR if status >= 500 else (
                    logging.WARNING if status >= 400 else logging.INFO
                )
                self.logger.log(
                    level,
                    f"{request.method} {path} {status}",
                    extra={
                        "route": path,
                        "method": request.method,
                        "status": status,
                        "latency_ms": round((time.perf_counter() - start) * 1000, 1),
                        "error": error or getattr(request.state, "error", None),
                        "user_agent": request.headers.get("user-agent"),
                    },
                )
            response.headers[REQUEST_ID_HEADER] = request_id
            return response
        finally:
            request_id_var.reset(token)
