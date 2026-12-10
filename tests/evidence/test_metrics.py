"""get_metrics and get_alarm_history."""
import json
from datetime import timedelta

from botocore.stub import ANY

from tests.evidence.conftest import CLUSTER, END, SERVICES
from tests.evidence.data import LB_ARN, service_record, services_response, tg_arn

TG_DIM = f"targetgroup/{CLUSTER}-checkout-api/73e2d6bc24d8a067"
LB_DIM = f"app/{CLUSTER}/50dc6c495c0c9188"


def _target_groups(*services):
    return {"TargetGroups": [{
        "TargetGroupArn": tg_arn(s), "TargetGroupName": f"{CLUSTER}-{s}", "Port": 8000,
        "Protocol": "HTTP", "LoadBalancerArns": [LB_ARN]} for s in services]}


def _series(label, values, step=1):
    return {"Id": "m0", "Label": label, "StatusCode": "Complete",
            "Timestamps": [END - timedelta(minutes=step * i) for i in range(len(values))],
            "Values": values}


def test_cpu_metric_request_and_points(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("checkout-api")))
    stubs.add("cloudwatch", "get_metric_data", {"MetricDataResults": [
        _series("Average", [91.5, 40.0]), {**_series("Maximum", [99.0, 55.0]), "Id": "m1"}]}, {
        "MetricDataQueries": [
            {"Id": "m0", "Label": "Average", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": "AWS/ECS", "MetricName": "CPUUtilization", "Dimensions": [
                    {"Name": "ClusterName", "Value": CLUSTER},
                    {"Name": "ServiceName", "Value": "checkout-api"}]},
                "Period": 60, "Stat": "Average"}},
            {"Id": "m1", "Label": "Maximum", "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": "AWS/ECS", "MetricName": "CPUUtilization", "Dimensions": [
                    {"Name": "ClusterName", "Value": CLUSTER},
                    {"Name": "ServiceName", "Value": "checkout-api"}]},
                "Period": 60, "Stat": "Maximum"}}],
        "StartTime": END - timedelta(minutes=60), "EndTime": END, "ScanBy": "TimestampAscending"})
    r = run("get_metrics", {"service": "checkout-api", "metric": "cpu"})
    assert r["items"][-1] == {"time": END.isoformat(), "average": 91.5, "maximum": 99.0}
    assert r["items"][0]["time"] < r["items"][-1]["time"]
    assert r["data"]["period_seconds"] == 60


def test_alb_metric_uses_target_group_and_load_balancer_dimensions(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("checkout-api")))
    stubs.add("elbv2", "describe_target_groups", _target_groups("checkout-api"),
              {"TargetGroupArns": [tg_arn("checkout-api")]})
    stubs.add("cloudwatch", "get_metric_data", {"MetricDataResults": [_series("Sum", [12.0], 5)]},
              {"MetricDataQueries": ANY, "StartTime": END - timedelta(minutes=120),
               "EndTime": END, "ScanBy": "TimestampAscending"})
    r = run("get_metrics", {"service": "checkout-api", "metric": "alb_5xx", "minutes": 120})
    assert r["data"]["dimensions"] == {"TargetGroup": TG_DIM, "LoadBalancer": LB_DIM}
    assert r["data"]["period_seconds"] == 300 and r["items"][0]["sum"] == 12.0


def test_minutes_clamped(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("checkout-api")))
    stubs.add("cloudwatch", "get_metric_data", {"MetricDataResults": []},
              {"MetricDataQueries": ANY, "StartTime": END - timedelta(minutes=180),
               "EndTime": END, "ScanBy": "TimestampAscending"})
    r = run("get_metrics", {"service": "checkout-api", "metric": "memory", "minutes": 999})
    assert "minutes clamped from 999 to 180" in r["notes"]
    assert r["items"] == [] and "no datapoints in this window" in r["notes"]


def test_unknown_metric_is_refused(run, stubs):
    r = run("get_metrics", {"service": "checkout-api", "metric": "disk"})
    assert r["error"]["code"] == "InvalidArgument" and stubs.created == []


def test_running_tasks_without_container_insights_says_so(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("checkout-api")))
    stubs.add("cloudwatch", "get_metric_data", {"MetricDataResults": [_series("Average", [])]})
    r = run("get_metrics", {"service": "checkout-api", "metric": "running_tasks"})
    assert any("Container Insights" in n for n in r["notes"])


def test_alb_metric_without_load_balancer(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("checkout-api", with_lb=False)))
    r = run("get_metrics", {"service": "checkout-api", "metric": "latency_p95"})
    assert r["error"]["code"] == "NoLoadBalancer"


# ---- alarms ---------------------------------------------------------------------------------------

def _alarm(name, dims, state="ALARM"):
    return {"AlarmName": name, "StateValue": state, "MetricName": "CPUUtilization",
            "Namespace": "AWS/ECS", "StateUpdatedTimestamp": END - timedelta(minutes=5),
            "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]}


def _history(name, minutes_ago, old, new):
    return {"AlarmName": name, "Timestamp": END - timedelta(minutes=minutes_ago),
            "HistoryItemType": "StateUpdate", "HistorySummary": f"Alarm updated from {old} to {new}",
            "HistoryData": json.dumps({"oldState": {"stateValue": old},
                                       "newState": {"stateValue": new, "stateReason": "Threshold Crossed"}})}


def _scope_lookups(stubs):
    stubs.add("ecs", "describe_services", services_response(*[service_record(s) for s in SERVICES]))
    stubs.add("elbv2", "describe_target_groups", _target_groups(*SERVICES))


def test_alarm_history_only_for_scope(run, stubs):
    _scope_lookups(stubs)
    stubs.add("cloudwatch", "describe_alarms", {"MetricAlarms": [
        _alarm("checkout-cpu-high", {"ClusterName": CLUSTER, "ServiceName": "checkout-api"}),
        _alarm("tg-5xx", {"TargetGroup": TG_DIM, "LoadBalancer": LB_DIM}),
        _alarm("billing-cpu", {"ClusterName": "billing-prod", "ServiceName": "frontend"}, "OK"),
    ]}, {"MaxRecords": 100, "AlarmTypes": ["MetricAlarm"]})
    stubs.add("cloudwatch", "describe_alarm_history", {"AlarmHistoryItems": [
        _history("checkout-cpu-high", 5, "OK", "ALARM"),
        _history("billing-cpu", 3, "OK", "ALARM"),
        _history("tg-5xx", 20, "ALARM", "OK"),
    ]}, {"HistoryItemType": "StateUpdate", "StartDate": END - timedelta(minutes=60),
         "EndDate": END, "ScanBy": "TimestampDescending", "MaxRecords": 100})
    r = run("get_alarm_history")
    assert [i["alarm"] for i in r["items"]] == ["checkout-cpu-high", "tg-5xx"]
    assert r["items"][0]["to_state"] == "ALARM" and r["items"][0]["from_state"] == "OK"
    assert {a["alarm"] for a in r["data"]["alarms"]} == {"checkout-cpu-high", "tg-5xx"}
    assert any("1 alarm(s) outside the scope" in n for n in r["notes"])


def test_no_alarms_in_scope_skips_history(run, stubs):
    _scope_lookups(stubs)
    stubs.add("cloudwatch", "describe_alarms", {"MetricAlarms": []})
    r = run("get_alarm_history", {"minutes": 1000})
    assert r["items"] == [] and "minutes clamped from 1000 to 180" in r["notes"]
    assert any("no alarms" in n for n in r["notes"])


def test_alarm_history_throttled_is_data(run, stubs):
    _scope_lookups(stubs)
    stubs.add("cloudwatch", "describe_alarms", {"MetricAlarms": [
        _alarm("a", {"ClusterName": CLUSTER, "ServiceName": "cart-api"})]})
    stubs.error("cloudwatch", "describe_alarm_history", "Throttling", "Rate exceeded")
    r = run("get_alarm_history")
    assert r["error"]["code"] == "Throttled"
    assert "cloudwatch:DescribeAlarmHistory" in r["error"]["hint"]
