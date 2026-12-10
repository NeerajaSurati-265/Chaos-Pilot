"""The interface the MCP layer talks to.

The MCP layer owns the safety checks (kill switch, policy v2, chaos targets, approvals,
audit). A backend only knows how to investigate, plan and carry out work; it is called for a
changing operation only after every check has passed. Today the only backend is
demo_backend.DemoService; the real one (agent M4 + pipeline v2 M5) implements the same
Protocol, so the MCP layer does not change.
"""
from typing import Protocol, runtime_checkable

from chaos_pilot.mcp_server.models import (
    CallPreview,
    Check,
    FixPlan,
    IncidentReport,
    InvestigateResult,
    RecoveryResult,
    RegressionTest,
)


class UnknownIncident(KeyError):
    """No incident with this id."""

    def __init__(self, incident_id: str):
        super().__init__(incident_id)
        self.incident_id = incident_id


class NothingToFix(Exception):
    """The incident has no proposed fix (e.g. no fault was found)."""


@runtime_checkable
class ChaosPilotService(Protocol):
    @property
    def name(self) -> str: ...

    # Read-only.
    def investigate(self, problem: str, services: list[str] | None) -> InvestigateResult: ...
    def get_incident(self, incident_id: str) -> IncidentReport: ...
    def plan_fix(self, incident_id: str) -> FixPlan: ...
    def verify_recovery(self, incident_id: str) -> RecoveryResult: ...
    def list_regression_tests(self) -> list[RegressionTest]: ...
    def chaos_faults(self) -> tuple[str, ...]: ...
    def plan_chaos(self, fault: str, env: str, service: str) -> CallPreview: ...
    def render_report(self, incident_id: str) -> str: ...
    def render_postmortem(self, incident_id: str) -> str: ...

    # Changing. Called by the MCP layer only after every guard has passed.
    def apply_fix(self, plan: FixPlan) -> str: ...
    def run_regression_tests(self, tests: list[RegressionTest]) -> list[Check]: ...
    def run_chaos_experiment(self, fault: str, env: str, service: str) -> str: ...
