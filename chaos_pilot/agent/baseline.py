"""Rule-based fallback for when the LLM cannot be used. It takes no label or fault data, only
the scope, and reads the same evidence tools within the remaining tool budget.

It looks for: services running fewer tasks than desired, stopped tasks, deployments that did
not reach a steady state, unhealthy targets and recent write changes. It reports facts with
low confidence and always asks a human to take over: it never suggests a fix.
"""
from typing import Callable

from chaos_pilot.agent.findings import EvidenceItem, SubmittedFindings, TriggeringChange

MAX_CONFIDENCE = 0.5


def investigate(call: Callable, scope, remaining: Callable[[], int]) -> SubmittedFindings:
    evidence: list[EvidenceItem] = []
    causes: list[str] = []
    change = TriggeringChange()
    affected: list[str] = []

    def read(name: str, args: dict | None = None):
        if remaining() <= 0:
            return None, None
        entry, result = call(name, args or {})
        if entry.error_code:
            return entry, None
        return entry, result

    entry, result = read("list_services")
    degraded = []
    if result:
        for item in result.get("items", []):
            running, desired = item.get("running"), item.get("desired")
            if isinstance(running, int) and isinstance(desired, int) and running < desired:
                degraded.append(item["service"])
                evidence.append(EvidenceItem(
                    tool=entry.tool, call_id=entry.call_id,
                    fact=f"{item['service']} runs {running} of {desired} desired tasks"))
    service = degraded[0] if degraded else None

    if service:
        affected.append(service)
        entry, result = read("get_recent_deployments", {"service": service})
        if result:
            for dep in result.get("items", []):
                if dep.get("status") == "PRIMARY" and not dep.get("reached_steady_state"):
                    change = TriggeringChange(type="deployment", ref=dep.get("task_definition"))
                    causes.append(f"the latest deployment ({dep.get('task_definition')}) has not "
                                  "reached a steady state")
                    evidence.append(EvidenceItem(
                        tool=entry.tool, call_id=entry.call_id,
                        fact=f"deployment {dep.get('id')} with {dep.get('task_definition')} is "
                             f"{dep.get('rollout_state')} and has not reached a steady state "
                             f"({dep.get('failed_tasks')} failed tasks)"))
        entry, result = read("get_stopped_tasks", {"service": service})
        if result and result.get("items"):
            first = result["items"][0]
            exits = sorted({str(c.get("exit_code")) for t in result["items"]
                            for c in t.get("containers", []) if c.get("exit_code") is not None})
            causes.append("tasks keep stopping")
            evidence.append(EvidenceItem(
                tool=entry.tool, call_id=entry.call_id,
                fact=f"{len(result['items'])} stopped task(s); latest: {first.get('stop_code')} "
                     f"({first.get('stopped_reason')}); exit codes {', '.join(exits) or 'none'}"))
        entry, result = read("get_target_health", {"service": service})
        if result and result.get("items"):
            unhealthy = [t for t in result["items"] if t.get("state") != "healthy"]
            if unhealthy:
                causes.append("load balancer targets are unhealthy")
                evidence.append(EvidenceItem(
                    tool=entry.tool, call_id=entry.call_id,
                    fact=f"{len(unhealthy)} of {len(result['items'])} targets not healthy; "
                         f"first reason: {unhealthy[0].get('reason')}"))

    entry, result = read("get_recent_changes")
    if result and result.get("items"):
        latest = result["items"][0]
        evidence.append(EvidenceItem(
            tool=entry.tool, call_id=entry.call_id,
            fact=f"{len(result['items'])} write change(s) in the window; latest "
                 f"{latest.get('event')} at {latest.get('time')} by {latest.get('who')}"))
        if change.type == "unknown":
            change = TriggeringChange(type="unknown", ref=f"{latest.get('event')} {latest.get('time')}")

    if service and causes:
        root = f"{service}: " + "; ".join(causes)
        confidence = MAX_CONFIDENCE
    elif service:
        root = f"{service} is degraded; cause not determined (insufficient evidence)"
        confidence = 0.3
    else:
        root = "insufficient evidence"
        confidence = 0.2
    return SubmittedFindings(
        summary=f"Rule-based check: {root}",
        root_cause=root,
        affected_components=affected,
        started_at=None,
        triggering_change=change,
        evidence=evidence,
        ruled_out=[],
        confidence=confidence,
        no_fault_found=False,
        customer_impact=None,
        escalate_to_human=True,
        suggested_fix=None,
    )
