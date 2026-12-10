"""Pipeline v2 (M5): problem -> investigation -> fix plan -> policy -> rehearsal (placeholder)
-> approval -> remediation -> recovery check -> postmortem + notification.

The v1 pipeline (core/pipeline.py) is untouched. This one never sees a scenario: the agent
gets only the problem text and a Scope. Every stage:
  - starts at a kill-switch checkpoint (an engage anywhere, in any process, aborts the run);
  - persists the incident (JsonIncidentStore, shared with the MCP server and the CLI);
  - writes one incident_stage audit event.

Approval: the incident's fix is bound to an approval request (same binding as the MCP layer's
fix_binding). A human approves it in the dashboard or the CLI. Whoever consumes the approval
(the dashboard's waiting thread, or MCP apply_fix) is the only one that executes it: the
consumption is atomic in ApprovalStore and the AWAITING_APPROVAL -> REMEDIATING claim is made
under the incident store lock.
"""
import logging
from datetime import datetime, timezone
from typing import Callable

from chaos_pilot.agent.findings import FORCE_NEW_DEPLOYMENT, RESTORE_SG_RULE, ROLLBACK, SCALE_UP
from chaos_pilot.agent.fix_planner import Escalation, plan_fix
from chaos_pilot.agent.postmortem import render as render_postmortem
from chaos_pilot.audit.log import EventType, PlannedCall, perform
from chaos_pilot.core.killswitch import Aborted
from chaos_pilot.evidence.redact import redact
from chaos_pilot.evidence.scope import Scope, ScopeError
from chaos_pilot.incidents.models import Decision, Diagnosis, IncidentState, PolicyDecision
from chaos_pilot.incidents.v2 import REHEARSAL_PLACEHOLDER, IncidentV2
from chaos_pilot.mcp_server.approvals import ApprovalsUnavailable
from chaos_pilot.notify.base import Notification
from chaos_pilot.policy.v2 import ALLOWED_ACTIONS, ProposedAction, Target
from chaos_pilot.remediation.engine import (
    RemediationContext,
    RemediationEngine,
    RemediationRefused,
)
from chaos_pilot.remediation.executors import (
    ForceNewDeployment,
    RestoreSecurityGroupRule,
    RollbackToPreviousRevision,
    ScaleServiceUp,
)

logger = logging.getLogger(__name__)
S = IncidentState
ACTOR = "pipeline_v2"
INVESTIGATION_WINDOW_MINUTES = 60


class PipelineError(Exception):
    """The request cannot be accepted (bad env/service, wrong state). Safe to show."""


class _RemediationFailed(Exception):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def fix_binding_for(incident: IncidentV2) -> dict:
    """Everything an approval of this incident's fix covers. Must equal the MCP layer's
    guards.fix_binding() of the FixPlan the real backend builds from the same incident."""
    fix = incident.fix_proposal or {}
    call = fix.get("call") or {}
    return {
        "kind": "apply_fix",
        "incident_id": incident.id,
        "action": fix.get("action"),
        "service": fix.get("service"),
        "cluster": fix.get("cluster") or "",
        "env": fix.get("env"),
        "params": fix.get("params") or {},
        "call": {"service": call.get("service"), "operation": call.get("operation"),
                 "params": call.get("params") or {}},
    }


def postmortem_view(incident: IncidentV2) -> dict:
    data = incident.to_dict()
    data.update(incident_id=incident.id, problem=incident.problem_description)
    if incident.escalation and not incident.fix_proposal:
        data["fix_proposal"] = {"action": "escalate_to_human", "reason": incident.escalation}
    return data


def default_env(config) -> str:
    usable = [name for name, e in config.environments.items() if e.cluster and e.services]
    if len(usable) == 1:
        return usable[0]
    if "staging" in usable:
        return "staging"
    raise PipelineError("Name an environment: " + (", ".join(sorted(usable)) or
                                                   "none has a cluster and services configured"))


class PipelineV2:
    def __init__(self, *, config, policy, history, audit, store, approvals, kill_switch,
                 investigator_factory: Callable, aws_factory: Callable,
                 client_factory: Callable | None = None, verifier_factory: Callable | None = None,
                 notifier=None, postmortem_polish: Callable | None = None,
                 clock: Callable[[], datetime] = _utc_now, approval_poll_seconds: float = 5.0):
        self.config = config
        self.policy = policy
        self.history = history
        self.audit = audit
        self.store = store
        self.approvals = approvals
        self.kill_switch = kill_switch
        self.investigator_factory = investigator_factory  # (aws) -> Investigator
        self.aws_factory = aws_factory  # (region) -> ReadOnlyAws
        self.client_factory = client_factory or _make_client  # (service, region) -> boto3 client
        self.verifier_factory = verifier_factory or self._default_verifier  # (aws) -> checker
        self.notifier = notifier
        self.polish = postmortem_polish
        self.clock = clock
        self.approval_poll_seconds = approval_poll_seconds

    # ---- helpers ---------------------------------------------------------------------------

    def _default_verifier(self, aws):
        from chaos_pilot.verify.recovery import RecoveryChecker
        return RecoveryChecker(self.config, aws, self.audit, clock=self.clock)

    def _stage(self, incident: IncidentV2, stage: str, **extra) -> None:
        self.audit.record(ACTOR, EventType.INCIDENT_STAGE, {
            "incident_id": incident.id, "stage": stage, "state": incident.state, **extra})

    def _mutate(self, incident_id: str, change, stage: str, **extra) -> IncidentV2:
        incident = self.store.update(incident_id, change)
        self._stage(incident, stage, **extra)
        return incident

    def get(self, incident_id: str) -> IncidentV2:
        incident = self.store.get(incident_id)
        if incident is None:
            raise KeyError(incident_id)
        return incident

    def scope_for(self, incident: IncidentV2) -> Scope:
        return Scope.from_config(self.config, incident.env,
                                 minutes=INVESTIGATION_WINDOW_MINUTES, clock=self.clock)

    def _decide(self, incident: IncidentV2) -> PolicyDecision:
        fix = incident.fix_proposal
        findings = incident.findings or {}
        diagnosis = Diagnosis(
            likely_cause=fix["root_cause"], confidence=fix["confidence"],
            explanation=fix["rationale"], recommended_action=fix["action"],
            investigator=findings.get("investigator", "llm"),
        )
        return self.policy.decide(ProposedAction(fix["action"], dict(fix["params"])),
                                  Target(fix["service"], incident.id, fix["cluster"]),
                                  fix["env"], diagnosis)

    # ---- stage 1: open --------------------------------------------------------------------

    def open(self, problem: str, services: list[str] | None = None, env: str | None = None,
             origin: str = "dashboard") -> IncidentV2:
        problem = (problem or "").strip()
        if not problem:
            raise PipelineError("Describe the problem in a few words.")
        if len(problem) > 4000:
            raise PipelineError("The problem description is too long (max 4000 characters).")
        env = env or default_env(self.config)
        try:
            scope = Scope.from_config(self.config, env, clock=self.clock)
        except ScopeError as exc:
            raise PipelineError(str(exc)) from exc
        services = sorted(set(services or []))
        unknown = [s for s in services if s not in scope.services]
        if unknown:
            raise PipelineError(f"Not a service of {env}: {', '.join(unknown)} "
                                f"(services: {', '.join(scope.services)})")
        if origin not in ("dashboard", "mcp"):
            raise PipelineError(f"Unknown origin {origin!r}")
        incident = IncidentV2(problem_description=redact(problem).text, env=env,
                              services=services, origin=origin)
        self.store.add(incident)
        self._stage(incident, "opened", origin=origin, services=services)
        return incident

    # ---- stages 2-6: investigate, plan, policy, rehearsal, approval request ------------------

    def investigate(self, incident_id: str) -> IncidentV2:
        """Runs until the incident awaits approval, is ready for an AUTO fix (REHEARSING), or
        ends (ESCALATED, REJECTED, ABORTED, FAILED)."""
        guard = self.kill_switch.guard()
        stage = "investigation"
        try:
            guard.checkpoint("before investigation")
            incident = self._mutate(incident_id, lambda i: i.transition(
                S.INVESTIGATING, "Investigating with read-only evidence tools"), "investigating")
            scope = self.scope_for(incident)
            aws = self.aws_factory(scope.region)
            problem = incident.problem_description
            if incident.services:
                problem += f"\n(Reporter mentions: {', '.join(incident.services)})"
            # Only (problem, scope) reach the agent. Nothing else from the incident does.
            result = self.investigator_factory(aws).investigate(problem, scope)
            findings = result.findings
            findings_dict = findings.model_dump(mode="json")
            trace = result.trace_summary()

            stage = "fix planning"
            guard.checkpoint("before fix planning")
            rules = self.policy.rules
            plan = plan_fix(findings, scope, aws=aws, audit=self.audit,
                            scale_max_increase=rules.scale.max_increase,
                            scale_max_desired=rules.scale.max_desired,
                            min_confidence=self.config.agent.min_fix_confidence)

            def record_findings(i: IncidentV2):
                i.findings = findings_dict
                i.tool_trace = trace
                if findings.escalate_to_human or findings.no_fault_found:
                    i.human_intervention = findings.escalate_to_human

            if isinstance(plan, Escalation):
                def escalate(i: IncidentV2):
                    record_findings(i)
                    i.escalation = plan.reason
                    i.transition(S.ESCALATED, f"No fix proposed: {plan.reason}")
                incident = self._mutate(incident_id, escalate, "escalated", reason=plan.reason,
                                        usage=findings_dict.get("usage"))
                return self.finish(incident_id)

            def with_plan(i: IncidentV2):
                record_findings(i)
                i.fix_proposal = plan.model_dump(mode="json")
            incident = self._mutate(incident_id, with_plan, "fix_planned", action=plan.action,
                                    service=plan.service, usage=findings_dict.get("usage"))

            stage = "policy"
            guard.checkpoint("before policy")
            decision = self._decide(incident)
            verdict = {"decision": decision.decision.value, "reasons": list(decision.reasons)}

            def decided(i: IncidentV2):
                i.policy = verdict
                i.transition(S.POLICY_DECIDED, f"Policy: {verdict['decision']}")
            incident = self._mutate(incident_id, decided, "policy_decided", policy=verdict)
            if decision.decision is Decision.DENY:
                self._mutate(incident_id, lambda i: i.transition(
                    S.REJECTED, "Policy denied: " + "; ".join(decision.reasons)), "rejected")
                return self.finish(incident_id)
            if decision.decision is Decision.ESCALATE:
                self._mutate(incident_id, lambda i: i.transition(
                    S.ESCALATED, "Policy escalated to a human"), "escalated")
                return self.finish(incident_id)

            stage = "rehearsal"
            guard.checkpoint("before rehearsal")

            def rehearse(i: IncidentV2):
                i.rehearsal = dict(REHEARSAL_PLACEHOLDER)
                i.transition(S.REHEARSING, "Rehearsal not run yet (arrives in M8)")
            incident = self._mutate(incident_id, rehearse, "rehearsing")

            if self.config.dry_run:
                call = incident.fix_proposal["call"]
                perform(self.audit, PlannedCall(call["service"], call["operation"],
                                                dict(call["params"])),
                        lambda: None, dry_run=True, actor=ACTOR, incident_id=incident_id)
                self._mutate(incident_id, lambda i: i.transition(
                    S.ESCALATED, "Dry-run mode: the planned call was recorded, nothing was run"),
                    "dry_run")
                return self.finish(incident_id)

            if decision.decision is Decision.HUMAN_APPROVAL:
                return self._request_approval(incident_id)
            return self.get(incident_id)  # AUTO: ready to execute
        except Aborted as exc:
            return self._abort(incident_id, exc)
        except Exception as exc:  # noqa: BLE001 - recorded on the incident, never hidden
            logger.exception("Pipeline v2 %s failed for %s", stage, incident_id)
            return self._fail(incident_id, f"{stage} failed: {type(exc).__name__}: {exc}")

    def _request_approval(self, incident_id: str) -> IncidentV2:
        incident = self.get(incident_id)
        fix = incident.fix_proposal
        summary = (f"{fix['action']} on {fix['service']} in {fix['env']} for incident "
                   f"{incident_id}")
        req = self.approvals.request(fix_binding_for(incident), summary)

        def awaiting(i: IncidentV2):
            i.approval_request_id = req.request_id
            i.transition(S.AWAITING_APPROVAL,
                         f"Approval request {req.request_id} (expires {req.expires_at})")
        return self._mutate(incident_id, awaiting, "awaiting_approval",
                            request_id=req.request_id)

    # ---- dashboard-origin: run everything, waiting for the approval -------------------------

    def run(self, incident_id: str, sleeper: Callable[[float], None] | None = None) -> IncidentV2:
        incident = self.investigate(incident_id)
        if incident.state == S.REHEARSING.value:
            return self.execute(incident_id)
        if incident.state == S.AWAITING_APPROVAL.value:
            return self.wait_for_approval(incident_id)
        return incident

    def wait_for_approval(self, incident_id: str) -> IncidentV2:
        guard = self.kill_switch.guard()
        warned = False
        try:
            while True:
                guard.checkpoint("waiting for approval")
                incident = self.get(incident_id)
                if incident.state != S.AWAITING_APPROVAL.value:
                    return incident  # handled elsewhere (e.g. MCP apply_fix)
                binding = fix_binding_for(incident)
                try:
                    state = self.approvals.status_for(binding)
                except ApprovalsUnavailable as exc:
                    if not warned:
                        self._mutate(incident_id, lambda i: i.note(f"Approvals unavailable, "
                                     f"nothing counts as approved: {exc}"), "approvals_unavailable")
                        warned = True
                    state = {"status": "pending"}
                status = state["status"]
                if status == "approved":
                    request_id = self.approvals.consume_approved(binding)
                    if request_id:
                        return self.execute(incident_id, approval_request_id=request_id,
                                            approved_by=state.get("decided_by"))
                elif status == "rejected":
                    who = state.get("decided_by") or "a human"
                    self._mutate(incident_id, lambda i: i.transition(
                        S.REJECTED, f"Approval request rejected by {who}"), "rejected")
                    return self.finish(incident_id)
                elif status == "expired":
                    self._fail(incident_id, "The approval request expired before anyone "
                                            "approved it. Nothing was run.")
                    return self.get(incident_id)
                elif status == "used":
                    return self.get(incident_id)
                guard.pause(self.approval_poll_seconds, "waiting for approval")
        except Aborted as exc:
            return self._abort(incident_id, exc)

    # ---- stages 7-9: remediate, verify, finish ----------------------------------------------

    def execute(self, incident_id: str, *, approval_request_id: str | None = None,
                approved_by: str | None = None) -> IncidentV2:
        """Run the approved (or AUTO) fix. approval_request_id: an approval already consumed
        for exactly this incident's fix binding (by the caller)."""
        guard = self.kill_switch.guard()
        stage = "remediation"
        try:
            guard.checkpoint("before remediation")
            incident = self.get(incident_id)
            decision = self._decide(incident)
            if decision.decision in (Decision.DENY, Decision.ESCALATE):
                end = S.REJECTED if decision.decision is Decision.DENY else S.ESCALATED
                self._mutate(incident_id, lambda i: i.transition(
                    end, "Policy re-check: " + "; ".join(decision.reasons)), "policy_recheck",
                    decision=decision.decision.value)
                return self.finish(incident_id)
            if decision.decision is Decision.HUMAN_APPROVAL and approval_request_id is None:
                if incident.state == S.REHEARSING.value:
                    return self._request_approval(incident_id)
                raise PipelineError("This fix needs an approval that was not given.")

            def claim(i: IncidentV2):
                allowed = {S.AWAITING_APPROVAL.value} if approval_request_id else {S.REHEARSING.value}
                if i.state not in allowed:
                    raise PipelineError(f"Incident {i.id} is {i.state}; nothing was run.")
                if approval_request_id:
                    i.approval_request_id = approval_request_id
                    i.human_intervention = True
                note = (f"Approved (request {approval_request_id}"
                        + (f", by {approved_by}" if approved_by else "") + ")"
                        if approval_request_id else "Policy allows this automatically")
                i.transition(S.REMEDIATING, note)
            incident = self._mutate(incident_id, claim, "remediating",
                                    request_id=approval_request_id)

            fix = incident.fix_proposal
            result = self._remediate(incident, decision, approved=approval_request_id is not None)
            self.history.record_executed(incident_id, fix["service"], fix["action"])

            def remediated(i: IncidentV2):
                i.remediation_result = result.to_dict()
                if result.succeeded:
                    i.transition(S.VERIFYING, result.detail)
            incident = self._mutate(incident_id, remediated, "remediated",
                                    status=result.status.value)
            if not result.succeeded:
                return self._fail(incident_id, f"Remediation failed: {result.error}")

            stage = "verification"
            guard.checkpoint("before verification")
            aws = self.aws_factory(self.scope_for(incident).region)
            verification = self.verifier_factory(aws).verify(incident.env, fix["service"], guard)
            checks = [{"name": c.name, "passed": c.passed, "detail": c.detail}
                      for c in verification.checks]

            def verified(i: IncidentV2):
                i.verification = checks
                if verification.passed:
                    i.transition(S.RESOLVED, "Recovery checks passed")
            self._mutate(incident_id, verified, "verified", passed=verification.passed)
            if not verification.passed:
                return self._fail(incident_id, "Recovery checks did not pass in time; "
                                               "a human must look at it")
            return self.finish(incident_id)
        except PipelineError:
            raise
        except Aborted as exc:
            return self._abort(incident_id, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Pipeline v2 %s failed for %s", stage, incident_id)
            return self._fail(incident_id, f"{stage} failed: {type(exc).__name__}: {exc}")

    def _executors(self, region: str):
        scale = self.policy.rules.scale
        ecs = self.client_factory("ecs", region)
        return [
            RollbackToPreviousRevision(ecs),
            RestoreSecurityGroupRule(self.client_factory("ec2", region)),
            ForceNewDeployment(ecs),
            ScaleServiceUp(ecs, max_increase=scale.max_increase, max_desired=scale.max_desired),
        ]

    @staticmethod
    def _context(fix: dict) -> RemediationContext:
        params = fix.get("params") or {}
        base = {"cluster": fix["cluster"], "service": fix["service"]}
        action = fix["action"]
        if action == ROLLBACK:
            # The planner chose a revision that reached a steady state (rule 17).
            return RemediationContext(**base, known_good_task_definition=params["task_definition"],
                                      known_good_was_healthy=True)
        if action == RESTORE_SG_RULE:
            return RemediationContext(**base, security_group_id=params["security_group_id"],
                                      source_security_group_id=params["source_security_group_id"],
                                      port=params["port"], known_good_rule_captured=True)
        if action == SCALE_UP:
            return RemediationContext(**base, desired_count=params["current_desired"],
                                      increase=params["increase"])
        if action == FORCE_NEW_DEPLOYMENT:
            return RemediationContext(**base)
        raise RemediationRefused(f"'{action}' is not an allow-listed action")

    def _remediate(self, incident: IncidentV2, decision: PolicyDecision, *, approved: bool):
        fix = incident.fix_proposal
        engine = RemediationEngine(self._executors(fix["region"]), ALLOWED_ACTIONS)
        context = self._context(fix)
        outcome = {}

        def invoke():
            result = engine.execute(decision, approved, context)
            outcome["result"] = result
            if not result.succeeded:
                raise _RemediationFailed(result.error)
            return result.detail

        call = fix["call"]
        try:
            perform(self.audit, PlannedCall(call["service"], call["operation"],
                                            dict(call["params"])),
                    invoke, dry_run=False, actor=ACTOR, incident_id=incident.id)
        except _RemediationFailed:
            pass
        return outcome["result"]

    def finish(self, incident_id: str) -> IncidentV2:
        """Postmortem + notification for an incident that reached an end state."""
        incident = self.get(incident_id)
        text = render_postmortem(postmortem_view(incident), polish=self.polish)
        incident = self._mutate(incident_id, lambda i: setattr(i, "postmortem", text),
                                "postmortem", state_at_end=incident.state)
        if self.notifier is not None:
            try:
                self.notifier.notify(_notification(incident))
            except Exception as exc:  # noqa: BLE001 - a notifier never changes the incident
                incident = self._mutate(incident_id, lambda i: i.note(
                    f"Notification failed: {type(exc).__name__}"), "notify_failed")
        return incident

    def _fail(self, incident_id: str, reason: str) -> IncidentV2:
        def fail(i: IncidentV2):
            if not i.terminal:
                i.fail(reason)
                i.human_intervention = True
        self._mutate(incident_id, fail, "failed", reason=reason)
        return self.finish(incident_id)

    def _abort(self, incident_id: str, exc: Aborted) -> IncidentV2:
        reason = f"Kill switch: {exc}"

        def abort(i: IncidentV2):
            if not i.terminal:
                i.abort(reason)
        self._mutate(incident_id, abort, "aborted", reason=reason)
        return self.finish(incident_id)


def _notification(incident: IncidentV2) -> Notification:
    findings = incident.findings or {}
    state = incident.state
    verification = ("not run" if not incident.verification else
                    "passed" if all(c["passed"] for c in incident.verification) else "failed")
    return Notification(
        incident_id=incident.id,
        scenario="",
        state=state,
        likely_cause=findings.get("root_cause"),
        policy_decision=(incident.policy or {}).get("decision"),
        executed_action=(incident.remediation_result or {}).get("action"),
        verification_result=verification,
        recovery_seconds=None,
        human_intervention=incident.human_intervention,
        needs_human_attention=state in ("ESCALATED", "FAILED", "ABORTED", "AWAITING_APPROVAL"),
        escalation_reason=incident.escalation or incident.failure_reason or incident.abort_reason,
        failure_reason=incident.failure_reason,
    )


def _make_client(service: str, region: str):
    from chaos_pilot.core.aws import make_client
    return make_client(service, region_name=region)
