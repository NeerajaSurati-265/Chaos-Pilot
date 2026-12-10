"""ECS evidence tools with stubbed responses (ShopEase names, neutral versions)."""
import json
from datetime import timedelta

from botocore.stub import ANY

from tests.evidence.conftest import CLUSTER, END, SERVICES
from tests.evidence.data import (
    family,
    service_record,
    services_response,
    task_def,
    td_arn,
)

TASK = "arn:aws:ecs:ap-south-1:123456789012:task/shopease-staging/{}"


# ---- list_services -----------------------------------------------------------------------------

def test_list_services_reports_counts_and_missing(run, stubs):
    records = [service_record(s, running=1 if s == "payments-api" else 2) for s in SERVICES[1:]]
    stubs.add("ecs", "describe_services", services_response(*records),
              {"cluster": CLUSTER, "services": list(SERVICES)})
    r = run("list_services")
    assert [i["service"] for i in r["items"]] == list(SERVICES[1:])
    pay = r["items"][-1]
    assert (pay["running"], pay["desired"], pay["task_definition"]) == (
        1, 2, "shopease-staging-payments-api:7")
    assert any("frontend" in n for n in r["notes"])


def test_list_services_empty(run, stubs):
    stubs.add("ecs", "describe_services", services_response())
    r = run("list_services")
    assert r["items"] == [] and "error" not in r


# ---- get_service_events ------------------------------------------------------------------------

def _events(n, text="service cart-api has reached a steady state."):
    return [(END - timedelta(minutes=i), f"({i}) {text}") for i in range(n)]


def test_service_events_newest_first_and_limited(run, stubs):
    events = list(reversed(_events(30)))  # oldest first in the response
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", events=events)))
    r = run("get_service_events", {"service": "cart-api", "limit": 5})
    assert len(r["items"]) == 5
    assert r["items"][0]["message"].startswith("(0)")
    assert r["items"][0]["time"] == END.isoformat()


def test_service_events_limit_is_clamped(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", events=_events(60))))
    r = run("get_service_events", {"service": "cart-api", "limit": 500})
    assert "limit clamped from 500 to 50" in r["notes"] and len(r["items"]) == 50


def test_service_events_empty(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api")))
    assert run("get_service_events", {"service": "cart-api"})["items"] == []


def test_service_events_truncated_by_size(run, stubs):
    events = _events(50, text="x" * 990)
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", events=events)))
    r = run("get_service_events", {"service": "cart-api", "limit": 50})
    assert r["truncated"] is True and len(r["items"]) < 50
    assert len(json.dumps(r)) <= 20_000


def test_missing_service_is_not_found(run, stubs):
    stubs.add("ecs", "describe_services", {"services": [], "failures": [
        {"arn": "arn:aws:ecs:ap-south-1:123456789012:service/shopease-staging/cart-api",
         "reason": "MISSING"}]})
    r = run("get_service_events", {"service": "cart-api"})
    assert r["error"]["code"] == "NotFound"


# ---- get_stopped_tasks -------------------------------------------------------------------------

def _stopped(task_id, minutes_ago, exit_code=137, reason="Essential container in task exited"):
    return {
        "taskArn": TASK.format(task_id),
        "taskDefinitionArn": td_arn("payments-api", 8),
        "lastStatus": "STOPPED",
        "stopCode": "EssentialContainerExited",
        "stoppedReason": reason,
        "startedAt": END - timedelta(minutes=minutes_ago + 2),
        "stoppedAt": END - timedelta(minutes=minutes_ago),
        "containers": [{"name": "payments-api", "exitCode": exit_code, "lastStatus": "STOPPED",
                        "reason": "container exited"}],
    }


def test_stopped_tasks(run, stubs):
    arns = [TASK.format(t) for t in ("aaa", "bbb")]
    stubs.add("ecs", "list_tasks", {"taskArns": arns},
              {"cluster": CLUSTER, "serviceName": "payments-api", "desiredStatus": "STOPPED",
               "maxResults": 10})
    stubs.add("ecs", "describe_tasks", {"tasks": [_stopped("aaa", 20), _stopped("bbb", 5)],
                                        "failures": []},
              {"cluster": CLUSTER, "tasks": arns})
    r = run("get_stopped_tasks", {"service": "payments-api"})
    assert [i["task_id"] for i in r["items"]] == ["bbb", "aaa"]  # newest first
    first = r["items"][0]
    assert first["stop_code"] == "EssentialContainerExited"
    assert first["containers"][0]["exit_code"] == 137
    assert first["task_definition"] == "shopease-staging-payments-api:8"


def test_stopped_tasks_limit_clamped_and_sent(run, stubs):
    stubs.add("ecs", "list_tasks", {"taskArns": []},
              {"cluster": CLUSTER, "serviceName": "payments-api", "desiredStatus": "STOPPED",
               "maxResults": 20})
    r = run("get_stopped_tasks", {"service": "payments-api", "limit": 99})
    assert "limit clamped from 99 to 20" in r["notes"]
    assert r["items"] == [] and any("about an hour" in n for n in r["notes"])


# ---- get_recent_deployments ----------------------------------------------------------------------

def test_recent_deployments_and_steady_state(run, stubs):
    deployments = [
        {"id": "ecs-svc/2", "status": "PRIMARY", "taskDefinition": td_arn("payments-api", 8),
         "desiredCount": 2, "runningCount": 2, "pendingCount": 0, "failedTasks": 3,
         "createdAt": END - timedelta(minutes=30), "updatedAt": END - timedelta(minutes=25),
         "rolloutState": "IN_PROGRESS", "rolloutStateReason": "ECS deployment in progress."},
        {"id": "ecs-svc/1", "status": "ACTIVE", "taskDefinition": td_arn("payments-api", 7),
         "desiredCount": 0, "runningCount": 0, "pendingCount": 0, "failedTasks": 0,
         "createdAt": END - timedelta(days=2), "updatedAt": END - timedelta(days=2),
         "rolloutState": "COMPLETED", "rolloutStateReason": "ECS deployment completed."},
    ]
    events = [(END - timedelta(minutes=10), "(service payments-api) has reached a steady state.")]
    stubs.add("ecs", "describe_services", services_response(
        service_record("payments-api", rev=8, deployments=deployments, events=events)))
    stubs.add("ecs", "list_task_definitions",
              {"taskDefinitionArns": [td_arn("payments-api", r) for r in (8, 7, 6)]},
              {"familyPrefix": family("payments-api"), "sort": "DESC", "maxResults": 5})
    r = run("get_recent_deployments", {"service": "payments-api"})
    assert [d["id"] for d in r["items"]] == ["ecs-svc/2", "ecs-svc/1"]
    assert r["items"][0]["reached_steady_state"] is True    # steady event after it started
    assert r["items"][0]["failed_tasks"] == 3
    assert r["items"][1]["reached_steady_state"] is True    # COMPLETED
    assert r["data"]["current_task_definition"] == "shopease-staging-payments-api:8"
    assert r["data"]["recent_revisions"][0] == "shopease-staging-payments-api:8"


def test_failed_rollout_never_steady(run, stubs):
    deployments = [{"id": "ecs-svc/3", "status": "PRIMARY", "taskDefinition": td_arn("cart-api", 9),
                    "desiredCount": 2, "runningCount": 2, "pendingCount": 0, "failedTasks": 0,
                    "createdAt": END - timedelta(minutes=30), "updatedAt": END,
                    "rolloutState": "FAILED", "rolloutStateReason": "failed"}]
    events = [(END - timedelta(minutes=1), "(service cart-api) has reached a steady state.")]
    stubs.add("ecs", "describe_services", services_response(
        service_record("cart-api", rev=9, deployments=deployments, events=events)))
    stubs.add("ecs", "list_task_definitions", {"taskDefinitionArns": [td_arn("cart-api", 9)]})
    r = run("get_recent_deployments", {"service": "cart-api"})
    assert r["items"][0]["reached_steady_state"] is False


# ---- diff_task_definitions -----------------------------------------------------------------------

DB_URL_SECRET = "postgres://admin:Sup3rS3cretPw@db.internal:5432/cart"


def _diff(run, stubs, old: dict, new: dict, revisions=(8, 7, 6), args=None, current=8):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", rev=current)))
    if not (args or {}).get("from_rev"):
        stubs.add("ecs", "list_task_definitions", {"taskDefinitionArns": [
            td_arn("cart-api", r) for r in revisions]},
            {"familyPrefix": family("cart-api"), "sort": "DESC", "maxResults": 20})
    stubs.add("ecs", "describe_task_definition", old, {"taskDefinition": ANY})
    stubs.add("ecs", "describe_task_definition", new, {"taskDefinition": ANY})
    return run("diff_task_definitions", {"service": "cart-api", **(args or {})})


def test_diff_image_and_memory_and_health_check(run, stubs):
    old = task_def("cart-api", 7, memory="512", health={"command": ["CMD", "true"], "interval": 30})
    new = task_def("cart-api", 8, memory="256",
                   image="123456789012.dkr.ecr.ap-south-1.amazonaws.com/shopease-staging/cart-api:v1.4.3",
                   health={"command": ["CMD-SHELL", "curl -f localhost:8000/health"], "interval": 10})
    r = _diff(run, stubs, old, new)
    d = r["data"]
    assert (d["from_revision"], d["to_revision"]) == (7, 8)
    assert d["changes"]["image"]["to"].endswith(":v1.4.3")
    assert d["changes"]["task_memory"] == {"from": "512", "to": "256", "changed": True}
    assert d["changes"]["health_check"]["changed"] is True
    assert {"image", "task_memory", "health_check"} <= set(d["changed_fields"])
    assert "task_cpu" not in d["changed_fields"]


def test_diff_environment_names_only(run, stubs):
    old = task_def("cart-api", 7, env={"DATABASE_URL": DB_URL_SECRET, "TIMEOUT_MS": "4321",
                                       "FEATURE_X": "on", "LOG_LEVEL": "info"})
    new = task_def("cart-api", 8, env={"DATABASE_URL": DB_URL_SECRET + "2", "TIMEOUT_MS": "4321",
                                       "PAYMENTS_URL": "http://pay.internal", "LOG_LEVEL": "info"},
                   secrets=("API_KEY",))
    r = _diff(run, stubs, old, new)
    env = r["data"]["changes"]["environment"]
    assert env["added"] == ["PAYMENTS_URL"]
    assert env["removed"] == ["FEATURE_X"]
    assert env["value_changed"] == ["DATABASE_URL"]
    assert env["unchanged_count"] == 2
    assert r["data"]["changes"]["secrets"]["added"] == ["API_KEY"]
    dumped = json.dumps(r)
    for value in ("Sup3rS3cretPw", "pay.internal", "4321", "info", '"on"'):
        assert value not in dumped
    assert {"environment", "secrets"} <= set(r["data"]["changed_fields"])


def test_diff_cpu_change(run, stubs):
    r = _diff(run, stubs, task_def("cart-api", 7, cpu="256"), task_def("cart-api", 8, cpu="512"))
    assert r["data"]["changes"]["task_cpu"]["changed"] is True


def test_diff_default_skips_other_families_and_missing_revisions(run, stubs):
    revisions = ["shopease-staging-cart-api-old:99", "shopease-staging-cart-api:8",
                 "shopease-staging-cart-api:5"]
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", rev=8)))
    stubs.add("ecs", "list_task_definitions", {"taskDefinitionArns": [
        f"arn:aws:ecs:ap-south-1:123456789012:task-definition/{r}" for r in revisions]})
    stubs.add("ecs", "describe_task_definition", task_def("cart-api", 5),
              {"taskDefinition": "shopease-staging-cart-api:5"})
    stubs.add("ecs", "describe_task_definition", task_def("cart-api", 8),
              {"taskDefinition": "shopease-staging-cart-api:8"})
    r = run("diff_task_definitions", {"service": "cart-api"})
    assert r["data"]["from_revision"] == 5 and r["data"]["changed_fields"] == []


def test_diff_explicit_revisions(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", rev=8)))
    stubs.add("ecs", "describe_task_definition", task_def("cart-api", 3),
              {"taskDefinition": "shopease-staging-cart-api:3"})
    stubs.add("ecs", "describe_task_definition", task_def("cart-api", 6),
              {"taskDefinition": "shopease-staging-cart-api:6"})
    r = run("diff_task_definitions", {"service": "cart-api", "from_rev": 3, "to_rev": 6})
    assert (r["data"]["from_revision"], r["data"]["to_revision"]) == (3, 6)


def test_diff_first_revision_has_nothing_older(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", rev=1)))
    stubs.add("ecs", "list_task_definitions", {"taskDefinitionArns": [td_arn("cart-api", 1)]})
    r = run("diff_task_definitions", {"service": "cart-api"})
    assert r["error"]["code"] == "NotFound" and "from_rev" in r["error"]["hint"]
