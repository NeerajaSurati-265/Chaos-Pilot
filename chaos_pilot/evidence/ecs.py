"""ECS evidence: services, service events, stopped tasks, deployments, task definitions."""
from chaos_pilot.evidence.common import (
    describe_service,
    describe_services,
    family_revision,
    iso,
    service_container,
    tail,
    task_definition,
)
from chaos_pilot.evidence.errors import EvidenceError
from chaos_pilot.evidence.registry import Output, evidence_tool

SERVICE = {"type": "string", "description": "Service name, one of the services in scope."}

STEADY_STATE = "has reached a steady state"


@evidence_tool(
    "list_services",
    "List the ECS services in scope with their running, desired and pending task counts, "
    "current task definition, launch type and status.",
    max_items=50,
)
def list_services(aws, scope) -> Output:
    records = describe_services(aws, scope, scope.services)
    found = {r["serviceName"] for r in records}
    items = [{
        "service": r["serviceName"],
        "status": r.get("status"),
        "running": r.get("runningCount"),
        "desired": r.get("desiredCount"),
        "pending": r.get("pendingCount"),
        "task_definition": tail(r.get("taskDefinition")),
        "launch_type": r.get("launchType") or ",".join(
            c.get("capacityProvider", "") for c in r.get("capacityProviderStrategy", [])),
        "deployments": len(r.get("deployments", [])),
    } for r in records]
    notes = []
    missing = [s for s in scope.services if s not in found]
    if missing:
        notes.append(f"configured but not found in {scope.cluster}: {', '.join(missing)}")
    return Output(items=items, notes=notes)


@evidence_tool(
    "get_service_events",
    "Recent ECS service event messages for one service (scheduler, deployment and health "
    "check messages), newest first.",
    {"service": SERVICE,
     "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20,
               "description": "How many events (1-50)."}},
    required=("service",), max_items=50,
)
def get_service_events(aws, scope, service: str, limit: int) -> Output:
    record = describe_service(aws, scope, service)
    events = sorted(record.get("events", []), key=lambda e: iso(e.get("createdAt")) or "",
                    reverse=True)
    items = [{"time": iso(e.get("createdAt")), "message": e.get("message")}
             for e in events[:limit]]
    return Output(items=items)


@evidence_tool(
    "get_stopped_tasks",
    "Recently stopped ECS tasks for one service: stop code, stopped reason, container exit "
    "codes and reasons, task definition and times. ECS keeps stopped tasks for about an hour.",
    {"service": SERVICE,
     "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10,
               "description": "How many tasks (1-20)."}},
    required=("service",), max_items=20,
)
def get_stopped_tasks(aws, scope, service: str, limit: int) -> Output:
    scope.require_service(service)
    listed = aws.call("ecs", "list_tasks", cluster=scope.cluster, serviceName=service,
                      desiredStatus="STOPPED", maxResults=limit)
    arns = listed.get("taskArns", [])[:limit]
    if not arns:
        return Output(items=[], notes=["no stopped tasks (ECS keeps them for about an hour)"])
    tasks = aws.call("ecs", "describe_tasks", cluster=scope.cluster, tasks=arns).get("tasks", [])
    tasks.sort(key=lambda t: iso(t.get("stoppedAt") or t.get("stoppingAt")) or "", reverse=True)
    items = [{
        "task_id": tail(t.get("taskArn")),
        "task_definition": tail(t.get("taskDefinitionArn")),
        "stop_code": t.get("stopCode"),
        "stopped_reason": t.get("stoppedReason"),
        "started_at": iso(t.get("startedAt")),
        "stopped_at": iso(t.get("stoppedAt")),
        "containers": [{
            "name": c.get("name"),
            "exit_code": c.get("exitCode"),
            "reason": c.get("reason"),
            "last_status": c.get("lastStatus"),
        } for c in t.get("containers", [])],
    } for t in tasks]
    return Output(items=items)


def _revisions(aws, family: str, limit: int) -> list[str]:
    response = aws.call("ecs", "list_task_definitions", familyPrefix=family, sort="DESC",
                        maxResults=limit)
    return [tail(a) for a in response.get("taskDefinitionArns", [])
            if family_revision(a)[0] == family]


@evidence_tool(
    "get_recent_deployments",
    "ECS deployments of one service: task definition, status, rollout state, task counts, "
    "times and whether it reached a steady state; plus the most recent task definition "
    "revisions of its family.",
    {"service": SERVICE},
    required=("service",), max_items=10,
)
def get_recent_deployments(aws, scope, service: str) -> Output:
    record = describe_service(aws, scope, service)
    steady_times = [iso(e.get("createdAt")) for e in record.get("events", [])
                    if STEADY_STATE in (e.get("message") or "")]
    items = []
    deployments = sorted(record.get("deployments", []),
                         key=lambda d: iso(d.get("createdAt")) or "", reverse=True)
    for d in deployments:
        rollout = d.get("rolloutState")
        created = iso(d.get("createdAt"))
        steady = rollout == "COMPLETED" or (
            rollout != "FAILED"
            and d.get("status") == "PRIMARY"
            and d.get("runningCount") == d.get("desiredCount")
            and created is not None
            and any(t and t >= created for t in steady_times)
        )
        items.append({
            "id": d.get("id"),
            "status": d.get("status"),
            "task_definition": tail(d.get("taskDefinition")),
            "rollout_state": rollout,
            "rollout_reason": d.get("rolloutStateReason"),
            "running": d.get("runningCount"),
            "desired": d.get("desiredCount"),
            "pending": d.get("pendingCount"),
            "failed_tasks": d.get("failedTasks"),
            "created_at": created,
            "updated_at": iso(d.get("updatedAt")),
            "reached_steady_state": bool(steady),
        })
    family, _ = family_revision(record["taskDefinition"])
    return Output(items=items, data={
        "current_task_definition": tail(record["taskDefinition"]),
        "recent_revisions": _revisions(aws, family, 5),
    })


def _variable_values(container: dict) -> dict[str, str]:
    """name -> value, used only to compare; values never leave this module."""
    return {e["name"]: e.get("value", "") for e in container.get("environment", []) if "name" in e}


def _pair(before, after) -> dict:
    return {"from": before, "to": after, "changed": before != after}


def _ports(container: dict) -> list[str]:
    return sorted(f"{p.get('containerPort')}/{p.get('protocol', 'tcp')}"
                  for p in container.get("portMappings", []))


@evidence_tool(
    "diff_task_definitions",
    "Compare two revisions of a service's task definition (default: the current one and the "
    "revision before it): container image, environment variable names (values are never "
    "shown), secret names, cpu and memory, ports, health check, command.",
    {"service": SERVICE,
     "from_rev": {"type": "integer", "minimum": 1, "description": "Older revision number."},
     "to_rev": {"type": "integer", "minimum": 1,
                "description": "Newer revision number (default: the service's current one)."}},
    required=("service",), max_items=0,
)
def diff_task_definitions(aws, scope, service: str, from_rev: int | None = None,
                          to_rev: int | None = None) -> Output:
    record = describe_service(aws, scope, service)
    family, current = family_revision(record["taskDefinition"])
    to_rev = to_rev or current
    if from_rev is None:
        earlier = [family_revision(r)[1] for r in _revisions(aws, family, 20)]
        earlier = sorted((r for r in earlier if r < to_rev), reverse=True)
        if not earlier:
            raise EvidenceError("NotFound", f"No revision of {family} older than {to_rev}",
                                "Pass from_rev explicitly, or this is the first revision.")
        from_rev = earlier[0]
    old = task_definition(aws, f"{family}:{from_rev}")
    new = task_definition(aws, f"{family}:{to_rev}")
    a, b = service_container(old, record), service_container(new, record)

    vars_a, vars_b = _variable_values(a), _variable_values(b)
    refs_a = {s["name"] for s in a.get("secrets", []) if "name" in s}
    refs_b = {s["name"] for s in b.get("secrets", []) if "name" in s}
    shared = set(vars_a) & set(vars_b)
    changes = {
        "image": _pair(a.get("image"), b.get("image")),
        "environment": {
            "added": sorted(set(vars_b) - set(vars_a)),
            "removed": sorted(set(vars_a) - set(vars_b)),
            "value_changed": sorted(k for k in shared if vars_a[k] != vars_b[k]),
            "unchanged_count": sum(1 for k in shared if vars_a[k] == vars_b[k]),
            "note": "names only; values are never returned",
        },
        "secrets": {"added": sorted(refs_b - refs_a), "removed": sorted(refs_a - refs_b)},
        "task_cpu": _pair(old.get("cpu"), new.get("cpu")),
        "task_memory": _pair(old.get("memory"), new.get("memory")),
        "container_cpu": _pair(a.get("cpu"), b.get("cpu")),
        "container_memory": _pair(a.get("memory"), b.get("memory")),
        "container_memory_reservation": _pair(a.get("memoryReservation"),
                                              b.get("memoryReservation")),
        "ports": _pair(_ports(a), _ports(b)),
        "health_check": _pair(a.get("healthCheck"), b.get("healthCheck")),
        "command_changed": (a.get("command") != b.get("command")
                            or a.get("entryPoint") != b.get("entryPoint")),
    }
    env, refs = changes["environment"], changes["secrets"]
    changed = [k for k, v in changes.items() if isinstance(v, dict) and v.get("changed")]
    if env["added"] or env["removed"] or env["value_changed"]:
        changed.append("environment")
    if refs["added"] or refs["removed"]:
        changed.append("secrets")
    if changes["command_changed"]:
        changed.append("command")
    return Output(data={
        "service": service,
        "family": family,
        "container": b.get("name"),
        "from_revision": from_rev,
        "to_revision": to_rev,
        "changed_fields": changed,
        "changes": changes,
    })
