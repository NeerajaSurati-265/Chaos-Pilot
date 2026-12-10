"""Settings come only from environment variables.

A missing required variable is logged as one JSON line and raises MissingConfig, so the
process exits at startup instead of failing on the first customer request.
"""
import os
from dataclasses import dataclass, field
from typing import Mapping

DEFAULT_VERSION = "v1.4.2"
DEFAULT_TIMEOUT_MS = 2000
DEFAULT_NOISE_INTERVAL_S = 45.0


class MissingConfig(RuntimeError):
    """A required environment variable is not set (or is empty)."""


@dataclass(frozen=True)
class Settings:
    service: str
    version: str
    timeout_ms: int
    noise_interval_s: float
    urls: dict[str, str] = field(default_factory=dict)  # e.g. {"CATALOG_URL": "http://..."}
    features: dict[str, bool] = field(default_factory=dict)  # FEATURE_X=true -> {"x": True}
    extra: dict[str, str] = field(default_factory=dict)  # optional service-specific vars

    @property
    def timeout_s(self) -> float:
        return self.timeout_ms / 1000

    def feature(self, name: str) -> bool:
        return self.features.get(name.lower(), False)


def _bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_settings(
    service: str,
    required_urls: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Read settings for one service. Raises MissingConfig (after logging it) if a required
    URL variable is missing, or if TIMEOUT_MS / NOISE_INTERVAL_S are not numbers."""
    from shopease.common.logs import get_logger  # local import: logs imports nothing from here

    env = os.environ if env is None else env
    version = env.get("SERVICE_VERSION") or DEFAULT_VERSION
    log = get_logger(service, version)

    missing = [name for name in required_urls if not env.get(name, "").strip()]
    if missing:
        message = f"missing required environment variable(s): {', '.join(missing)}"
        log.error(message, extra={"event": "startup_config", "error": message})
        raise MissingConfig(message)

    try:
        timeout_ms = int(env.get("TIMEOUT_MS") or DEFAULT_TIMEOUT_MS)
        noise = float(env.get("NOISE_INTERVAL_S") or DEFAULT_NOISE_INTERVAL_S)
    except ValueError as exc:
        message = f"invalid number in TIMEOUT_MS or NOISE_INTERVAL_S: {exc}"
        log.error(message, extra={"event": "startup_config", "error": message})
        raise MissingConfig(message) from exc
    if timeout_ms <= 0:
        message = f"TIMEOUT_MS must be positive, got {timeout_ms}"
        log.error(message, extra={"event": "startup_config", "error": message})
        raise MissingConfig(message)

    return Settings(
        service=service,
        version=version,
        timeout_ms=timeout_ms,
        noise_interval_s=noise,
        urls={name: env[name].strip().rstrip("/") for name in required_urls},
        features={
            key[len("FEATURE_"):].lower(): _bool(value)
            for key, value in env.items()
            if key.startswith("FEATURE_")
        },
        extra={name: env[name] for name in optional if env.get(name)},
    )
