"""The v2 incident (M5): opened from a problem described in plain words, not from a scenario.

Kept apart from the v1 Incident (incidents/models.py), whose fields and transitions are
unchanged. A v2 incident is plain JSON-able data so the dashboard, the MCP server and the CLI
(separate processes) share it through JsonIncidentStore.

injection_id is reserved for M7 (an incident opened by a chaos run). It is stored, shown in
the report, and never passed to the investigation agent.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from chaos_pilot.incidents.models import InvalidTransition, IncidentState

S = IncidentState
V2_TERMINAL = {S.RESOLVED, S.REJECTED, S.ESCALATED, S.ABORTED, S.FAILED}
V2_TRANSITIONS = {
    S.PENDING: {S.INVESTIGATING},
    S.INVESTIGATING: {S.POLICY_DECIDED, S.ESCALATED},
    S.POLICY_DECIDED: {S.REHEARSING, S.REJECTED, S.ESCALATED},
    S.REHEARSING: {S.AWAITING_APPROVAL, S.REMEDIATING, S.REJECTED, S.ESCALATED},
    S.AWAITING_APPROVAL: {S.REMEDIATING, S.REJECTED, S.ESCALATED},
    S.REMEDIATING: {S.VERIFYING},
    S.VERIFYING: {S.RESOLVED},
}
REHEARSAL_PLACEHOLDER = {"status": "not_run", "reason": "rehearsal arrives in M8"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class IncidentV2:
    problem_description: str
    env: str
    services: list[str] = field(default_factory=list)
    origin: str = "dashboard"  # dashboard | mcp
    id: str = field(default_factory=lambda: f"inc-{uuid4().hex[:8]}")
    version: int = 2
    state: str = S.PENDING.value
    opened_at: str = field(default_factory=_now)
    findings: dict | None = None
    tool_trace: list[dict] = field(default_factory=list)
    fix_proposal: dict | None = None
    escalation: str | None = None
    policy: dict | None = None
    rehearsal: dict = field(default_factory=lambda: dict(REHEARSAL_PLACEHOLDER))
    approval_request_id: str | None = None
    remediation_result: dict | None = None
    verification: list[dict] = field(default_factory=list)
    postmortem: str | None = None
    regression_test_id: str | None = None
    injection_id: str | None = None
    failure_reason: str | None = None
    abort_reason: str | None = None
    human_intervention: bool = False
    timeline: list[dict] = field(default_factory=list)

    def __post_init__(self):
        if not self.timeline:
            self.timeline.append({"state": self.state, "at": self.opened_at,
                                  "note": "Incident opened"})

    @property
    def state_enum(self) -> IncidentState:
        return IncidentState(self.state)

    @property
    def terminal(self) -> bool:
        return self.state_enum in V2_TERMINAL

    def note(self, text: str) -> None:
        self.timeline.append({"state": self.state, "at": _now(), "note": text})

    def transition(self, new: IncidentState, note: str = "") -> None:
        if self.terminal:
            raise InvalidTransition(f"{self.id} is already {self.state}")
        if new not in V2_TRANSITIONS.get(self.state_enum, set()):
            raise InvalidTransition(f"{self.id}: cannot go from {self.state} to {new.value}")
        self.state = new.value
        self.timeline.append({"state": self.state, "at": _now(), "note": note})

    def fail(self, reason: str) -> None:
        self._end(S.FAILED, reason)
        self.failure_reason = reason

    def abort(self, reason: str) -> None:
        self._end(S.ABORTED, reason)
        self.abort_reason = reason

    def _end(self, state: IncidentState, reason: str) -> None:
        if self.terminal:
            raise InvalidTransition(f"{self.id} is already {self.state}")
        self.state = state.value
        self.timeline.append({"state": self.state, "at": _now(), "note": reason})

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "IncidentV2":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def usage(self) -> dict | None:
        return (self.findings or {}).get("usage")

    def report(self) -> dict[str, Any]:
        """What the dashboard and MCP show. The same fields as to_dict()."""
        return self.to_dict()
