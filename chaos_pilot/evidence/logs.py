"""CloudWatch Logs evidence: a service's container log lines in a bounded window."""
from datetime import datetime, timezone

from chaos_pilot.evidence.common import describe_service, service_container, task_definition
from chaos_pilot.evidence.errors import EvidenceError
from chaos_pilot.evidence.registry import Output, evidence_tool


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


@evidence_tool(
    "get_logs",
    "Log lines a service's containers wrote to CloudWatch Logs in the last N minutes "
    "(up to 60), optionally matching a CloudWatch Logs filter pattern. Returns the newest "
    "lines, oldest first; each line is capped at 1000 characters.",
    {"service": {"type": "string", "description": "Service name, one of the services in scope."},
     "minutes": {"type": "integer", "minimum": 1, "maximum": 60, "default": 15,
                 "description": "Look-back window in minutes (1-60)."},
     "filter": {"type": "string", "maxLength": 200,
                "description": "Optional CloudWatch Logs filter pattern, e.g. \"ERROR\" or "
                               "'{ $.status >= 500 }'."},
     "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100,
               "description": "Maximum lines (1-200)."}},
    required=("service",), max_items=200, max_chars=40_000, max_field_chars=1000,
)
def get_logs(aws, scope, service: str, minutes: int, limit: int,
             filter: str | None = None) -> Output:
    record = describe_service(aws, scope, service)
    container = service_container(task_definition(aws, record["taskDefinition"]), record)
    config = container.get("logConfiguration") or {}
    options = config.get("options") or {}
    group = options.get("awslogs-group")
    if config.get("logDriver") != "awslogs" or not group:
        raise EvidenceError(
            "NoLogs", f"{service}'s container does not send logs to CloudWatch Logs",
            "Its task definition has no awslogs log configuration.")
    region = options.get("awslogs-region") or scope.region
    params = {"logGroupName": group, "startTime": _ms(scope.since(minutes)),
              "endTime": _ms(scope.window_end), "limit": min(limit, 200)}
    if filter:
        params["filterPattern"] = filter

    events, more = [], False
    for page in aws.pages("logs", "filter_log_events", token_in="nextToken",
                          token_out="nextToken", region=region, **params):
        events += page.get("events", [])
        more = bool(page.get("nextToken"))
    events.sort(key=lambda e: (e.get("timestamp", 0), e.get("eventId", "")))
    notes = [f"log group {group}"]
    if more:
        notes.append("more lines exist in this window than were read; "
                     "narrow the window or add a filter")
    if len(events) > limit:
        notes.append(f"kept the newest {limit} of {len(events)} lines read")
        events = events[-limit:]
    items = [{
        "time": datetime.fromtimestamp(e["timestamp"] / 1000, timezone.utc).isoformat()
        if "timestamp" in e else None,
        "stream": e.get("logStreamName"),
        "message": (e.get("message") or "").rstrip("\n"),
    } for e in events]
    return Output(items=items, notes=notes)
