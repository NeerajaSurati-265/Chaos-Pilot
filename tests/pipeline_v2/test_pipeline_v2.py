"""Pipeline v2 (M5): stages, approval waiting, failure paths, persistence and blindness."""
import inspect

import pytest

from chaos_pilot.core.pipeline_v2 import PipelineError, fix_binding_for
from chaos_pilot.incidents.store import JsonIncidentStore
from tests.agent.conftest import ScriptedLLM, response, submit, tool_use
from tests.pipeline_v2.conftest import SCALE_HINT, stub_list_services

PROBLEM = "Payments keep failing since 10 AM, customers see an error at checkout."


def _events(h, stage=None):
    out = [r for r in h.safety.audit.read() if r["event_type"] == "incident_stage"]
    return [r for r in out if stage is None or r["payload"]["stage"] == stage]


def test_end_to_end_with_scripted_agent_and_approval(make_pipeline, stubs):
    llm = ScriptedLLM([
        response(tool_use("list_services", {}, id="t1")),
        submit(suggested_fix=SCALE_HINT),
    ])
    h = make_pipeline(llm=llm)
    stub_list_services(stubs, times=2)  # the agent's read, then the planner's grounding read
    incident = h.pipeline.open(PROBLEM, ["payments-api"], "staging")
    incident = h.pipeline.investigate(incident.id)
    assert incident.state == "AWAITING_APPROVAL"
    assert incident.fix_proposal["action"] == "scale_service_up"
    assert incident.fix_proposal["params"] == {"current_desired": 2, "increase": 1}
    assert incident.policy["decision"] == "HUMAN_APPROVAL"
    assert incident.rehearsal["status"] == "not_run"
    assert incident.findings["usage"]["requests"] == 2
    assert [t["tool"] for t in incident.tool_trace] == ["list_services"]
    assert h.ecs.updates == []

    pending = h.approvals.list()
    assert [p["request_id"] for p in pending] == [incident.approval_request_id]
    h.approvals.approve(incident.approval_request_id, "dashboard:owner")
    done = h.pipeline.wait_for_approval(incident.id)

    assert done.state == "RESOLVED"
    assert h.ecs.updates == [{"cluster": "shopease-staging", "service": "payments-api",
                              "desiredCount": 3}]
    assert done.remediation_result["status"] == "SUCCEEDED"
    assert done.verification[0]["passed"] is True
    assert "## Cost" in done.postmortem and "2 request(s)" in done.postmortem
    assert [n.state for n in h.notifier.sent] == ["RESOLVED"]
    assert h.approvals.status_for(fix_binding_for(done))["status"] == "used"
    states = [e["state"] for e in done.timeline]
    assert states == ["PENDING", "INVESTIGATING", "POLICY_DECIDED", "REHEARSING",
                      "AWAITING_APPROVAL", "REMEDIATING", "VERIFYING", "RESOLVED"]
    stages = [e["payload"]["stage"] for e in _events(h)]
    assert stages[:3] == ["opened", "investigating", "fix_planned"]
    assert stages[-2:] == ["verified", "postmortem"]
    executed = [r for r in h.safety.audit.read() if r["event_type"] == "action_executed"]
    assert executed[0]["payload"]["call"]["params"]["desiredCount"] == 3
    assert h.safety.audit.verify() == len(h.safety.audit.read())


def test_run_waits_until_a_human_approves(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    incident = h.pipeline.open(PROBLEM, env="staging")
    h.on_sleep += [lambda: None, lambda: h.approvals.approve(
        h.store.get(incident.id).approval_request_id, "owner")]
    done = h.pipeline.run(incident.id)
    assert done.state == "RESOLVED" and sum(h.sleeps) == 5 and len(h.ecs.updates) == 1


def test_rejected_request_ends_the_incident(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    incident = h.pipeline.open(PROBLEM, env="staging")
    h.on_sleep.append(lambda: h.approvals.reject(
        h.store.get(incident.id).approval_request_id, "owner"))
    done = h.pipeline.run(incident.id)
    assert done.state == "REJECTED" and h.ecs.updates == []
    assert "rejected by owner" in done.timeline[-1]["note"]
    assert done.postmortem


def test_expired_request_fails_the_incident(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    incident = h.pipeline.open(PROBLEM, env="staging")
    h.on_sleep.append(lambda: h.approval_clock.advance(minutes=16))
    done = h.pipeline.run(incident.id)
    assert done.state == "FAILED" and "expired" in done.failure_reason
    assert h.ecs.updates == []


def test_kill_switch_from_another_process_aborts_the_wait(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    incident = h.pipeline.open(PROBLEM, env="staging")
    h.on_sleep.append(lambda: h.other_kill_switch().engage("owner pressed stop"))
    done = h.pipeline.run(incident.id)
    assert done.state == "ABORTED" and "owner pressed stop" in done.abort_reason
    assert h.ecs.updates == []
    # Even an approval given afterwards cannot run it any more.
    h.other_kill_switch().release()
    h.approvals.approve(done.approval_request_id, "owner")
    with pytest.raises(PipelineError):
        h.pipeline.execute(incident.id, approval_request_id=done.approval_request_id)
    assert h.ecs.updates == []


def test_kill_switch_engaged_before_investigation(make_pipeline):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    incident = h.pipeline.open(PROBLEM, env="staging")
    h.other_kill_switch().engage("stop")
    done = h.pipeline.investigate(incident.id)
    assert done.state == "ABORTED" and h.agent_calls == []


def test_policy_deny_runs_nothing(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    for i in range(3):  # blast radius used up
        h.safety.history.record_executed(f"inc-x{i}", "cart-api", "force_new_deployment")
    incident = h.pipeline.open(PROBLEM, env="staging")
    done = h.pipeline.run(incident.id)
    assert done.state == "REJECTED" and done.policy["decision"] == "DENY"
    assert h.ecs.updates == [] and h.approvals.list() == []


def test_policy_recheck_after_approval_denies(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    incident = h.pipeline.investigate(h.pipeline.open(PROBLEM, env="staging").id)
    h.approvals.approve(incident.approval_request_id, "owner")
    for i in range(3):
        h.safety.history.record_executed(f"inc-x{i}", "cart-api", "force_new_deployment")
    done = h.pipeline.wait_for_approval(incident.id)
    assert done.state == "REJECTED" and h.ecs.updates == []


def test_verification_failure_fails_the_incident(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT, verified=False)
    stub_list_services(stubs)
    incident = h.pipeline.investigate(h.pipeline.open(PROBLEM, env="staging").id)
    h.approvals.approve(incident.approval_request_id, "owner")
    done = h.pipeline.wait_for_approval(incident.id)
    assert done.state == "FAILED" and "Recovery checks" in done.failure_reason
    assert len(h.ecs.updates) == 1 and done.human_intervention is True
    assert done.verification[0]["passed"] is False


def test_stale_desired_count_fails_remediation(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT, desired=4)  # live count moved since the plan
    stub_list_services(stubs, desired=2)
    incident = h.pipeline.investigate(h.pipeline.open(PROBLEM, env="staging").id)
    h.approvals.approve(incident.approval_request_id, "owner")
    done = h.pipeline.wait_for_approval(incident.id)
    assert done.state == "FAILED" and "desired count is now 4" in done.failure_reason
    assert h.ecs.updates == []
    result = [r for r in h.safety.audit.read() if r["event_type"] == "action_result"]
    assert result[0]["payload"]["succeeded"] is False


def test_planner_escalation_ends_escalated(make_pipeline):
    h = make_pipeline(no_fault_found=True)
    done = h.pipeline.run(h.pipeline.open(PROBLEM, env="staging").id)
    assert done.state == "ESCALATED" and "No fault" in done.escalation
    assert done.fix_proposal is None and "No fix proposed" in done.postmortem
    assert h.notifier.sent[0].needs_human_attention is True


def test_investigation_crash_fails_with_reason(make_pipeline):
    h = make_pipeline(crash=True)
    done = h.pipeline.run(h.pipeline.open(PROBLEM, env="staging").id)
    assert done.state == "FAILED" and "agent exploded" in done.failure_reason


def test_auto_policy_executes_without_approval(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT,
                      rules=[{"action": "scale_service_up", "env": "staging", "decision": "AUTO"}])
    stub_list_services(stubs)
    done = h.pipeline.run(h.pipeline.open(PROBLEM, env="staging").id)
    assert done.state == "RESOLVED" and done.policy["decision"] == "AUTO"
    assert h.approvals.list(include_closed=True) == [] and len(h.ecs.updates) == 1


def test_dry_run_records_the_call_and_runs_nothing(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT, dry_run=True)
    stub_list_services(stubs)
    done = h.pipeline.run(h.pipeline.open(PROBLEM, env="staging").id)
    assert done.state == "ESCALATED" and "Dry-run" in done.timeline[-1]["note"]
    assert h.ecs.updates == []
    assert any(r["event_type"] == "action_dry_run" for r in h.safety.audit.read())


def test_an_approval_executes_once_even_with_two_callers(make_pipeline, stubs):
    h = make_pipeline(suggested_fix=SCALE_HINT)
    stub_list_services(stubs)
    incident = h.pipeline.investigate(h.pipeline.open(PROBLEM, env="staging").id)
    h.approvals.approve(incident.approval_request_id, "owner")
    rid = h.approvals.consume_approved(fix_binding_for(incident))
    assert h.approvals.consume_approved(fix_binding_for(incident)) is None
    h.pipeline.execute(incident.id, approval_request_id=rid)
    with pytest.raises(PipelineError):
        h.pipeline.execute(incident.id, approval_request_id=rid)
    assert len(h.ecs.updates) == 1
    # The dashboard's waiting loop sees it was handled elsewhere and does nothing.
    assert h.pipeline.wait_for_approval(incident.id).state == "RESOLVED"


def test_rollback_and_restore_contexts(make_pipeline):
    h = make_pipeline()
    p = h.pipeline
    rollback = p._context({"action": "rollback_to_previous_revision", "cluster": "c",
                           "service": "s", "params": {"task_definition": "s:7"}})
    assert rollback.known_good_task_definition == "s:7" and rollback.known_good_was_healthy
    restore = p._context({"action": "restore_security_group_rule", "cluster": "c",
                          "service": "s", "params": {"security_group_id": "sg-1",
                                                     "source_security_group_id": "sg-2",
                                                     "port": 8000}})
    assert restore.port == 8000 and restore.known_good_rule_captured


@pytest.mark.parametrize("args, message", [
    (("", None, "staging"), "Describe the problem"),
    ((PROBLEM, ["billing-api"], "staging"), "Not a service of staging"),
    ((PROBLEM, None, "qa"), "Unknown environment"),
])
def test_open_validates_input(make_pipeline, args, message):
    h = make_pipeline()
    with pytest.raises(PipelineError, match=message):
        h.pipeline.open(*args)


def test_open_redacts_the_problem(make_pipeline):
    h = make_pipeline()
    incident = h.pipeline.open("checkout fails, db password=hunter2secret", env="staging")
    assert "hunter2secret" not in h.store.get(incident.id).problem_description


def test_incidents_survive_a_restart_and_are_shared(make_pipeline, tmp_path):
    h = make_pipeline(no_fault_found=True)
    incident = h.pipeline.run(h.pipeline.open(PROBLEM, env="staging").id)
    other = JsonIncidentStore(tmp_path / "data")  # another process / after a restart
    again = other.get(incident.id)
    assert again.to_dict() == incident.to_dict()
    assert [i.id for i in other.list()] == [incident.id]
    assert other.get("inc-zzzzzzzz") is None and other.get("../etc/passwd") is None


def test_agent_gets_only_problem_and_scope(make_pipeline):
    h = make_pipeline(no_fault_found=True)
    incident = h.pipeline.open(PROBLEM, ["payments-api"], "staging")
    h.store.update(incident.id, lambda i: setattr(i, "injection_id", "inj-secret-123"))
    h.pipeline.run(incident.id)
    (args, kwargs), = h.agent_calls
    assert kwargs == {} and len(args) == 2
    problem, scope = args
    assert problem.startswith(PROBLEM) and "payments-api" in problem
    assert "inj-secret-123" not in problem + repr(scope)
    assert type(scope).__name__ == "Scope"


def test_pipeline_source_has_no_hidden_inputs():
    import chaos_pilot.core.pipeline_v2 as module
    source = inspect.getsource(module)
    assert "injection_id" not in source
