"""Recovery checks after a v2 fix (M5), built on the read-only M3 evidence tools.

A service counts as recovered when, for `hold_seconds` in a row (checked every
`poll_seconds`):
  1. running tasks == desired tasks, nothing pending (list_services)
  2. every load balancer target is healthy (get_target_health)
  3. ALB target 5xx responses in the last check window are at most `max_5xx` (get_metrics)

A read that fails counts as a failed check, never as a pass. Gives up after
`timeout_seconds` and returns the last (failing) result. The kill switch is honoured between
checks through an optional RunGuard.
"""
import math
from datetime import datetime, timezone
from typing import Callable

from chaos_pilot.core.config import VerifySettings
from chaos_pilot.evidence.registry import run_tool
from chaos_pilot.evidence.scope import Scope
from chaos_pilot.incidents.models import CheckResult, VerificationResult


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class RecoveryChecker:
    def __init__(self, config, aws, audit, *, settings: VerifySettings | None = None,
                 clock: Callable[[], datetime] = _utc_now,
                 sleeper: Callable[[float], None] | None = None):
        self.config = config
        self.aws = aws
        self.audit = audit
        self.settings = settings or config.verify
        self.clock = clock
        self.sleeper = sleeper

    def _scope(self, env: str) -> Scope:
        minutes = max(5, math.ceil(self.settings.poll_seconds / 60) + 4)
        return Scope.from_config(self.config, env, minutes=minutes, clock=self.clock)

    def _read(self, name: str, args: dict, scope: Scope) -> tuple[dict | None, str | None]:
        result = run_tool(name, args, scope, aws=self.aws, audit=self.audit, clock=self.clock)
        error = result.get("error")
        if error:
            return None, f"{name} failed ({error.get('code')})"
        return result, None

    def check_once(self, env: str, service: str) -> VerificationResult:
        scope = self._scope(env)
        checks = []

        listed, error = self._read("list_services", {}, scope)
        if error:
            checks.append(CheckResult("running == desired", False, error))
        else:
            row = next((i for i in listed["items"] if i.get("service") == service), None)
            if row is None:
                checks.append(CheckResult("running == desired", False, f"{service} not found"))
            else:
                running, desired = row.get("running"), row.get("desired")
                pending = row.get("pending") or 0
                ok = running == desired and desired and pending == 0
                checks.append(CheckResult("running == desired", bool(ok),
                                          f"{running}/{desired} running, {pending} pending"))

        health, error = self._read("get_target_health", {"service": service}, scope)
        if error:
            checks.append(CheckResult("targets healthy", False, error))
        else:
            targets = health["items"]
            unhealthy = [t for t in targets if t.get("state") != "healthy"]
            if not targets:
                detail = "; ".join(health.get("notes") or []) or "no targets registered"
                checks.append(CheckResult("targets healthy", False, detail))
            else:
                checks.append(CheckResult(
                    "targets healthy", not unhealthy,
                    f"{len(targets) - len(unhealthy)}/{len(targets)} healthy"))

        metrics, error = self._read("get_metrics", {"service": service, "metric": "alb_5xx",
                                                    "minutes": scope_minutes(scope)}, scope)
        if error:
            checks.append(CheckResult("ALB 5xx low", False, error))
        else:
            total = sum(p.get("sum", 0) or 0 for p in metrics["items"])
            checks.append(CheckResult(
                "ALB 5xx low", total <= self.settings.max_5xx,
                f"{total:g} target 5xx in the last {scope_minutes(scope)} min "
                f"(max {self.settings.max_5xx})"))
        return VerificationResult(tuple(checks))

    def verify(self, env: str, service: str, guard=None) -> VerificationResult:
        """Poll until every check has held for hold_seconds, or timeout_seconds passed."""
        start = self.clock()
        held_since = None
        while True:
            result = self.check_once(env, service)
            now = self.clock()
            if result.passed:
                held_since = held_since or now
                if (now - held_since).total_seconds() >= self.settings.hold_seconds:
                    return result
            else:
                held_since = None
            if (now - start).total_seconds() >= self.settings.timeout_seconds:
                return result
            if guard is not None:
                guard.pause(self.settings.poll_seconds, "verifying recovery")
            elif self.sleeper is not None:
                self.sleeper(self.settings.poll_seconds)
            else:
                import time
                time.sleep(self.settings.poll_seconds)


def scope_minutes(scope: Scope) -> int:
    return max(1, round((scope.window_end - scope.window_start).total_seconds() / 60))
