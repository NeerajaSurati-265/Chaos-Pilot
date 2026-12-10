"""The real MCP backend (v2 M6b): the M4 agent and the M5 pipeline behind the MCP tools.

Selected with CHAOS_PILOT_MCP_BACKEND=real (default: demo). The MCP layer's guards (kill
switch, policy v2, approvals by binding, audit) still run before every changing call; this
backend then hands the work to the same PipelineV2 the dashboard uses, over the same
incident store, approvals file and kill switch.

- investigate: opens an incident (origin "mcp") and runs it up to the approval request.
  This takes as long as the investigation (often 1-3 minutes).
- apply_fix: called only after the guards consumed the human's approval (or policy said
  AUTO); runs remediation in a thread and waits up to `apply_wait_seconds` for it, so the
  recovery check (minutes) carries on in the background. Use verify_recovery / get_incident.
- verify_recovery: one pass of the recovery checks, read-only.
- Chaos experiments (M7) and regression tests (M9) do not exist here yet: none are listed,
  so the guards refuse them before anything runs.
"""
import threading

from chaos_pilot.core.pipeline_v2 import PipelineError, fix_binding_for
from chaos_pilot.incidents.models import IncidentState
from chaos_pilot.mcp_server.models import (
    CallPreview,
    Check,
    EvidenceItem,
    FixPlan,
    IncidentReport,
    InvestigateResult,
    RecoveryResult,
    RegressionTest,
    RuledOut,
    TriggeringChange,
)
from chaos_pilot.mcp_server.service import NothingToFix, UnknownIncident

S = IncidentState
APPLICABLE = {S.REHEARSING.value, S.AWAITING_APPROVAL.value, S.REMEDIATING.value,
              S.VERIFYING.value, S.RESOLVED.value}


def _findings_fields(findings: dict | None, fallback: str) -> dict:
    f = findings or {}
    return dict(
        summary=f.get("summary") or fallback,
        root_cause=f.get("root_cause") or fallback,
        affected_components=f.get("affected_components") or [],
        started_at=f.get("started_at"),
        triggering_change=TriggeringChange(**(f.get("triggering_change")
                                              or {"type": "unknown", "ref": None})),
        evidence=[EvidenceItem(source=f"{e.get('tool')} [{e.get('call_id')}]", fact=e.get("fact", ""))
                  for e in f.get("evidence", [])],
        ruled_out=[RuledOut(**r) for r in f.get("ruled_out", [])],
        confidence=f.get("confidence", 0.0),
        no_fault_found=bool(f.get("no_fault_found")),
        customer_impact=f.get("customer_impact"),
    )


class RealService:
    name = "real"

    def __init__(self, runtime, *, apply_wait_seconds: float = 60.0):
        self.runtime = runtime
        self.pipeline = runtime.pipeline
        self.apply_wait_seconds = apply_wait_seconds

    def _incident(self, incident_id: str):
        incident = self.runtime.store.get(incident_id)
        if incident is None:
            raise UnknownIncident(incident_id)
        return incident

    @staticmethod
    def _status_line(incident) -> str:
        reason = incident.escalation or incident.failure_reason or incident.abort_reason
        return f"{incident.state}" + (f": {reason}" if reason else "")

    # ---- read-only -----------------------------------------------------------------------

    def investigate(self, problem: str, services: list[str] | None) -> InvestigateResult:
        try:
            incident = self.pipeline.open(problem, services, None, origin="mcp")
        except PipelineError as exc:
            from mcp.server.mcpserver.exceptions import ToolError
            raise ToolError(str(exc)) from exc
        incident = self.pipeline.investigate(incident.id)
        fallback = f"Investigation did not finish ({self._status_line(incident)})"
        return InvestigateResult(incident_id=incident.id, backend=self.name,
                                 **_findings_fields(incident.findings, fallback))

    def get_incident(self, incident_id: str) -> IncidentReport:
        incident = self._incident(incident_id)
        return IncidentReport(
            incident_id=incident.id, problem=incident.problem_description,
            services=incident.services, opened_at=incident.opened_at,
            status=self._status_line(incident),
            timeline=[f"{e['at']} {e['state']}: {e.get('note', '')}" for e in incident.timeline],
            backend=self.name,
            **_findings_fields(incident.findings, "Not investigated yet"))

    def plan_fix(self, incident_id: str) -> FixPlan:
        incident = self._incident(incident_id)
        fix = incident.fix_proposal
        if not fix:
            raise NothingToFix(f"No fix for {incident_id}: "
                               f"{incident.escalation or self._status_line(incident)}")
        if incident.state not in APPLICABLE:
            raise NothingToFix(f"Incident {incident_id} is {self._status_line(incident)}; "
                               "its fix will not be applied.")
        call = fix["call"]
        plan = FixPlan(
            incident_id=incident.id, action=fix["action"], service=fix["service"],
            env=fix["env"], cluster=fix.get("cluster") or "", params=fix.get("params") or {},
            rationale=fix["rationale"], undo_plan=fix["undo_plan"],
            confidence=fix["confidence"], root_cause=fix["root_cause"],
            call=CallPreview(service=call["service"], operation=call["operation"],
                             params=call.get("params") or {}),
        )
        return plan

    def verify_recovery(self, incident_id: str) -> RecoveryResult:
        incident = self._incident(incident_id)
        service = (incident.fix_proposal or {}).get("service") or (
            incident.services[0] if incident.services else None)
        if not service:
            raise NothingToFix(f"Incident {incident_id} names no service to check.")
        scope = self.pipeline.scope_for(incident)
        checker = self.pipeline.verifier_factory(self.pipeline.aws_factory(scope.region))
        result = checker.check_once(incident.env, service)
        return RecoveryResult(incident_id=incident_id, recovered=result.passed, backend=self.name,
                              checks=[Check(name=c.name, passed=c.passed, detail=c.detail)
                                      for c in result.checks])

    def list_regression_tests(self) -> list[RegressionTest]:
        return []  # M9

    def chaos_faults(self) -> tuple[str, ...]:
        return ()  # M7

    def plan_chaos(self, fault: str, env: str, service: str) -> CallPreview:
        raise NothingToFix("Chaos experiments are not available in the real backend yet (M7).")

    def render_report(self, incident_id: str) -> str:
        incident = self._incident(incident_id)
        f = incident.findings or {}
        lines = [f"# Incident {incident.id}", "",
                 f"- **Status:** {self._status_line(incident)}",
                 f"- **Environment:** {incident.env}",
                 f"- **Problem:** {incident.problem_description}",
                 f"- **Root cause:** {f.get('root_cause', 'n/a')} "
                 f"(confidence {f.get('confidence', 'n/a')})"]
        usage = f.get("usage") or {}
        if usage:
            total = sum(usage.get(k, 0) for k in ("input_tokens", "output_tokens",
                                                  "cache_read_input_tokens",
                                                  "cache_creation_input_tokens"))
            lines.append(f"- **LLM usage:** {usage.get('requests', 0)} request(s), {total} tokens "
                         f"({usage.get('model')}), {usage.get('tool_calls', 0)} tool call(s)")
        return "\n".join(lines) + "\n"

    def render_postmortem(self, incident_id: str) -> str:
        incident = self._incident(incident_id)
        if incident.postmortem:
            return incident.postmortem
        from chaos_pilot.agent.postmortem import render_template
        from chaos_pilot.core.pipeline_v2 import postmortem_view
        return render_template(postmortem_view(incident))

    # ---- changing (only after every guard passed) -------------------------------------------

    def apply_fix(self, plan: FixPlan) -> str:
        incident = self._incident(plan.incident_id)
        request_id = None
        if incident.state == S.AWAITING_APPROVAL.value:
            state = self.runtime.approvals.status_for(fix_binding_for(incident))
            if state["status"] != "used":
                raise PipelineError("No consumed approval for this fix; nothing was run.")
            request_id = state["request_id"]
        errors = []

        def run():
            try:
                self.pipeline.execute(plan.incident_id, approval_request_id=request_id,
                                      approved_by="human (via MCP apply_fix)")
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        worker = threading.Thread(target=run, name=f"mcp-apply-{plan.incident_id}", daemon=True)
        worker.start()
        worker.join(self.apply_wait_seconds)
        if errors:
            raise errors[0]
        incident = self._incident(plan.incident_id)
        result = incident.remediation_result or {}
        if worker.is_alive():
            return (f"Fix {result.get('status', 'started')}: {result.get('detail') or ''} "
                    f"Recovery checks are still running; call verify_recovery or "
                    f"get_incident({plan.incident_id}).").strip()
        return f"Incident {plan.incident_id} is {self._status_line(incident)}."

    def run_regression_tests(self, tests):
        raise NothingToFix("Regression tests are not available in the real backend yet (M9).")

    def run_chaos_experiment(self, fault, env, service):
        raise NothingToFix("Chaos experiments are not available in the real backend yet (M7).")
