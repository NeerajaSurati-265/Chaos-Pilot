"""For every tool: AWS failures come back as {error: {code, message, hint}} (never an
exception), AccessDenied names the IAM action, and services outside the scope are refused
before any AWS call."""
import json

import pytest

from chaos_pilot.evidence.tools import REGISTRY

# tool -> (args, first AWS call it makes, the IAM action that call needs)
FIRST_CALL = {
    "list_services": ({}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_service_events": ({"service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_stopped_tasks": ({"service": "cart-api"}, ("ecs", "list_tasks"), "ecs:ListTasks"),
    "get_recent_deployments": ({"service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "diff_task_definitions": ({"service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_logs": ({"service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_metrics": ({"service": "cart-api", "metric": "cpu"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_alarm_history": ({}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_target_health": ({"service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "describe_security_group_rules": ({"service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "check_path": ({"from_service": "frontend", "to_service": "cart-api"}, ("ecs", "describe_services"), "ecs:DescribeServices"),
    "get_recent_changes": ({}, ("ecs", "describe_services"), "ecs:DescribeServices"),
}

# Tools that take a service, and the argument that names it.
SERVICE_ARG = {
    "get_service_events": "service", "get_stopped_tasks": "service",
    "get_recent_deployments": "service", "diff_task_definitions": "service",
    "get_logs": "service", "get_metrics": "service", "get_target_health": "service",
    "describe_security_group_rules": "service", "check_path": "to_service",
}


def test_every_tool_is_covered():
    assert set(FIRST_CALL) == set(REGISTRY.names())


@pytest.mark.parametrize("tool", sorted(FIRST_CALL))
@pytest.mark.parametrize("code", ["AccessDeniedException", "AccessDenied"])
def test_access_denied_is_data_with_the_missing_permission(run, stubs, tool, code):
    args, (service, operation), action = FIRST_CALL[tool]
    stubs.error(service, operation, code, "User is not authorized", 400)
    result = run(tool, args)
    assert result["error"]["code"] == "AccessDenied"
    assert action in result["error"]["hint"]
    assert "items" not in result and "data" not in result
    assert result["untrusted"] is True


@pytest.mark.parametrize("tool", sorted(FIRST_CALL))
def test_throttling_is_data(run, stubs, tool):
    args, (service, operation), _ = FIRST_CALL[tool]
    stubs.error(service, operation, "ThrottlingException", "Rate exceeded")
    result = run(tool, args)
    assert result["error"]["code"] == "Throttled" and "try again" in result["error"]["hint"]


@pytest.mark.parametrize("tool", sorted(SERVICE_ARG))
def test_out_of_scope_service_is_refused_without_any_aws_call(run, stubs, tool):
    args = dict(FIRST_CALL[tool][0])
    args[SERVICE_ARG[tool]] = "billing-api"
    result = run(tool, args)
    assert result["error"]["code"] == "OutOfScope"
    assert "cart-api" in result["error"]["hint"]
    assert stubs.created == []


def test_check_path_source_out_of_scope(run, stubs):
    result = run("check_path", {"from_service": "billing-api", "to_service": "cart-api"})
    assert result["error"]["code"] == "OutOfScope" and stubs.created == []


@pytest.mark.parametrize("code, expected", [
    ("ClusterNotFoundException", "NotFound"),
    ("ServerException", "AwsError"),
])
def test_other_aws_errors(run, stubs, code, expected):
    stubs.error("ecs", "describe_services", code, "boom", 400)
    assert run("list_services")["error"]["code"] == expected


def test_error_messages_are_redacted(run, stubs):
    stubs.error("ecs", "describe_services", "AccessDeniedException",
                "User arn:aws:iam::123456789012:user/dev with key AKIAIOSFODNN7EXAMPLE denied")
    dumped = json.dumps(run("list_services"))
    assert "AKIAIOSFODNN7EXAMPLE" not in dumped
