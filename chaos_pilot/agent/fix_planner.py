"""Findings -> at most one allow-listed action, or an escalation. Deterministic.

The model's suggested_fix is only a hint for which action to consider. Every parameter comes
from fresh read-only evidence (evidence.registry.run_tool), never from model text:

  rollback_to_previous_revision  target = the newest earlier revision whose deployment reached
                                 a steady state (get_recent_deployments). None -> escalate
                                 (rule 17: never roll back to a revision never seen healthy).
  restore_security_group_rule    a RevokeSecurityGroupIngress in get_recent_changes on one of
                                 the service's security groups, naming exactly one tcp port and
                                 one source group, and not present again already.
  force_new_deployment           the service exists and is ACTIVE.
  scale_service_up               current desired count from list_services, +1, within the
                                 policy's scale limits.

Refused up front: no fault found, the investigation asked for a human, confidence below the
floor, a service outside the scope, or more than one affected service (one per incident).
Policy v2 decides afterwards; this module never authorizes anything.
"""
import json
from typing import Any, Callable

from pydantic import BaseModel

from chaos_pilot.agent.findings import (
    ESCALATE,
    FORCE_NEW_DEPLOYMENT,
    RESTORE_SG_RULE,
    ROLLBACK,
    SCALE_UP,
    Findings,
)
from chaos_pilot.evidence.tools import run_tool

SCALE_STEP = 1


class PlannedCall(BaseModel):
    service: str
    operation: str
    params: dict[str, Any] = {}


class FixProposal(BaseModel):
    action: str
    service: str
    env: str
    cluster: str
    region: str
    params: dict[str, Any] = {}
    rationale: str
    undo_plan: str
    confidence: float
    root_cause: str
    call: PlannedCall
    grounding: list[str] = []  # the evidence reads the parameters came from


class Escalation(BaseModel):
    action: str = ESCALATE
    reason: str


class _Ungrounded(Exception):
    pass


class _Reader:
    def __init__(self, scope, aws, audit):
        self.scope, self.aws, self.audit = scope, aws, audit
        self.reads: list[str] = []
        self._cache: dict[str, dict] = {}

    def __call__(self, name: str, args: dict | None = None) -> dict:
        """One read per (tool, args) per plan, so every check sees the same snapshot."""
        key = json.dumps([name, args or {}], sort_keys=True)
        if key in self._cache:
            return self._cache[key]
        result = run_tool(name, args or {}, self.scope, aws=self.aws, audit=self.audit)
        self.reads.append(name)
        error = result.get("error")
        if error:
            raise _Ungrounded(f"{name} failed ({error.get('code')}): {error.get('message')}")
        self._cache[key] = result
        return result


def plan_fix(
    findings: Findings,
    scope,
    *,
    aws,
    audit,
    scale_max_increase: int,
    scale_max_desired: int,
    min_confidence: float = 0.6,
) -> FixProposal | Escalation:
    if findings.no_fault_found:
        return Escalation(reason="No fault was found, so there is nothing to fix")
    if findings.escalate_to_human:
        return Escalation(reason="The investigation asked for a human to take over"
                                 + (f": {findings.notes[-1]}" if findings.notes else ""))
    if findings.confidence < min_confidence:
        return Escalation(reason=f"Confidence {findings.confidence:.2f} is below the "
                                 f"{min_confidence:.2f} needed to propose a fix")
    suggested = findings.suggested_fix
    if suggested is not None and suggested.action == ESCALATE:
        return Escalation(reason=f"The investigation suggested a human: {suggested.reason}")

    affected = sorted({c for c in findings.affected_components if c in scope.services})
    if len(affected) > 1:
        return Escalation(reason=f"More than one service is affected ({', '.join(affected)}); "
                                 "one service per incident")
    if suggested is not None:
        service = suggested.service
        if service not in scope.services:
            return Escalation(reason=f"'{service}' is not a service in scope")
        if affected and service not in affected:
            return Escalation(reason=f"The suggested service {service} is not the affected one "
                                     f"({affected[0]})")
    elif affected:
        service = affected[0]
    else:
        return Escalation(reason="No affected service in scope was identified")

    read = _Reader(scope, aws, audit)
    try:
        if suggested is not None:
            action = suggested.action
        elif findings.triggering_change.type == "deployment":
            action = ROLLBACK
        elif _revoked_rule(read, service):
            action = RESTORE_SG_RULE
        else:
            return Escalation(reason="No allow-listed action fits these findings")
        planner = PLANNERS[action]
        return planner(read, scope, service, findings,
                       scale_max_increase=scale_max_increase, scale_max_desired=scale_max_desired)
    except _Ungrounded as exc:
        return Escalation(reason=f"Could not confirm the fix from evidence: {exc}")


def _proposal(read: _Reader, scope, service, findings, action, params, rationale, undo,
              call: PlannedCall) -> FixProposal:
    return FixProposal(
        action=action, service=service, env=scope.env, cluster=scope.cluster,
        region=scope.region, params=params, rationale=rationale, undo_plan=undo,
        confidence=findings.confidence, root_cause=findings.root_cause, call=call,
        grounding=list(read.reads),
    )


def _rollback(read, scope, service, findings, **_) -> FixProposal | Escalation:
    result = read("get_recent_deployments", {"service": service})
    current = (result.get("data") or {}).get("current_task_definition")
    healthy = [d for d in result.get("items", [])
               if d.get("reached_steady_state") and d.get("task_definition")
               and d["task_definition"] != current]
    if not current or not healthy:
        return Escalation(reason=f"No earlier revision of {service} is shown to have reached a "
                                 "steady state, so a rollback target cannot be trusted")
    target = max(healthy, key=lambda d: d.get("created_at") or "")["task_definition"]
    return _proposal(
        read, scope, service, findings, ROLLBACK,
        {"task_definition": target, "from_task_definition": current},
        f"Roll {service} back from {current} to {target}, the latest revision that reached a "
        "steady state.",
        f"Roll forward again to {current} (UpdateService taskDefinition={current}).",
        PlannedCall(service="ecs", operation="UpdateService",
                    params={"cluster": scope.cluster, "service": service,
                            "taskDefinition": target}),
    )


def _revoked_rule(read, service) -> dict | None:
    """The one removed ingress rule on the service's security groups, if evidence shows it."""
    groups = set((read("describe_security_group_rules", {"service": service}).get("data") or {})
                 .get("security_groups", []))
    found = []
    for item in read("get_recent_changes").get("items", []):
        request = item.get("request") or {}
        if item.get("event") != "RevokeSecurityGroupIngress" or item.get("error_code"):
            continue
        if request.get("groupId") not in groups:
            continue
        for perm in (request.get("ipPermissions") or {}).get("items", []):
            sources = (perm.get("groups") or {}).get("items", [])
            port = perm.get("fromPort")
            if (perm.get("ipProtocol") == "tcp" and isinstance(port, int)
                    and perm.get("toPort") == port and len(sources) == 1
                    and sources[0].get("groupId")):
                found.append({"security_group_id": request["groupId"],
                              "source_security_group_id": sources[0]["groupId"], "port": port,
                              "removed_at": item.get("time"), "by": item.get("who")})
    unique = {(f["security_group_id"], f["source_security_group_id"], f["port"]): f for f in found}
    return next(iter(unique.values())) if len(unique) == 1 else None


def _restore(read, scope, service, findings, **_) -> FixProposal | Escalation:
    rule = _revoked_rule(read, service)
    if rule is None:
        return Escalation(reason="Evidence does not show exactly one removed tcp ingress rule from "
                                 f"a security group on {service}'s security groups")
    current = read("describe_security_group_rules", {"service": service})
    for item in current.get("items", []):
        if (item.get("direction") == "inbound" and item.get("from_port") == rule["port"]
                and rule["source_security_group_id"] in (item.get("security_groups") or [])):
            return Escalation(reason="The removed rule is present again; nothing to restore")
    params = {k: rule[k] for k in ("security_group_id", "source_security_group_id", "port")}
    return _proposal(
        read, scope, service, findings, RESTORE_SG_RULE, params,
        f"Re-add tcp/{rule['port']} from {rule['source_security_group_id']} on "
        f"{rule['security_group_id']}, removed at {rule['removed_at']}.",
        f"Revoke tcp/{rule['port']} from {rule['source_security_group_id']} on "
        f"{rule['security_group_id']} again.",
        PlannedCall(service="ec2", operation="AuthorizeSecurityGroupIngress", params={
            "GroupId": rule["security_group_id"],
            "IpPermissions": [{"IpProtocol": "tcp", "FromPort": rule["port"],
                               "ToPort": rule["port"],
                               "UserIdGroupPairs": [{"GroupId": rule["source_security_group_id"]}]}],
        }),
    )


def _service_record(read, service) -> dict:
    for item in read("list_services").get("items", []):
        if item.get("service") == service:
            return item
    raise _Ungrounded(f"{service} was not found in the cluster")


def _force_new(read, scope, service, findings, **_) -> FixProposal | Escalation:
    record = _service_record(read, service)
    if record.get("status") != "ACTIVE":
        return Escalation(reason=f"{service} is {record.get('status')}, not ACTIVE")
    return _proposal(
        read, scope, service, findings, FORCE_NEW_DEPLOYMENT, {},
        f"Replace the running tasks of {service} with new ones on the same task definition "
        f"({record.get('task_definition')}).",
        "Nothing to revert: the task definition and settings stay the same.",
        PlannedCall(service="ecs", operation="UpdateService",
                    params={"cluster": scope.cluster, "service": service,
                            "forceNewDeployment": True}),
    )


def _scale(read, scope, service, findings, *, scale_max_increase, scale_max_desired, **_):
    record = _service_record(read, service)
    current = record.get("desired")
    if not isinstance(current, int):
        return Escalation(reason=f"Desired count of {service} is unknown")
    increase = SCALE_STEP
    if increase > scale_max_increase or current + increase > scale_max_desired:
        return Escalation(reason=f"Scaling {service} from {current} to {current + increase} "
                                 f"tasks exceeds the policy limit of {scale_max_desired}")
    return _proposal(
        read, scope, service, findings, SCALE_UP,
        {"current_desired": current, "increase": increase},
        f"Scale {service} from {current} to {current + increase} desired tasks.",
        f"Scale {service} back to {current} desired tasks.",
        PlannedCall(service="ecs", operation="UpdateService",
                    params={"cluster": scope.cluster, "service": service,
                            "desiredCount": current + increase}),
    )


PLANNERS: dict[str, Callable] = {
    ROLLBACK: _rollback,
    RESTORE_SG_RULE: _restore,
    FORCE_NEW_DEPLOYMENT: _force_new,
    SCALE_UP: _scale,
}
