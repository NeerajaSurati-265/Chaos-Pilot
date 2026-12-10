"""CloudWatch evidence: service metrics and alarm state history."""
import json

from chaos_pilot.evidence.common import (
    describe_service,
    describe_services,
    iso,
    target_group_arns,
)
from chaos_pilot.evidence.errors import EvidenceError
from chaos_pilot.evidence.registry import Output, evidence_tool

# metric name -> (namespace, CloudWatch metric, statistics, dimension kind)
METRICS = {
    "cpu": ("AWS/ECS", "CPUUtilization", ("Average", "Maximum"), "service"),
    "memory": ("AWS/ECS", "MemoryUtilization", ("Average", "Maximum"), "service"),
    "alb_5xx": ("AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", ("Sum",), "target_group"),
    "latency_p95": ("AWS/ApplicationELB", "TargetResponseTime", ("p95",), "target_group"),
    "request_count": ("AWS/ApplicationELB", "RequestCount", ("Sum",), "target_group"),
    "running_tasks": ("ECS/ContainerInsights", "RunningTaskCount", ("Average",), "service"),
}


def _period(minutes: int) -> int:
    return 60 if minutes <= 60 else 300


def _alb_dimensions(aws, service_record: dict) -> list[dict]:
    """TargetGroup and LoadBalancer dimension values for the service's first target group."""
    arns = target_group_arns(service_record)
    if not arns:
        raise EvidenceError(
            "NoLoadBalancer", f"{service_record['serviceName']} has no load balancer target group",
            "Use cpu, memory or running_tasks for this service.")
    group = aws.call("elbv2", "describe_target_groups", TargetGroupArns=arns[:1])["TargetGroups"][0]
    lbs = group.get("LoadBalancerArns", [])
    if not lbs:
        raise EvidenceError("NoLoadBalancer", "The target group is not attached to a load balancer")
    return [
        {"Name": "TargetGroup", "Value": group["TargetGroupArn"].split(":")[-1]},
        {"Name": "LoadBalancer", "Value": lbs[0].split(":loadbalancer/")[-1]},
    ]


@evidence_tool(
    "get_metrics",
    "One CloudWatch metric for a service over the last N minutes (up to 180): cpu or memory "
    "utilisation (%), alb_5xx (5xx responses from the service's targets), latency_p95 "
    "(seconds), request_count, or running_tasks (needs ECS Container Insights). One point "
    "per minute up to 60 minutes, else one per 5 minutes.",
    {"service": {"type": "string", "description": "Service name, one of the services in scope."},
     "metric": {"type": "string", "enum": sorted(METRICS), "description": "Which metric."},
     "minutes": {"type": "integer", "minimum": 5, "maximum": 180, "default": 60,
                 "description": "Look-back window in minutes (5-180)."}},
    required=("service", "metric"), max_items=180,
)
def get_metrics(aws, scope, service: str, metric: str, minutes: int) -> Output:
    namespace, name, stats, kind = METRICS[metric]
    record = describe_service(aws, scope, service)
    if kind == "service":
        dimensions = [{"Name": "ClusterName", "Value": scope.cluster},
                      {"Name": "ServiceName", "Value": service}]
    else:
        dimensions = _alb_dimensions(aws, record)
    period = _period(minutes)
    queries = [{
        "Id": f"m{i}",
        "Label": stat,
        "MetricStat": {"Metric": {"Namespace": namespace, "MetricName": name,
                                  "Dimensions": dimensions},
                       "Period": period, "Stat": stat},
        "ReturnData": True,
    } for i, stat in enumerate(stats)]
    response = aws.call("cloudwatch", "get_metric_data", MetricDataQueries=queries,
                        StartTime=scope.since(minutes), EndTime=scope.window_end,
                        ScanBy="TimestampAscending")
    points: dict[str, dict] = {}
    for series in response.get("MetricDataResults", []):
        stat = series.get("Label") or series.get("Id")
        for t, v in zip(series.get("Timestamps", []), series.get("Values", [])):
            points.setdefault(iso(t), {"time": iso(t)})[stat.lower()] = round(v, 4)
    items = [points[t] for t in sorted(points)]
    notes = []
    if not items:
        notes.append("no datapoints in this window")
        if metric == "running_tasks":
            notes.append("running_tasks needs ECS Container Insights on the cluster; "
                         "list_services shows current running counts")
    return Output(items=items, data={
        "metric": metric, "namespace": namespace, "metric_name": name,
        "statistics": list(stats), "period_seconds": period,
        "dimensions": {d["Name"]: d["Value"] for d in dimensions},
    }, notes=notes)


def _scope_dimension_values(aws, scope) -> set[str]:
    """Dimension values that identify resources in scope: the cluster (ECS service alarms
    always carry ClusterName; a bare service name could belong to another cluster), and the
    target groups and load balancers of the services in scope."""
    values = {scope.cluster}
    records = describe_services(aws, scope, scope.services)
    arns = [a for r in records for a in target_group_arns(r)]
    if arns:
        groups = aws.call("elbv2", "describe_target_groups", TargetGroupArns=arns[:20])
        for g in groups.get("TargetGroups", []):
            values.add(g["TargetGroupArn"].split(":")[-1])
            values |= {lb.split(":loadbalancer/")[-1] for lb in g.get("LoadBalancerArns", [])}
    return values


@evidence_tool(
    "get_alarm_history",
    "CloudWatch alarm state changes in the last N minutes (up to 180) for alarms on the "
    "cluster, services, target groups or load balancers in scope, newest first; plus the "
    "current state of those alarms.",
    {"minutes": {"type": "integer", "minimum": 5, "maximum": 180, "default": 60,
                 "description": "Look-back window in minutes (5-180)."}},
    max_items=100,
)
def get_alarm_history(aws, scope, minutes: int) -> Output:
    wanted = _scope_dimension_values(aws, scope)
    in_scope, others = {}, 0
    for page in aws.pages("cloudwatch", "describe_alarms", MaxRecords=100, AlarmTypes=["MetricAlarm"]):
        for alarm in page.get("MetricAlarms", []):
            dims = {d.get("Value") for d in alarm.get("Dimensions", [])}
            for query in alarm.get("Metrics", []) or []:
                metric = (query.get("MetricStat") or {}).get("Metric") or {}
                dims |= {d.get("Value") for d in metric.get("Dimensions", [])}
            if dims & wanted:
                in_scope[alarm["AlarmName"]] = {
                    "alarm": alarm["AlarmName"],
                    "state": alarm.get("StateValue"),
                    "metric": alarm.get("MetricName"),
                    "namespace": alarm.get("Namespace"),
                    "state_since": iso(alarm.get("StateUpdatedTimestamp")),
                }
            else:
                others += 1
    items = []
    if in_scope:
        for page in aws.pages("cloudwatch", "describe_alarm_history",
                              HistoryItemType="StateUpdate", StartDate=scope.since(minutes),
                              EndDate=scope.window_end, ScanBy="TimestampDescending",
                              MaxRecords=100):
            for h in page.get("AlarmHistoryItems", []):
                if h.get("AlarmName") not in in_scope:
                    continue
                try:
                    detail = json.loads(h.get("HistoryData") or "{}")
                except ValueError:
                    detail = {}
                items.append({
                    "time": iso(h.get("Timestamp")),
                    "alarm": h.get("AlarmName"),
                    "from_state": (detail.get("oldState") or {}).get("stateValue"),
                    "to_state": (detail.get("newState") or {}).get("stateValue"),
                    "reason": (detail.get("newState") or {}).get("stateReason")
                              or h.get("HistorySummary"),
                })
    items.sort(key=lambda i: i["time"] or "", reverse=True)
    notes = []
    if others:
        notes.append(f"{others} alarm(s) outside the scope were ignored")
    if not in_scope:
        notes.append("no alarms are defined on resources in scope")
    return Output(items=items, data={"alarms": list(in_scope.values())}, notes=notes)
