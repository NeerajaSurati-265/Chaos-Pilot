"""get_target_health."""
from tests.evidence.conftest import CLUSTER
from tests.evidence.data import LB_ARN, service_record, services_response, tg_arn


def _groups():
    return {"TargetGroups": [{
        "TargetGroupArn": tg_arn("cart-api"), "TargetGroupName": f"{CLUSTER}-cart-api",
        "Port": 8000, "Protocol": "HTTP", "LoadBalancerArns": [LB_ARN],
        "HealthCheckPath": "/api/cart/health/live", "HealthCheckPort": "traffic-port",
        "HealthyThresholdCount": 2, "UnhealthyThresholdCount": 3,
        "HealthCheckIntervalSeconds": 15, "Matcher": {"HttpCode": "200"}}]}


def test_target_health(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api")))
    stubs.add("elbv2", "describe_target_groups", _groups(),
              {"TargetGroupArns": [tg_arn("cart-api")]})
    stubs.add("elbv2", "describe_target_health", {"TargetHealthDescriptions": [
        {"Target": {"Id": "10.0.1.21", "Port": 8000}, "TargetHealth": {"State": "healthy"}},
        {"Target": {"Id": "10.0.2.37", "Port": 8000}, "TargetHealth": {
            "State": "unhealthy", "Reason": "Target.ResponseCodeMismatch",
            "Description": "Health checks failed with these codes: [503]"}},
    ]}, {"TargetGroupArn": tg_arn("cart-api")})
    r = run("get_target_health", {"service": "cart-api"})
    assert [i["state"] for i in r["items"]] == ["healthy", "unhealthy"]
    assert r["items"][1]["reason"] == "Target.ResponseCodeMismatch"
    assert r["data"]["target_groups"][0]["health_check_path"] == "/api/cart/health/live"
    assert r["notes"] == ["1 healthy, 1 unhealthy"]


def test_target_health_empty(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api")))
    stubs.add("elbv2", "describe_target_groups", _groups())
    stubs.add("elbv2", "describe_target_health", {"TargetHealthDescriptions": []})
    r = run("get_target_health", {"service": "cart-api"})
    assert r["items"] == [] and r["notes"] == ["no targets registered"]


def test_service_without_load_balancer(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api", with_lb=False)))
    r = run("get_target_health", {"service": "cart-api"})
    assert r["items"] == [] and "not registered" in r["notes"][0]


def test_target_health_access_denied(run, stubs):
    stubs.add("ecs", "describe_services", services_response(service_record("cart-api")))
    stubs.add("elbv2", "describe_target_groups", _groups())
    stubs.error("elbv2", "describe_target_health", "AccessDenied", "not authorized", 403)
    r = run("get_target_health", {"service": "cart-api"})
    assert "elasticloadbalancing:DescribeTargetHealth" in r["error"]["hint"]
