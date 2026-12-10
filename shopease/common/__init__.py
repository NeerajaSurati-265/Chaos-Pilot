"""Code shared by every ShopEase service (copied into each image).

config  - env-var settings, fail fast on a missing required variable
logs    - structured JSON logs, X-Request-ID middleware
http    - outgoing HTTP client with timeouts and request-id propagation
health  - /health/live and /health (real dependency checks)
noise   - harmless background log lines (deprecation warnings, crawler 404s)
"""
