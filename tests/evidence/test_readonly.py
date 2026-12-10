"""Read-only, enforced twice: ReadOnlyAws refuses non-reads before any client exists, and
a static AST check proves no evidence module calls AWS any other way. Plus: every allowed
operation is granted by the ReadOnly role, and test clients never retry."""
import ast
import fnmatch
from pathlib import Path

import pytest

from chaos_pilot.core.aws import AWS_CONFIG, make_client
from chaos_pilot.evidence.client import ALLOWED_OPERATIONS, READ_PREFIXES, NotReadOnly, ReadOnlyAws
from tests.evidence.conftest import REGION, TEST_CLIENT_CONFIG
from tests.test_iam_templates import allowed_actions, load

EVIDENCE = Path(__file__).resolve().parents[2] / "chaos_pilot" / "evidence"


@pytest.mark.parametrize("service, operation", [
    ("ecs", "update_service"),
    ("ecs", "delete_service"),
    ("ecs", "stop_task"),
    ("ecs", "register_task_definition"),
    ("ec2", "authorize_security_group_ingress"),
    ("ec2", "revoke_security_group_ingress"),
    ("cloudwatch", "put_metric_data"),
    ("cloudwatch", "put_metric_alarm"),
    ("logs", "put_log_events"),
    ("logs", "delete_log_group"),
    ("ecs", "get_paginator"),            # read-looking name, not on the allow-list
    ("ec2", "describe_instances"),        # a read, but not allow-listed
    ("iam", "list_roles"),
])
def test_readonly_aws_refuses_before_any_client(service, operation):
    created = []
    aws = ReadOnlyAws(REGION, client_factory=lambda s, r: created.append(s))
    with pytest.raises(NotReadOnly):
        aws.call(service, operation)
    assert created == [] and aws.calls == []


def test_allow_list_is_reads_only():
    for (service, operation), action in ALLOWED_OPERATIONS.items():
        assert operation.startswith(READ_PREFIXES), operation
        verb = action.split(":", 1)[1]
        assert verb.startswith(("Describe", "List", "Get", "Filter", "Lookup")), action


def test_every_allowed_operation_is_granted_by_the_readonly_role():
    granted = allowed_actions(load("readonly.yaml"))
    for (service, operation), action in ALLOWED_OPERATIONS.items():
        assert any(fnmatch.fnmatchcase(action, pattern) for pattern in granted), \
            f"{service}.{operation} needs {action}, not in deploy/customer-role/readonly.yaml"


def _modules():
    return sorted(p for p in EVIDENCE.glob("*.py"))


def test_only_client_module_creates_aws_clients():
    for path in _modules():
        if path.name == "client.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                assert not any(n.split(".")[0] in ("boto3", "botocore") for n in names), path.name
                assert "make_client" not in names, path.name
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("client", "resource", "get_paginator", "_client"), \
                    f"{path.name}: .{node.attr}"


def test_every_aws_call_is_a_literal_allow_listed_read():
    seen = set()
    for path in _modules():
        if path.name == "client.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            target = node.func.value
            if isinstance(target, ast.Name) and target.id == "aws":
                assert node.func.attr in ("call", "pages"), f"{path.name}: aws.{node.func.attr}"
                service, operation = node.args[:2]
                assert isinstance(service, ast.Constant) and isinstance(operation, ast.Constant), \
                    f"{path.name}:{node.lineno}: service/operation must be literals"
                key = (service.value, operation.value)
                assert key in ALLOWED_OPERATIONS, f"{path.name}:{node.lineno}: {key}"
                seen.add(key)
    assert seen == set(ALLOWED_OPERATIONS), f"allow-listed but unused: {set(ALLOWED_OPERATIONS) - seen}"


def test_test_clients_never_retry_but_production_does(stubs):
    # botocore stores total attempts (first try + retries).
    assert AWS_CONFIG.retries["max_attempts"] == 3
    assert make_client("ecs", region_name=REGION).meta.config.retries["total_max_attempts"] == 4
    test_client = stubs.factory("ecs", REGION)
    assert test_client.meta.config.retries["total_max_attempts"] == 1


def test_one_queued_error_is_exactly_one_call(run, stubs, aws):
    stubs.error("ecs", "describe_services", "ThrottlingException", "Rate exceeded")
    result = run("list_services")
    assert result["error"]["code"] == "Throttled"
    assert aws.calls == [("ecs", "describe_services")]
