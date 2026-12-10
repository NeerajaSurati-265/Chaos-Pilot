"""Shared setup for the MCP server tests: a fresh server, kill switch, policy state and
data dir per test. Everything is in memory or under tmp_path; no network."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from chaos_pilot.core.config import build_v2_safety
from chaos_pilot.core.killswitch import KillSwitch
from chaos_pilot.mcp_server.approvals import ApprovalStore
from chaos_pilot.mcp_server.demo_backend import DemoService
from chaos_pilot.mcp_server.server import build_server

DEFAULT_TARGETS = [
    {"env": "staging", "service": "payments-api"},
    {"env": "staging", "service": "checkout-api"},
]


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@dataclass
class Harness:
    server: object
    service: DemoService
    safety: object
    kill_switch: KillSwitch
    approvals: ApprovalStore
    clock: FakeClock
    data_dir: Path
    calls: list = field(default_factory=list)

    @property
    def audit_path(self) -> Path:
        return self.safety.config.audit_log_path

    def tool_events(self) -> list[dict]:
        return [r for r in self.safety.audit.read() if r["event_type"] == "mcp_tool_call"]


def make_harness(tmp_path: Path, *, rules: list | None = None, targets=None,
                 dry_run: bool = False, templates=None, blast_radius: dict | None = None) -> Harness:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = {
        "data_dir": "data",
        "dry_run": dry_run,
        "chaos": {"targets": DEFAULT_TARGETS if targets is None else targets},
    }
    if blast_radius:
        config["blast_radius"] = blast_radius
    if rules is not None:
        (tmp_path / "rules.yaml").write_text(yaml.safe_dump({"version": 1, "rules": rules}))
        config["policy_rules"] = "rules.yaml"
    path = tmp_path / "chaos-pilot.yaml"
    path.write_text(yaml.safe_dump(config))

    kill_switch = KillSwitch()
    safety = build_v2_safety(kill_switch=kill_switch, config_path=path)
    clock = FakeClock()
    approvals = ApprovalStore(safety.config.data_dir, clock=clock, audit=safety.audit)
    service = DemoService(templates=templates)
    server = build_server(service, safety, kill_switch, approvals)
    return Harness(server, service, safety, kill_switch, approvals, clock, safety.config.data_dir)


def ok(result) -> dict:
    """structured_content of a successful tool call."""
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


def error_text(result) -> str:
    """Text of a tool call that failed with a ToolError (is_error, no structured content)."""
    assert result.is_error, result.structured_content
    return " ".join(getattr(c, "text", "") for c in result.content)
