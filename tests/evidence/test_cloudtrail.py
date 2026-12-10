"""get_recent_changes: write events on resources in scope, request values hidden."""
import json
from datetime import timedelta

from tests.evidence.conftest import CLUSTER, END, SERVICES
from tests.evidence.data import TASKS_SG, service_record, services_response


def _event(name, minutes_ago, params, source="ecs.amazonaws.com", resources=(), error=None):
    detail = {"eventName": name, "requestParameters": params,
              "userIdentity": {"arn": "arn:aws:iam::123456789012:user/dev-ops"}}
    if error:
        detail["errorCode"] = error
    return {"EventId": f"id-{name}-{minutes_ago}", "EventName": name,
            "EventTime": END - timedelta(minutes=minutes_ago), "EventSource": source,
            "Username": "dev-ops",
            "Resources": [{"ResourceType": "AWS::ECS::Service", "ResourceName": r} for r in resources],
            "CloudTrailEvent": json.dumps(detail)}


def _scope_lookup(stubs):
    stubs.add("ecs", "describe_services", services_response(*[service_record(s) for s in SERVICES]))


def test_recent_changes_in_scope_only_with_values_hidden(run, stubs):
    _scope_lookup(stubs)
    events = [
        _event("UpdateService", 12, {"cluster": CLUSTER, "service": "payments-api",
                                     "taskDefinition": f"{CLUSTER}-payments-api:8"}),
        _event("UpdateService", 11, {"cluster": CLUSTER, "service": "reports-api"}),
        _event("UpdateService", 10, {"cluster": "other-cluster", "service": "payments-api"}),
        _event("RegisterTaskDefinition", 15, {"family": f"{CLUSTER}-payments-api",
               "containerDefinitions": [{"name": "payments-api", "environment": [
                   {"name": "DATABASE_URL", "value": "postgres://admin:Sup3rS3cretPw@db:5432/pay"},
                   {"name": "API_TOKEN", "value": "plainvalue-9f8e7d"}]}]}),
        _event("RevokeSecurityGroupIngress", 20, {"groupId": TASKS_SG,
               "ipPermissions": {"items": [{"fromPort": 8000}]}}, source="ec2.amazonaws.com"),
        _event("PutBucketPolicy", 25, {"bucketName": "unrelated"}, source="s3.amazonaws.com"),
    ]
    stubs.add("cloudtrail", "lookup_events", {"Events": events}, {
        "LookupAttributes": [{"AttributeKey": "ReadOnly", "AttributeValue": "false"}],
        "StartTime": END - timedelta(minutes=60), "EndTime": END, "MaxResults": 50})
    r = run("get_recent_changes")
    assert [(i["event"], i["time"]) for i in r["items"]] == [
        ("UpdateService", (END - timedelta(minutes=12)).isoformat()),
        ("RegisterTaskDefinition", (END - timedelta(minutes=15)).isoformat()),
        ("RevokeSecurityGroupIngress", (END - timedelta(minutes=20)).isoformat()),
    ]
    assert r["items"][0]["who"] == "arn:aws:iam::123456789012:user/dev-ops"
    dumped = json.dumps(r)
    assert "Sup3rS3cretPw" not in dumped and "plainvalue-9f8e7d" not in dumped
    env = r["items"][1]["request"]["containerDefinitions"][0]["environment"]
    assert env[0] == {"name": "DATABASE_URL", "value": "[hidden]"}
    assert any("3 of 6 write events" in n for n in r["notes"])
    assert any("5 to 15 minutes" in n for n in r["notes"])


def test_recent_changes_empty_and_clamped(run, stubs):
    _scope_lookup(stubs)
    stubs.add("cloudtrail", "lookup_events", {"Events": []}, {
        "LookupAttributes": [{"AttributeKey": "ReadOnly", "AttributeValue": "false"}],
        "StartTime": END - timedelta(minutes=180), "EndTime": END, "MaxResults": 50})
    r = run("get_recent_changes", {"minutes": 5000})
    assert r["items"] == [] and "minutes clamped from 5000 to 180" in r["notes"]


def test_recent_changes_pages_are_bounded(run, stubs):
    _scope_lookup(stubs)
    for p in range(5):
        stubs.add("cloudtrail", "lookup_events", {"Events": [
            _event("UpdateService", p, {"cluster": CLUSTER, "service": "cart-api"})],
            "NextToken": f"t{p}"})
    r = run("get_recent_changes")
    assert len(r["items"]) == 5
    assert any("more write events exist" in n for n in r["notes"])


def test_recent_changes_throttled(run, stubs):
    _scope_lookup(stubs)
    stubs.error("cloudtrail", "lookup_events", "ThrottlingException", "Rate exceeded")
    r = run("get_recent_changes")
    assert r["error"]["code"] == "Throttled" and "cloudtrail:LookupEvents" in r["error"]["hint"]


def test_recent_changes_access_denied(run, stubs):
    _scope_lookup(stubs)
    stubs.error("cloudtrail", "lookup_events", "AccessDeniedException", "no")
    assert "cloudtrail:LookupEvents" in run("get_recent_changes")["error"]["hint"]
