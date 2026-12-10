"""What the evidence tools may look at, and the time window they look in.

A Scope is fixed when an investigation starts: one environment (its cluster, region and
service list from chaos-pilot.yaml) and a time window computed once from a caller-supplied
clock. Tools derive every time range from scope.window_end, never from the wall clock, so
results are reproducible in tests and consistent within one investigation.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from chaos_pilot.core.aws import resolved_region
from chaos_pilot.core.config import ChaosPilotConfig
from chaos_pilot.evidence.errors import EvidenceError


class ScopeError(Exception):
    """The environment cannot be investigated (unknown, or no cluster/services configured)."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Scope:
    env: str
    region: str
    cluster: str
    services: tuple[str, ...]
    window_start: datetime
    window_end: datetime
    account_id: str | None = None

    @classmethod
    def from_config(
        cls,
        config: ChaosPilotConfig,
        env: str,
        *,
        minutes: int = 60,
        clock: Callable[[], datetime] = _utc_now,
        account_id: str | None = None,
    ) -> "Scope":
        environment = config.environments.get(env)
        if environment is None:
            raise ScopeError(f"Unknown environment '{env}' (configured: {sorted(config.environments)})")
        if not environment.cluster:
            raise ScopeError(f"Environment '{env}' has no cluster in chaos-pilot.yaml")
        if not environment.services:
            raise ScopeError(f"Environment '{env}' lists no services in chaos-pilot.yaml")
        end = clock()
        return cls(
            env=env,
            region=environment.region or resolved_region(),
            cluster=environment.cluster,
            services=tuple(environment.services),
            window_start=end - timedelta(minutes=minutes),
            window_end=end,
            account_id=account_id,
        )

    def since(self, minutes: int) -> datetime:
        """Start of a window of `minutes` ending at window_end."""
        return self.window_end - timedelta(minutes=minutes)

    def require_service(self, service: str) -> str:
        if service not in self.services:
            raise EvidenceError(
                "OutOfScope",
                f"'{service}' is not a service in scope for environment '{self.env}'",
                f"Services in scope: {', '.join(self.services)}",
            )
        return service

    def describe(self) -> dict:
        return {
            "env": self.env,
            "region": self.region,
            "cluster": self.cluster,
            "services": list(self.services),
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
        }
