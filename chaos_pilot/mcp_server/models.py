"""Pydantic result models for the MCP tools (clients get them as structured_content).

Findings follow the spec §10 shape. On purpose, no field names a failure class: the agent
(and anything it reports) describes evidence and causes, never a label for the kind of
failure. Every result carries `backend` so a client can tell demo data from real data.
"""
from typing import Any, Literal

from pydantic import BaseModel, Field


class EvidenceItem(BaseModel):
    source: str = Field(description="Where the fact came from (a data source, not a verdict)")
    fact: str


class RuledOut(BaseModel):
    hypothesis: str
    why: str


class TriggeringChange(BaseModel):
    type: Literal["deployment", "config", "infra", "none", "unknown"]
    ref: str | None = None


class Findings(BaseModel):
    summary: str
    root_cause: str
    affected_components: list[str] = []
    started_at: str | None = None
    triggering_change: TriggeringChange = TriggeringChange(type="unknown")
    evidence: list[EvidenceItem] = []
    ruled_out: list[RuledOut] = []
    confidence: float = Field(ge=0.0, le=1.0)
    no_fault_found: bool = False
    customer_impact: str | None = None


class InvestigateResult(Findings):
    incident_id: str
    backend: str


class IncidentReport(Findings):
    incident_id: str
    problem: str
    services: list[str] = []
    opened_at: str
    status: str
    timeline: list[str] = []
    backend: str


class CallPreview(BaseModel):
    """The exact call that would be made: service, API operation and parameters."""
    service: str
    operation: str
    params: dict[str, Any] = {}


class FixPlan(BaseModel):
    """One proposed allow-listed action, as the backend plans it (no policy yet)."""
    incident_id: str
    action: str
    service: str
    env: str
    cluster: str = ""
    params: dict[str, Any] = {}
    rationale: str
    undo_plan: str
    confidence: float = Field(ge=0.0, le=1.0)
    root_cause: str
    call: CallPreview


class PolicyVerdict(BaseModel):
    decision: Literal["AUTO", "HUMAN_APPROVAL", "DENY", "ESCALATE"]
    reasons: list[str]


class FixProposal(BaseModel):
    incident_id: str
    action: str
    target: str
    env: str
    params: dict[str, Any] = {}
    rationale: str
    undo_plan: str
    policy: PolicyVerdict
    rehearsal: dict[str, Any]
    approval_rule: str
    backend: str


class Check(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class ActionResult(BaseModel):
    """Outcome of a changing call (apply_fix, run_regression_tests, run_chaos_experiment)."""
    status: Literal["executed", "awaiting_approval", "rejected", "denied", "dry_run"]
    tool: str
    incident_id: str | None = None
    target: str | None = None
    env: str | None = None
    action: str | None = None
    policy: PolicyVerdict | None = None
    reasons: list[str] = []
    request_id: str | None = None
    expires_at: str | None = None
    approve_command: str | None = None
    planned_call: CallPreview | None = None
    detail: str = ""
    results: list[Check] = []
    backend: str


class RecoveryResult(BaseModel):
    incident_id: str
    recovered: bool
    checks: list[Check]
    backend: str


class RegressionTest(BaseModel):
    test_id: str
    service: str
    env: str
    description: str
    last_result: Literal["passed", "failed", "never_run"] = "never_run"


class RegressionTestList(BaseModel):
    tests: list[RegressionTest]
    backend: str
