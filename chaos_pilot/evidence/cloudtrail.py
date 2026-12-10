"""CloudTrail evidence: recent write API calls on the resources in scope (who, what, when)."""
import json

from chaos_pilot.evidence.common import (
    describe_services,
    family_revision,
    iso,
    security_groups,
    target_group_arns,
)
from chaos_pilot.evidence.registry import Output, evidence_tool

HIDDEN = "[hidden]"


def _hide_values(value):
    """Drop the value of every {name, value} pair (container variables, tags, parameters):
    a key-based redactor cannot tell that "value" holds something sensitive."""
    if isinstance(value, dict):
        if "name" in value and "value" in value:
            return {k: (HIDDEN if k == "value" else _hide_values(v)) for k, v in value.items()}
        return {k: _hide_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_hide_values(v) for v in value]
    return value


def _identifiers(aws, scope) -> tuple[set[str], set[str]]:
    """(strong identifiers, service names). Strong ones uniquely name scope resources."""
    strong = {scope.cluster}
    for record in describe_services(aws, scope, scope.services):
        strong.add(record.get("serviceArn", ""))
        if record.get("taskDefinition"):
            strong.add(family_revision(record["taskDefinition"])[0])
        strong |= set(security_groups(record))
        strong |= set(target_group_arns(record))
    strong.discard("")
    return strong, set(scope.services)


def _in_scope(event_text: str, detail: dict, strong: set[str], services: set[str]) -> bool:
    if not any(ident in event_text for ident in strong):
        return False
    params = detail.get("requestParameters") or {}
    service = params.get("service") if isinstance(params, dict) else None
    if isinstance(service, str):
        # An ECS call in our cluster but on a service we were not asked about: skip it.
        return service.rsplit("/", 1)[-1] in services
    return True


@evidence_tool(
    "get_recent_changes",
    "Write API calls recorded by CloudTrail in the last N minutes (up to 180) that touched "
    "the cluster, services, task definition families, security groups or target groups in "
    "scope: when, which API call, who made it, and the request parameters. CloudTrail "
    "usually lags 5 to 15 minutes.",
    {"minutes": {"type": "integer", "minimum": 5, "maximum": 180, "default": 60,
                 "description": "Look-back window in minutes (5-180)."}},
    max_items=50, max_chars=40_000, max_field_chars=2000,
)
def get_recent_changes(aws, scope, minutes: int) -> Output:
    strong, services = _identifiers(aws, scope)
    items, seen, skipped, more = [], 0, 0, False
    for page in aws.pages("cloudtrail", "lookup_events",
                          LookupAttributes=[{"AttributeKey": "ReadOnly", "AttributeValue": "false"}],
                          StartTime=scope.since(minutes), EndTime=scope.window_end, MaxResults=50):
        more = bool(page.get("NextToken"))
        for event in page.get("Events", []):
            seen += 1
            text = event.get("CloudTrailEvent") or "{}"
            try:
                detail = json.loads(text)
            except ValueError:
                detail = {}
            if not _in_scope(text, detail, strong, services):
                skipped += 1
                continue
            who = detail.get("userIdentity") or {}
            items.append({
                "time": iso(event.get("EventTime")),
                "event": event.get("EventName"),
                "source": event.get("EventSource"),
                "who": who.get("arn") or event.get("Username"),
                "resources": [r.get("ResourceName") for r in event.get("Resources", [])],
                "request": _hide_values(detail.get("requestParameters")),
                "error_code": detail.get("errorCode"),
            })
    items.sort(key=lambda i: i["time"] or "", reverse=True)
    notes = ["CloudTrail delivers events 5 to 15 minutes late; very recent changes may be missing"]
    if skipped:
        notes.append(f"{skipped} of {seen} write events were on resources outside the scope")
    if more:
        notes.append("more write events exist in this window than were read; narrow the window")
    return Output(items=items, notes=notes)
