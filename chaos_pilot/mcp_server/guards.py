"""Server-side checks that run before any changing MCP call, every time.

apply_fix, in order:
  1. kill switch engaged                          -> ToolError, nothing runs
  2. policy v2 decide(action, target, env, diag)  -> DENY/ESCALATE: status "denied"
  3. dry-run mode                                 -> status "dry_run" with the planned call;
                                                     no approval requested or consumed
  4. approval, looked up by the exact planned call (no approval value exists; v2 M5):
     none / expired -> a pending request, status "awaiting_approval"; pending -> the same;
     rejected -> status "rejected" once, then a fresh request; used -> ToolError for a fix
     (already applied), a fresh request for chaos/regression runs; approvals file missing
     or corrupt -> ToolError (fail closed). AUTO skips this, and only rules.yaml can make an
     action AUTO, never in prod. An approval for a different planned call never matches.
  5. re-check 1 and 2, and that the backend's plan is still the one approved
  6. consume the approval atomically (one caller wins), call the backend through
     audit.perform(), record the executed action in the policy's ActionHistory

run_chaos_experiment and run_regression_tests use the same steps, with two differences:
the fault must be one the backend knows and every target must be a configured chaos target
in a staging/sandbox environment (step 2), and approval is *always* required. Policy v2 is
not consulted for them because it only knows the four remediation actions (it would DENY
everything else); they are not remediation and never count towards its blast radius.
"""
from chaos_pilot.audit.log import PlannedCall, perform
from chaos_pilot.incidents.models import Decision, Diagnosis
from chaos_pilot.mcp_server.approvals import ApprovalError, ApprovalStore, binding_hash
from chaos_pilot.mcp_server.models import ActionResult, CallPreview, FixPlan, PolicyVerdict
from chaos_pilot.mcp_server.service import ChaosPilotService
from chaos_pilot.policy.v2 import ProposedAction, Target
from mcp.server.mcpserver.exceptions import ToolError

APPROVE_COMMAND = "python -m chaos_pilot.mcp_server.approve_cli approve {request_id}"
ACTOR = "mcp_server"
CHAOS_TIERS = ("staging", "sandbox")


def fix_binding(plan: FixPlan) -> dict:
    """Everything an apply_fix approval covers."""
    return {
        "kind": "apply_fix",
        "incident_id": plan.incident_id,
        "action": plan.action,
        "service": plan.service,
        "cluster": plan.cluster,
        "env": plan.env,
        "params": plan.params,
        "call": plan.call.model_dump(),
    }


def _verdict(decision) -> PolicyVerdict:
    return PolicyVerdict(decision=decision.decision.value, reasons=list(decision.reasons))


class Guards:
    def __init__(self, service: ChaosPilotService, safety, kill_switch, approvals: ApprovalStore):
        self.service = service
        self.config = safety.config
        self.policy = safety.policy
        self.history = safety.history
        self.audit = safety.audit
        self.kill_switch = kill_switch
        self.approvals = approvals

    # ---- shared steps ----------------------------------------------------------------------

    def check_kill_switch(self) -> None:
        if self.kill_switch.engaged:
            raise ToolError(
                f"Kill switch is engaged ({self.kill_switch.reason}). Nothing was run. "
                "A human must release it first."
            )

    def policy_decision(self, plan: FixPlan):
        diagnosis = Diagnosis(
            likely_cause=plan.root_cause,
            confidence=plan.confidence,
            explanation=plan.rationale,
            recommended_action=plan.action,
            investigator=self.service.name,
        )
        return self.policy.decide(
            ProposedAction(plan.action, dict(plan.params)),
            Target(plan.service, plan.incident_id, plan.cluster),
            plan.env,
            diagnosis,
        )

    def _awaiting(self, base: dict, binding: dict, summary: str) -> ActionResult:
        try:
            req = self.approvals.request(binding, summary)
        except ApprovalError as exc:
            raise ToolError(f"Approval refused: {exc} Nothing was run.") from exc
        return ActionResult(
            status="awaiting_approval",
            request_id=req.request_id,
            expires_at=req.expires_at,
            approve_command=APPROVE_COMMAND.format(request_id=req.request_id),
            detail=(
                f"Approval needed for: {summary}. Ask the user to approve request "
                f"{req.request_id} in the Chaos-Pilot dashboard (Approvals) or with the "
                f"approve CLI, then call this tool again with the same arguments. There is "
                f"no approval value to pass. The request expires at {req.expires_at}."
            ),
            **base,
        )

    def _approval_state(self, binding: dict) -> dict:
        try:
            return self.approvals.status_for(binding)
        except ApprovalError as exc:
            raise ToolError(f"Approval refused: {exc} Nothing was run.") from exc

    def _gate(self, base: dict, binding: dict, summary: str, *,
              used_refuses: bool) -> ActionResult | None:
        """None when an approval for exactly this planned call is ready to consume;
        otherwise the result to return (awaiting / rejected). Raises for a used fix."""
        state = self._approval_state(binding)
        status = state["status"]
        if status == "approved":
            return None
        if status == "rejected" and not state["reported"]:
            self.approvals.mark_reported(state["request_id"])
            return ActionResult(
                status="rejected", request_id=state["request_id"],
                detail=(f"A human rejected request {state['request_id']} ({summary}). "
                        "Nothing was run. Do not retry unless the user asks; calling again "
                        "opens a new approval request."),
                **base,
            )
        if status == "used" and used_refuses:
            raise ToolError(f"This fix was already applied with approval request "
                            f"{state['request_id']} at {state['used_at']}. Nothing was run.")
        return self._awaiting(base, binding, summary)

    def _consume(self, binding: dict) -> str:
        rid = self.approvals.consume_approved(binding)
        if rid is None:
            raise ToolError("Approval refused: the approval is no longer valid (used, expired "
                            "or the approvals file cannot be read). Nothing was run.")
        return rid

    def _dry_run(self, base: dict, call: CallPreview, incident_id: str | None) -> ActionResult:
        perform(
            self.audit, PlannedCall(call.service, call.operation, dict(call.params)),
            lambda: None, dry_run=True, actor=ACTOR, incident_id=incident_id,
        )
        return ActionResult(
            status="dry_run", planned_call=call,
            detail="Dry-run mode: this is the call that would be made. Nothing was run.",
            **base,
        )

    def _execute(self, call: CallPreview, invoke, incident_id: str | None):
        return perform(
            self.audit, PlannedCall(call.service, call.operation, dict(call.params)),
            invoke, dry_run=False, actor=ACTOR, incident_id=incident_id,
        )

    # ---- apply_fix ---------------------------------------------------------------------------

    def apply_fix(self, incident_id: str) -> ActionResult:
        self.check_kill_switch()
        plan = self.service.plan_fix(incident_id)
        decision = self.policy_decision(plan)
        base = dict(
            tool="apply_fix", incident_id=incident_id, target=plan.service, env=plan.env,
            action=plan.action, policy=_verdict(decision), backend=self.service.name,
        )
        if decision.decision in (Decision.DENY, Decision.ESCALATE):
            return ActionResult(status="denied", reasons=list(decision.reasons),
                                detail="Policy refused this action. Nothing was run.", **base)
        if decision.decision not in (Decision.AUTO, Decision.HUMAN_APPROVAL):
            raise ToolError(f"Unexpected policy decision {decision.decision!r}. Nothing was run.")

        binding = fix_binding(plan)
        if self.config.dry_run:
            return self._dry_run(base, plan.call, incident_id)

        needs_approval = decision.decision is Decision.HUMAN_APPROVAL
        if needs_approval:
            summary = f"{plan.action} on {plan.service} in {plan.env} for incident {incident_id}"
            waiting = self._gate(base, binding, summary, used_refuses=True)
            if waiting is not None:
                return waiting

        # Re-check right before acting: kill switch, the plan itself, then policy.
        self.check_kill_switch()
        latest = self.service.plan_fix(incident_id)
        if binding_hash(fix_binding(latest)) != binding_hash(binding):
            raise ToolError("The proposed fix changed during this call. Nothing was run.")
        recheck = self.policy_decision(latest)
        if recheck.decision is not decision.decision:
            if recheck.decision in (Decision.DENY, Decision.ESCALATE):
                base["policy"] = _verdict(recheck)
                return ActionResult(status="denied", reasons=list(recheck.reasons),
                                    detail="Policy refused this action on re-check. Nothing was run.",
                                    **base)
            if recheck.decision is Decision.HUMAN_APPROVAL and not needs_approval:
                raise ToolError("Policy now requires human approval. Call apply_fix again.")

        request_id = self._consume(binding) if needs_approval else None
        detail = self._execute(plan.call, lambda: self.service.apply_fix(plan), incident_id)
        self.history.record_executed(plan.incident_id, plan.service, plan.action)
        return ActionResult(status="executed", planned_call=plan.call, detail=str(detail),
                            request_id=request_id, **base)

    # ---- chaos and regression ----------------------------------------------------------------

    def chaos_target(self, target: str) -> tuple[str, str]:
        """Resolve 'env/service' or a bare service to a configured staging/sandbox target."""
        configured = {(t.env, t.service) for t in self.config.chaos_targets}
        listed = ", ".join(f"{e}/{s}" for e, s in sorted(configured)) or "none configured"
        refusal = (f"Refused: '{target}' is not a configured staging/sandbox chaos target "
                   f"(configured: {listed}). Nothing was run.")
        target = (target or "").strip()
        if "/" in target:
            env, service = target.split("/", 1)
        else:
            matches = [(e, s) for e, s in configured if s == target]
            if len(matches) > 1:
                raise ToolError(f"'{target}' is configured in several environments; "
                                f"use env/service, one of: {listed}")
            if not matches:
                raise ToolError(refusal)
            env, service = matches[0]
        environment = self.config.environments.get(env)
        if (env, service) not in configured or environment is None or environment.is_prod \
                or environment.tier not in CHAOS_TIERS:
            raise ToolError(refusal)
        return env, service

    def _always_approved_run(self, base, binding, summary, call, invoke):
        """Returns an ActionResult to hand back as is, or (request_id, backend output)."""
        if self.config.dry_run:
            return self._dry_run(base, call, None)
        waiting = self._gate(base, binding, summary, used_refuses=False)
        if waiting is not None:
            return waiting
        self.check_kill_switch()
        request_id = self._consume(binding)
        return request_id, self._execute(call, invoke, None)

    def run_chaos_experiment(self, fault: str, target: str) -> ActionResult:
        self.check_kill_switch()
        known = self.service.chaos_faults()
        if fault not in known:
            raise ToolError(f"Unknown fault '{fault}'. Known faults: {', '.join(known)}. "
                            "Nothing was run.")
        env, service = self.chaos_target(target)
        call = self.service.plan_chaos(fault, env, service)
        base = dict(tool="run_chaos_experiment", target=service, env=env, action=fault,
                    backend=self.service.name)
        binding = {"kind": "run_chaos_experiment", "fault": fault, "env": env,
                   "service": service, "call": call.model_dump()}
        summary = f"chaos experiment {fault} on {service} in {env}"
        outcome = self._always_approved_run(
            base, binding, summary, call,
            lambda: self.service.run_chaos_experiment(fault, env, service),
        )
        if isinstance(outcome, ActionResult):
            return outcome
        request_id, detail = outcome
        return ActionResult(status="executed", planned_call=call, detail=str(detail),
                            request_id=request_id, **base)

    def run_regression_tests(self, service: str | None) -> ActionResult:
        self.check_kill_switch()
        tests = [t for t in self.service.list_regression_tests()
                 if service is None or t.service == service]
        if not tests:
            raise ToolError(f"No regression tests for {service or 'any service'}. "
                            "See list_regression_tests.")
        for t in tests:
            self.chaos_target(f"{t.env}/{t.service}")
        ids = sorted(t.test_id for t in tests)
        call = CallPreview(service="chaos-pilot", operation="RunRegressionTests",
                           params={"test_ids": ids})
        base = dict(tool="run_regression_tests", target=service or "*",
                    env=",".join(sorted({t.env for t in tests})), action="run_regression_tests",
                    backend=self.service.name)
        binding = {"kind": "run_regression_tests", "service": service or "*", "test_ids": ids}
        summary = f"regression tests {', '.join(ids)}"
        outcome = self._always_approved_run(
            base, binding, summary, call,
            lambda: self.service.run_regression_tests(tests),
        )
        if isinstance(outcome, ActionResult):
            return outcome
        request_id, results = outcome
        passed = sum(c.passed for c in results)
        return ActionResult(status="executed", planned_call=call, results=results,
                            request_id=request_id,
                            detail=f"{passed}/{len(results)} regression tests passed", **base)
