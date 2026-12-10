"""get_logs: log group from the task definition, bounded window, redaction before cutting."""
import json
from datetime import timedelta

from tests.evidence.conftest import END
from tests.evidence.data import service_record, services_response, task_def

GROUP = "/shopease/staging/payments-api"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _event(i, message, minutes_ago=1):
    return {"logStreamName": f"payments-api/payments-api/{i:04d}", "eventId": f"{i:08d}",
            "timestamp": _ms(END - timedelta(minutes=minutes_ago)) + i, "message": message,
            "ingestionTime": _ms(END)}


def _setup(stubs, **td_kwargs):
    stubs.add("ecs", "describe_services", services_response(service_record("payments-api")))
    stubs.add("ecs", "describe_task_definition", task_def("payments-api", 7, **td_kwargs))


def test_logs_happy_path_and_request(run, stubs):
    _setup(stubs)
    stubs.add("logs", "filter_log_events", {"events": [
        _event(2, '{"level":"error","route":"/pay","status":502,"msg":"upstream timeout"}'),
        _event(1, '{"level":"info","route":"/health","status":200}'),
    ]}, {"logGroupName": GROUP, "startTime": _ms(END - timedelta(minutes=15)),
         "endTime": _ms(END), "limit": 100, "filterPattern": "error"})
    r = run("get_logs", {"service": "payments-api", "filter": "error"})
    assert [i["message"][:20] for i in r["items"]] == [
        '{"level":"info","rou', '{"level":"error","ro']  # oldest first
    assert r["items"][0]["stream"].startswith("payments-api/")
    assert f"log group {GROUP}" in r["notes"]


def test_logs_minutes_and_limit_clamped(run, stubs):
    _setup(stubs)
    stubs.add("logs", "filter_log_events", {"events": []},
              {"logGroupName": GROUP, "startTime": _ms(END - timedelta(minutes=60)),
               "endTime": _ms(END), "limit": 200})
    r = run("get_logs", {"service": "payments-api", "minutes": 600, "limit": 5000})
    assert "minutes clamped from 600 to 60" in r["notes"]
    assert "limit clamped from 5000 to 200" in r["notes"]
    assert r["items"] == []


def test_logs_pages_keep_newest_and_say_more_exist(run, stubs):
    _setup(stubs)
    stubs.add("logs", "filter_log_events",
              {"events": [_event(i, f"line {i}", 30) for i in range(3)], "nextToken": "t1"})
    stubs.add("logs", "filter_log_events",
              {"events": [_event(i, f"line {i}", 2) for i in range(3, 6)]})
    r = run("get_logs", {"service": "payments-api", "limit": 4})
    assert [i["message"] for i in r["items"]] == ["line 2", "line 3", "line 4", "line 5"]
    assert any("kept the newest 4 of 6" in n for n in r["notes"])


def test_logs_more_than_five_pages_noted(run, stubs):
    _setup(stubs)
    for p in range(5):
        stubs.add("logs", "filter_log_events", {"events": [_event(p, f"p{p}")], "nextToken": f"t{p}"})
    r = run("get_logs", {"service": "payments-api"})
    assert len(r["items"]) == 5
    assert any("more lines exist" in n for n in r["notes"])


def test_logs_planted_secrets_are_redacted(run, stubs):
    _setup(stubs)
    stubs.add("logs", "filter_log_events", {"events": [
        _event(1, f"connecting with key {AWS_KEY} as buyer@example.com"),
        _event(2, "db=postgres://admin:Sup3rS3cretPw@db.internal:5432/pay password=hunter2hunter2"),
        _event(3, "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlX3Rlc3Q"),
        _event(4, "charged card 4111 1111 1111 1111 ok"),
    ]})
    dumped = json.dumps(run("get_logs", {"service": "payments-api"}))
    for secret in (AWS_KEY, "buyer@example.com", "Sup3rS3cretPw", "hunter2hunter2",
                   "eyJzdWIiOiIxMjMifQ", "4111 1111 1111 1111"):
        assert secret not in dumped
    assert "[REDACTED:" in dumped


def test_long_line_cut_after_redaction(run, stubs):
    _setup(stubs)
    # The key straddles the 1000-character cut point.
    stubs.add("logs", "filter_log_events", {"events": [_event(1, "x" * 990 + " " + AWS_KEY + " end")]})
    r = run("get_logs", {"service": "payments-api"})
    message = r["items"][0]["message"]
    assert r["truncated"] is True and len(message) == 1000 and message.endswith("…[cut]")
    dumped = json.dumps(r)
    assert "AKIAIOSF" not in dumped and "AKIA" not in dumped


def test_logs_without_awslogs_is_an_error(run, stubs):
    _setup(stubs, log_group=None)
    r = run("get_logs", {"service": "payments-api"})
    assert r["error"]["code"] == "NoLogs"


def test_logs_access_denied_names_the_logs_permission(run, stubs):
    _setup(stubs)
    stubs.error("logs", "filter_log_events", "AccessDeniedException", "not authorized")
    r = run("get_logs", {"service": "payments-api"})
    assert r["error"]["code"] == "AccessDenied" and "logs:FilterLogEvents" in r["error"]["hint"]


def test_logs_bad_filter_too_long(run, stubs):
    r = run("get_logs", {"service": "payments-api", "filter": "x" * 201})
    assert r["error"]["code"] == "InvalidArgument" and stubs.created == []
