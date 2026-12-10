"""Load balancer evidence: target health of a service's target groups."""
from chaos_pilot.evidence.common import describe_service, target_group_arns
from chaos_pilot.evidence.registry import Output, evidence_tool


@evidence_tool(
    "get_target_health",
    "Load balancer target health for one service: each registered target's state, reason "
    "and description, plus the target group's health check settings.",
    {"service": {"type": "string", "description": "Service name, one of the services in scope."}},
    required=("service",), max_items=50,
)
def get_target_health(aws, scope, service: str) -> Output:
    record = describe_service(aws, scope, service)
    arns = target_group_arns(record)
    if not arns:
        return Output(items=[], data={"target_groups": []},
                      notes=[f"{service} is not registered with a load balancer"])
    groups = aws.call("elbv2", "describe_target_groups", TargetGroupArns=arns)["TargetGroups"]
    items, summaries = [], []
    for group in groups:
        name = group.get("TargetGroupName")
        summaries.append({
            "target_group": name,
            "port": group.get("Port"),
            "protocol": group.get("Protocol"),
            "health_check_path": group.get("HealthCheckPath"),
            "health_check_port": group.get("HealthCheckPort"),
            "healthy_threshold": group.get("HealthyThresholdCount"),
            "unhealthy_threshold": group.get("UnhealthyThresholdCount"),
            "interval_seconds": group.get("HealthCheckIntervalSeconds"),
            "matcher": (group.get("Matcher") or {}).get("HttpCode"),
        })
        health = aws.call("elbv2", "describe_target_health", TargetGroupArn=group["TargetGroupArn"])
        for t in health.get("TargetHealthDescriptions", []):
            state = t.get("TargetHealth") or {}
            items.append({
                "target_group": name,
                "target": (t.get("Target") or {}).get("Id"),
                "port": (t.get("Target") or {}).get("Port"),
                "state": state.get("State"),
                "reason": state.get("Reason"),
                "description": state.get("Description"),
            })
    counts: dict[str, int] = {}
    for i in items:
        counts[i["state"]] = counts.get(i["state"], 0) + 1
    notes = [", ".join(f"{n} {s}" for s, n in sorted(counts.items()))] if counts else \
        ["no targets registered"]
    return Output(items=items, data={"target_groups": summaries}, notes=notes)
