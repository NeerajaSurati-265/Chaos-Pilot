"""fix_planner: one allow-listed action grounded in fresh evidence, or an escalation."""
import json
from datetime import timedelta

import pytest

from chaos_pilot.agent.findings import Findings
from chaos_pilot.agent.fix_planner import Escalation, FixProposal, plan_fix
from tests.agent.conftest import END, SERVICES, findings_input
from tests.evidence.data import ALB_SG, TASKS_SG, service_record, services_response, td_arn


def _findings(**overrides) -> Findings:
    return Findings(**findings_input(**overrides))


def _plan(findings, scope, aws, audit, **kw):
    return plan_fix(findings, scope, aws=aws, audit=audit, scale_max_increase=kw.get("inc", 2),
                    scale_max_desired=kw.get("max", 6), min_confidence=0.6)


def _deployment(rev, status, rollout, minutes_ago):
    return {"id": f"ecs-svc/{rev}", "status": status, "taskDefinition": td_arn("payments-api", rev),
            "desiredCount": 2, "runningCount": 0 if status == "PRIMARY" else 2, "pendingCount": 0,
            "failedTasks": 3 if status == "PRIMARY" else 0,
            "createdAt": END - timedelta(minutes=minutes_ago), "updatedAt": END,
            "rolloutState": rollout, "rolloutStateReason": "r"}


def _deployments_stubs(stubs, deployments, current=8):
    stubs.add("ecs", "describe_services", services_response(
        service_record("payments-api", rev=current, deployments=deployments)))
    stubs.add("ecs", "list_task_definitions", {"taskDefinitionArns": [td_arn("payments-api", current)]})


# ---- refusals before any read ----------------------------------------------------------------

@pytest.mark.parametrize("overrides, reason", [
    ({"no_fault_found": True}, "No fault"),
    ({"escalate_to_human": True}, "human"),
    ({"confidence": 0.4}, "below"),
    ({"affected_components": ["payments-api", "cart-api"]}, "More than one service"),
    ({"suggested_fix": {"action": "scale_service_up", "service": "billing-api", "reason": "r"}},
     "not a service in scope"),
    ({"suggested_fix": {"action": "scale_service_up", "service": "cart-api", "reason": "r"}},
     "not the affected one"),
    ({"suggested_fix": {"action": "escalate_to_human", "service": "payments-api", "reason": "r"}},
     "suggested a human"),
    ({"affected_components": ["the database"]}, "No affected service"),
])
def test_refused_without_reading(scope, aws, audit, stubs, overrides, reason):
    plan = _plan(_findings(**overrides), scope, aws, audit)
    assert isinstance(plan, Escalation) and reason in plan.reason
    assert stubs.created == []


def test_no_action_fits(scope, aws, audit, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("payments-api")))
    stubs.add("ec2", "describe_security_groups", {"SecurityGroups": []})
    stubs.add("ecs", "describe_services", services_response(*[service_record(s) for s in SERVICES]))
    stubs.add("cloudtrail", "lookup_events", {"Events": []})
    plan = _plan(_findings(), scope, aws, audit)
    assert isinstance(plan, Escalation) and "No allow-listed action" in plan.reason


# ---- rollback --------------------------------------------------------------------------------

def test_rollback_to_latest_steady_revision(scope, aws, audit, stubs):
    _deployments_stubs(stubs, [_deployment(8, "PRIMARY", "IN_PROGRESS", 20),
                               _deployment(7, "ACTIVE", "COMPLETED", 300)])
    plan = _plan(_findings(triggering_change={"type": "deployment", "ref": "rev 8"}),
                 scope, aws, audit)
    assert isinstance(plan, FixProposal) and plan.action == "rollback_to_previous_revision"
    assert plan.params == {"task_definition": "shopease-staging-payments-api:7",
                           "from_task_definition": "shopease-staging-payments-api:8"}
    assert plan.call.model_dump() == {"service": "ecs", "operation": "UpdateService", "params": {
        "cluster": "shopease-staging", "service": "payments-api",
        "taskDefinition": "shopease-staging-payments-api:7"}}
    assert "shopease-staging-payments-api:8" in plan.undo_plan
    assert plan.grounding == ["get_recent_deployments"]


def test_rollback_refused_without_a_revision_that_reached_steady_state(scope, aws, audit, stubs):
    _deployments_stubs(stubs, [_deployment(8, "PRIMARY", "IN_PROGRESS", 20),
                               _deployment(7, "ACTIVE", "FAILED", 300)])
    plan = _plan(_findings(suggested_fix={"action": "rollback_to_previous_revision",
                                          "service": "payments-api", "reason": "bad deploy"}),
                 scope, aws, audit)
    assert isinstance(plan, Escalation) and "steady state" in plan.reason


def test_grounding_read_failure_escalates(scope, aws, audit, stubs):
    stubs.error("ecs", "describe_services", "AccessDeniedException", "no")
    plan = _plan(_findings(triggering_change={"type": "deployment", "ref": None}), scope, aws, audit)
    assert isinstance(plan, Escalation) and "AccessDenied" in plan.reason


# ---- restore security group rule ---------------------------------------------------------------

def _sg_rules(stubs, ingress):
    stubs.add("ecs", "describe_services", services_response(service_record("payments-api")))
    stubs.add("ec2", "describe_security_groups", {"SecurityGroups": [{
        "GroupId": TASKS_SG, "GroupName": "tasks", "OwnerId": "123456789012", "VpcId": "vpc-1",
        "Description": "d", "IpPermissions": ingress, "IpPermissionsEgress": []}]})


def _revoke(stubs, group=TASKS_SG, source=ALB_SG, port=8000):
    stubs.add("ecs", "describe_services", services_response(*[service_record(s) for s in SERVICES]))
    detail = {"eventName": "RevokeSecurityGroupIngress", "requestParameters": {
        "groupId": group, "ipPermissions": {"items": [{
            "ipProtocol": "tcp", "fromPort": port, "toPort": port,
            "groups": {"items": [{"groupId": source}]}}]}},
        "userIdentity": {"arn": "arn:aws:iam::123456789012:user/dev"}}
    stubs.add("cloudtrail", "lookup_events", {"Events": [{
        "EventId": "e1", "EventName": "RevokeSecurityGroupIngress",
        "EventTime": END - timedelta(minutes=15), "EventSource": "ec2.amazonaws.com",
        "Username": "dev", "Resources": [], "CloudTrailEvent": json.dumps(detail)}]})


def test_restore_rule_found_in_cloudtrail(scope, aws, audit, stubs):
    _sg_rules(stubs, [])
    _revoke(stubs)
    plan = _plan(_findings(triggering_change={"type": "infra", "ref": None}), scope, aws, audit)
    assert isinstance(plan, FixProposal) and plan.action == "restore_security_group_rule"
    assert plan.params == {"security_group_id": TASKS_SG, "source_security_group_id": ALB_SG,
                           "port": 8000}
    assert plan.call.operation == "AuthorizeSecurityGroupIngress"
    assert "Revoke tcp/8000" in plan.undo_plan


def test_restore_refused_when_rule_is_back(scope, aws, audit, stubs):
    back = [{"IpProtocol": "tcp", "FromPort": 8000, "ToPort": 8000,
             "UserIdGroupPairs": [{"GroupId": ALB_SG}], "IpRanges": [], "Ipv6Ranges": [],
             "PrefixListIds": []}]
    _sg_rules(stubs, back)
    _revoke(stubs)
    plan = _plan(_findings(suggested_fix={"action": "restore_security_group_rule",
                                          "service": "payments-api", "reason": "rule gone"}),
                 scope, aws, audit)
    assert isinstance(plan, Escalation) and "present again" in plan.reason


def test_restore_refused_for_a_group_of_another_service(scope, aws, audit, stubs):
    _sg_rules(stubs, [])
    _revoke(stubs, group="sg-0other00000000001")
    plan = _plan(_findings(suggested_fix={"action": "restore_security_group_rule",
                                          "service": "payments-api", "reason": "r"}),
                 scope, aws, audit)
    assert isinstance(plan, Escalation) and "exactly one removed" in plan.reason


# ---- force new deployment and scale ------------------------------------------------------------

def test_force_new_deployment(scope, aws, audit, stubs):
    stubs.add("ecs", "describe_services", services_response(*[service_record(s) for s in SERVICES]))
    plan = _plan(_findings(suggested_fix={"action": "force_new_deployment",
                                          "service": "payments-api", "reason": "stuck tasks"}),
                 scope, aws, audit)
    assert isinstance(plan, FixProposal) and plan.params == {}
    assert plan.call.params == {"cluster": "shopease-staging", "service": "payments-api",
                                "forceNewDeployment": True}


def test_scale_up_within_limits(scope, aws, audit, stubs):
    stubs.add("ecs", "describe_services", services_response(
        *[service_record(s, desired=3) for s in SERVICES]))
    plan = _plan(_findings(suggested_fix={"action": "scale_service_up",
                                          "service": "payments-api", "reason": "load"}),
                 scope, aws, audit)
    assert isinstance(plan, FixProposal)
    assert plan.params == {"current_desired": 3, "increase": 1}
    assert plan.undo_plan == "Scale payments-api back to 3 desired tasks."


def test_scale_beyond_policy_limit_refused(scope, aws, audit, stubs):
    stubs.add("ecs", "describe_services", services_response(
        *[service_record(s, desired=6) for s in SERVICES]))
    plan = _plan(_findings(suggested_fix={"action": "scale_service_up",
                                          "service": "payments-api", "reason": "load"}),
                 scope, aws, audit, max=6)
    assert isinstance(plan, Escalation) and "exceeds the policy limit of 6" in plan.reason
