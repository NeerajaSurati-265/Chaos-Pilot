"""Outgoing HTTP calls between services: bounded timeouts and X-Request-ID propagation."""
import httpx

from shopease.common.logs import REQUEST_ID_HEADER, request_id_var


class UpstreamError(Exception):
    """A call to another service failed (connection error, timeout or 5xx)."""

    def __init__(self, upstream: str, detail: str, status: int | None = None):
        super().__init__(f"{upstream}: {detail}")
        self.upstream = upstream
        self.detail = detail
        self.status = status


async def _add_request_id(request: httpx.Request):
    request_id = request_id_var.get()
    if request_id and REQUEST_ID_HEADER not in request.headers:
        request.headers[REQUEST_ID_HEADER] = request_id


def make_client(
    timeout_s: float, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """One shared client per service. `transport` lets callers route calls in-process."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s),
        transport=transport,
        event_hooks={"request": [_add_request_id]},
        follow_redirects=False,
    )


async def call(
    client: httpx.AsyncClient, upstream: str, method: str, url: str, **kwargs
) -> httpx.Response:
    """Send one request. Connection errors, timeouts and 5xx raise UpstreamError;
    4xx responses are returned so the caller can decide."""
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise UpstreamError(upstream, f"timeout ({type(exc).__name__})") from exc
    except httpx.HTTPError as exc:
        raise UpstreamError(upstream, f"{type(exc).__name__}: {exc}") from exc
    if response.status_code >= 500:
        raise UpstreamError(upstream, f"HTTP {response.status_code}", response.status_code)
    return response
