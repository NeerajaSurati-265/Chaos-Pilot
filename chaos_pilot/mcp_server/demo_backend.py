"""DemoService: a scripted, deterministic backend for the MCP server.

It has no AWS calls, no LLM and no sleeps. Incidents come from a few canned ShopEase stories
and get sequential ids (inc-0001, ...). "Changing" calls only record what they would have
done, and nothing outside this object changes. The demo exists so the MCP server can be tried
in MCP Inspector and Claude Code before the real agent (M4) and pipeline v2 (M5) exist; every
result says backend="demo".

It imports nothing from Chaos-Pilot except the MCP result models and service errors, so no
fault code or answer key can leak into what a client sees.
"""
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from chaos_pilot.mcp_server.models import (
    CallPreview,
    Check,
    EvidenceItem,
    Findings,
    FixPlan,
    IncidentReport,
    InvestigateResult,
    RecoveryResult,
    RegressionTest,
    RuledOut,
    TriggeringChange,
)
from chaos_pilot.mcp_server.service import NothingToFix, UnknownIncident

BACKEND_NAME = "demo"
# A fixed clock keeps every result identical from run to run.
DEMO_EPOCH = datetime(2026, 12, 11, 9, 30, tzinfo=timezone.utc)
DEMO_FAULTS = ("stop_task", "add_latency")


@dataclass
class DemoTemplate:
    """One canned story: words in a complaint that select it, its findings and its fix."""
    keywords: tuple[str, ...]
    findings: Findings
    # Fix without incident_id (filled in when an incident is opened). None = nothing to fix.
    fix: dict | None = None
    recovery: tuple[Check, ...] = ()


@dataclass
class DemoIncident:
    incident_id: str
    problem: str
    services: list[str]
    opened_at: datetime
    findings: Findings
    fix: FixPlan | None
    recovery: tuple[Check, ...]
    timeline: list[str] = field(default_factory=list)
    status: str = "investigated"


def _payments_restart() -> DemoTemplate:
    return DemoTemplate(
        keywords=("payment", "checkout", "card", "order"),
        findings=Findings(
            summary="payments-api tasks keep stopping since the 09:42 deploy, so checkouts fail.",
            root_cause=(
                "Task definition payments-api:58, deployed at 09:42, runs out of memory under "
                "normal load: its tasks stop with exit code 137 about 90 seconds after start."
            ),
            affected_components=["payments-api", "checkout-api"],
            started_at="2026-12-11T09:42:00+00:00",
            triggering_change=TriggeringChange(type="deployment", ref="td:payments-api:58"),
            evidence=[
                EvidenceItem(source="stopped tasks", fact="14 payments-api tasks stopped with exit code 137 since 09:42"),
                EvidenceItem(source="service events", fact="payments-api rolled out task definition 58 at 09:42"),
                EvidenceItem(source="task definition diff", fact="revision 58 sets memory 256 MiB; revision 57 had 512 MiB"),
                EvidenceItem(source="checkout-api logs", fact="312 POST /checkout returned 502 'payments unavailable' since 09:44"),
            ],
            ruled_out=[
                RuledOut(hypothesis="cart-api data store outage", why="cart-api healthy, no store errors in its logs"),
                RuledOut(hypothesis="load balancer misrouting", why="frontend and catalog-api targets all healthy"),
            ],
            confidence=0.86,
            customer_impact="312 failed checkouts in 18 minutes; browsing unaffected",
        ),
        fix=dict(
            action="rollback_to_previous_revision",
            service="payments-api",
            env="prod",
            cluster="shopease-prod",
            params={"from_revision": 58, "to_revision": 57},
            rationale="Revision 57 ran healthy for 6 days before the 09:42 deploy.",
            undo_plan="Roll forward to payments-api:58 again (not advised until its memory setting is fixed).",
            call=CallPreview(
                service="ecs",
                operation="UpdateService",
                params={"cluster": "shopease-prod", "service": "payments-api",
                        "taskDefinition": "payments-api:57"},
            ),
        ),
        recovery=(
            Check(name="running_equals_desired", passed=True, detail="payments-api 2/2 tasks running"),
            Check(name="targets_healthy", passed=True, detail="2/2 payments-api targets healthy"),
            Check(name="no_new_stops", passed=True, detail="no task stopped in the last 5 minutes"),
            Check(name="checkout_success", passed=True, detail="checkout 5xx back to 0% for 5 minutes"),
        ),
    )


def _checkout_slow() -> DemoTemplate:
    return DemoTemplate(
        keywords=("slow", "latency", "timeout", "times out", "peak"),
        findings=Findings(
            summary="checkout-api is CPU-bound at peak and p95 latency is above 2 s.",
            root_cause=(
                "checkout-api runs 2 tasks at 95% CPU during the evening peak; requests queue and "
                "p95 latency rises from 300 ms to 2.4 s."
            ),
            affected_components=["checkout-api"],
            started_at="2026-12-11T18:05:00+00:00",
            triggering_change=TriggeringChange(type="none"),
            evidence=[
                EvidenceItem(source="metrics", fact="checkout-api CPU 95% average over 20 minutes"),
                EvidenceItem(source="metrics", fact="checkout-api p95 latency 2.4 s, baseline 300 ms"),
                EvidenceItem(source="service", fact="checkout-api desired count 2, no recent deploy"),
            ],
            ruled_out=[
                RuledOut(hypothesis="payments-api slow", why="payments-api p95 120 ms, unchanged"),
            ],
            confidence=0.78,
            customer_impact="about 1 in 20 checkouts took longer than 5 s",
        ),
        fix=dict(
            action="scale_service_up",
            service="checkout-api",
            env="staging",
            cluster="shopease-staging",
            params={"current_desired": 2, "increase": 2},
            rationale="More tasks spread the peak load; CPU per task should fall below 60%.",
            undo_plan="Set checkout-api desired count back to 2 after the peak.",
            call=CallPreview(
                service="ecs",
                operation="UpdateService",
                params={"cluster": "shopease-staging", "service": "checkout-api", "desiredCount": 4},
            ),
        ),
        recovery=(
            Check(name="running_equals_desired", passed=True, detail="checkout-api 4/4 tasks running"),
            Check(name="latency_p95", passed=True, detail="p95 340 ms over the last 5 minutes"),
        ),
    )


def _traffic_spike() -> DemoTemplate:
    return DemoTemplate(
        keywords=("busy", "spike", "traffic", "visitors"),
        findings=Findings(
            summary="Traffic doubled for 15 minutes; every service stayed healthy.",
            root_cause="No fault found: a marketing email doubled frontend traffic and the shop handled it.",
            affected_components=[],
            started_at="2026-12-11T12:00:00+00:00",
            triggering_change=TriggeringChange(type="none"),
            evidence=[
                EvidenceItem(source="metrics", fact="frontend requests 2.1x baseline from 12:00 to 12:15"),
                EvidenceItem(source="metrics", fact="5xx rate 0.1% across all services, same as baseline"),
                EvidenceItem(source="service", fact="all 5 services running at desired count"),
            ],
            ruled_out=[
                RuledOut(hypothesis="recent deploy", why="no deploy in the last 24 hours"),
                RuledOut(hypothesis="capacity shortfall", why="CPU peaked at 55%, latency stayed under 400 ms"),
            ],
            confidence=0.9,
            no_fault_found=True,
            customer_impact="none measured",
        ),
    )


def _nothing_found() -> DemoTemplate:
    return DemoTemplate(
        keywords=(),
        findings=Findings(
            summary="No fault found for this description in the demo data.",
            root_cause="No fault found: all services are running at desired count with normal error rates.",
            triggering_change=TriggeringChange(type="none"),
            evidence=[EvidenceItem(source="service", fact="all 5 services running at desired count")],
            confidence=0.5,
            no_fault_found=True,
        ),
    )


def default_templates() -> list[DemoTemplate]:
    """Canned stories, checked in order (so "checkout is slow" finds the latency story before
    the payments one); the last one is the fallback."""
    return [_checkout_slow(), _payments_restart(), _traffic_spike(), _nothing_found()]


def default_regression_tests() -> list[RegressionTest]:
    return [
        RegressionTest(test_id="rt-001", service="payments-api", env="staging",
                       description="payments-api keeps serving checkouts when one task stops"),
        RegressionTest(test_id="rt-002", service="checkout-api", env="staging",
                       description="checkout-api p95 latency stays under 800 ms at peak load"),
    ]


class DemoService:
    """Scripted ChaosPilotService. Deterministic; nothing real is ever changed."""

    def __init__(
        self,
        templates: list[DemoTemplate] | None = None,
        regression_tests: list[RegressionTest] | None = None,
    ):
        self.templates = templates if templates is not None else default_templates()
        self.regression_tests = (
            regression_tests if regression_tests is not None else default_regression_tests()
        )
        self.incidents: dict[str, DemoIncident] = {}
        # What the demo "did", for tests and for honesty in reports.
        self.applied: list[FixPlan] = []
        self.chaos_runs: list[tuple[str, str, str]] = []
        self.regression_runs: list[list[str]] = []

    @property
    def name(self) -> str:
        return BACKEND_NAME

    # ---- read-only -------------------------------------------------------------------------

    def _pick(self, problem: str, services: list[str] | None) -> DemoTemplate:
        text = problem.lower()
        for template in self.templates:
            if any(word in text for word in template.keywords):
                return template
        wanted = set(services or ())
        for template in self.templates:
            if wanted & set(template.findings.affected_components):
                return template
        return self.templates[-1]

    def _incident(self, incident_id: str) -> DemoIncident:
        incident = self.incidents.get(incident_id)
        if incident is None:
            raise UnknownIncident(incident_id)
        return incident

    def investigate(self, problem: str, services: list[str] | None) -> InvestigateResult:
        template = self._pick(problem, services)
        incident_id = f"inc-{len(self.incidents) + 1:04d}"
        opened = DEMO_EPOCH + timedelta(minutes=len(self.incidents))
        fix = None
        if template.fix is not None:
            fix = FixPlan(
                incident_id=incident_id,
                confidence=template.findings.confidence,
                root_cause=template.findings.root_cause,
                **copy.deepcopy(template.fix),
            )
        self.incidents[incident_id] = DemoIncident(
            incident_id=incident_id,
            problem=problem,
            services=list(services or []),
            opened_at=opened,
            findings=template.findings.model_copy(deep=True),
            fix=fix,
            recovery=template.recovery,
            timeline=[f"{opened.isoformat()} opened from the problem description",
                      f"{opened.isoformat()} findings ready (demo data)"],
        )
        return InvestigateResult(
            incident_id=incident_id, backend=BACKEND_NAME,
            **template.findings.model_dump(),
        )

    def get_incident(self, incident_id: str) -> IncidentReport:
        incident = self._incident(incident_id)
        return IncidentReport(
            incident_id=incident.incident_id,
            problem=incident.problem,
            services=incident.services,
            opened_at=incident.opened_at.isoformat(),
            status=incident.status,
            timeline=list(incident.timeline),
            backend=BACKEND_NAME,
            **incident.findings.model_dump(),
        )

    def plan_fix(self, incident_id: str) -> FixPlan:
        incident = self._incident(incident_id)
        if incident.fix is None:
            raise NothingToFix(
                f"Incident {incident_id} has nothing to fix: "
                + ("no fault was found." if incident.findings.no_fault_found
                   else "no allow-listed action fits these findings.")
            )
        return incident.fix.model_copy(deep=True)

    def verify_recovery(self, incident_id: str) -> RecoveryResult:
        incident = self._incident(incident_id)
        if incident.findings.no_fault_found:
            checks = [Check(name="services_healthy", passed=True,
                            detail="all services running at desired count")]
        elif incident.status != "fix_applied":
            checks = [Check(name="fix_applied", passed=False,
                            detail="no fix has been applied to this incident yet")]
        else:
            checks = list(incident.recovery)
        return RecoveryResult(
            incident_id=incident_id,
            recovered=all(c.passed for c in checks),
            checks=checks,
            backend=BACKEND_NAME,
        )

    def list_regression_tests(self) -> list[RegressionTest]:
        return [t.model_copy() for t in self.regression_tests]

    def chaos_faults(self) -> tuple[str, ...]:
        return DEMO_FAULTS

    def plan_chaos(self, fault: str, env: str, service: str) -> CallPreview:
        cluster = f"shopease-{env}"
        if fault == "stop_task":
            return CallPreview(service="ecs", operation="StopTask",
                               params={"cluster": cluster, "service": service, "count": 1})
        return CallPreview(service="ecs", operation="UpdateService",
                           params={"cluster": cluster, "service": service,
                                   "addedLatencyMs": 500, "durationSeconds": 300})

    def render_report(self, incident_id: str) -> str:
        r = self.get_incident(incident_id)
        lines = [
            f"# Incident {r.incident_id}",
            "",
            "> Demo backend: canned data, nothing was read from or changed in AWS.",
            "",
            f"**Problem:** {r.problem}",
            f"**Status:** {r.status}",
            f"**Summary:** {r.summary}",
            f"**Root cause:** {r.root_cause}",
            f"**Confidence:** {r.confidence:.2f}",
            f"**No fault found:** {'yes' if r.no_fault_found else 'no'}",
            f"**Customer impact:** {r.customer_impact or 'unknown'}",
            "",
            "## Evidence",
            *[f"- {e.source}: {e.fact}" for e in r.evidence],
            "",
            "## Ruled out",
            *([f"- {x.hypothesis}: {x.why}" for x in r.ruled_out] or ["- none"]),
            "",
            "## Timeline",
            *[f"- {t}" for t in r.timeline],
        ]
        return "\n".join(lines) + "\n"

    def render_postmortem(self, incident_id: str) -> str:
        incident = self._incident(incident_id)
        r = self.get_incident(incident_id)
        fix = incident.fix
        action = (f"{fix.action} on {fix.service} ({fix.env})" if fix else "none needed")
        return "\n".join([
            f"# Postmortem: {r.incident_id}",
            "",
            "> Demo backend: draft written from canned data.",
            "",
            "## What happened",
            r.summary,
            "",
            "## Why",
            r.root_cause,
            "",
            "## Customer impact",
            r.customer_impact or "unknown",
            "",
            "## Fix",
            f"Proposed: {action}. Status: {r.status}.",
            "",
            "## Follow-ups",
            "- Add a regression test for this failure once the fix is verified.",
        ]) + "\n"

    # ---- changing (called only after the MCP guards pass) -----------------------------------

    def apply_fix(self, plan: FixPlan) -> str:
        incident = self._incident(plan.incident_id)
        self.applied.append(plan)
        incident.status = "fix_applied"
        incident.timeline.append(
            f"{incident.opened_at.isoformat()} demo: recorded {plan.action} on {plan.service} "
            f"({plan.env}); nothing real was changed"
        )
        return f"Demo backend: recorded {plan.action} on {plan.service} in {plan.env}. Nothing real was changed."

    def run_regression_tests(self, tests: list[RegressionTest]) -> list[Check]:
        self.regression_runs.append([t.test_id for t in tests])
        for stored in self.regression_tests:
            if stored.test_id in {t.test_id for t in tests}:
                stored.last_result = "passed"
        return [Check(name=t.test_id, passed=True, detail=f"demo: {t.description}") for t in tests]

    def run_chaos_experiment(self, fault: str, env: str, service: str) -> str:
        self.chaos_runs.append((fault, env, service))
        return f"Demo backend: recorded {fault} on {service} in {env}. Nothing real was changed."
