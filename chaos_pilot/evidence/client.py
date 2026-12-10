"""ReadOnlyAws: the only way evidence tools reach AWS.

Read-only is enforced here, before any client exists: call() accepts an operation only if
its name starts with describe_/list_/get_/filter_/lookup_ AND it is on ALLOWED_OPERATIONS.
Anything else raises NotReadOnly without creating a client or sending a request. Clients
come from core/aws.make_client (bounded timeouts and retries) unless a test passes in a
factory. Pagination is manual (NextToken) with a page cap, so no paginator object, which is
outside the allow-list, is ever used.

ALLOWED_OPERATIONS maps each operation to the IAM action it needs. tests/evidence/
test_readonly.py checks every one is granted by deploy/customer-role/readonly.yaml.
"""
from typing import Callable, Iterator

from botocore.exceptions import BotoCoreError, ClientError

from chaos_pilot.core.aws import make_client

READ_PREFIXES = ("describe_", "list_", "get_", "filter_", "lookup_")

ALLOWED_OPERATIONS: dict[tuple[str, str], str] = {
    ("ecs", "describe_services"): "ecs:DescribeServices",
    ("ecs", "list_tasks"): "ecs:ListTasks",
    ("ecs", "describe_tasks"): "ecs:DescribeTasks",
    ("ecs", "list_task_definitions"): "ecs:ListTaskDefinitions",
    ("ecs", "describe_task_definition"): "ecs:DescribeTaskDefinition",
    ("logs", "filter_log_events"): "logs:FilterLogEvents",
    ("cloudwatch", "get_metric_data"): "cloudwatch:GetMetricData",
    ("cloudwatch", "describe_alarms"): "cloudwatch:DescribeAlarms",
    ("cloudwatch", "describe_alarm_history"): "cloudwatch:DescribeAlarmHistory",
    ("elbv2", "describe_target_groups"): "elasticloadbalancing:DescribeTargetGroups",
    ("elbv2", "describe_target_health"): "elasticloadbalancing:DescribeTargetHealth",
    ("elbv2", "describe_load_balancers"): "elasticloadbalancing:DescribeLoadBalancers",
    ("elbv2", "describe_listeners"): "elasticloadbalancing:DescribeListeners",
    ("ec2", "describe_security_groups"): "ec2:DescribeSecurityGroups",
    ("cloudtrail", "lookup_events"): "cloudtrail:LookupEvents",
}

DEFAULT_MAX_PAGES = 5

ClientFactory = Callable[[str, str], object]  # (service, region) -> boto3 client


class NotReadOnly(Exception):
    """An evidence tool tried to call something that is not an allow-listed read."""


class AwsCallFailed(Exception):
    """An allowed read failed in AWS (or never reached it). Carries what the hint needs."""

    def __init__(self, service: str, operation: str, iam_action: str, code: str, message: str):
        super().__init__(f"{iam_action}: {code}: {message}")
        self.service = service
        self.operation = operation
        self.iam_action = iam_action
        self.code = code
        self.message = message


def _default_factory(service: str, region: str):
    return make_client(service, region_name=region)


def check_allowed(service: str, operation: str) -> str:
    """The IAM action for an allowed read; NotReadOnly for anything else."""
    if not operation.startswith(READ_PREFIXES) or (service, operation) not in ALLOWED_OPERATIONS:
        raise NotReadOnly(f"{service}.{operation} is not an allow-listed read-only operation")
    return ALLOWED_OPERATIONS[(service, operation)]


class ReadOnlyAws:
    def __init__(self, region: str, client_factory: ClientFactory = _default_factory):
        self.region = region
        self._factory = client_factory
        self._clients: dict[tuple[str, str], object] = {}
        self.calls: list[tuple[str, str]] = []  # (service, operation), for tests and audit

    def _client(self, service: str, region: str):
        key = (service, region)
        if key not in self._clients:
            self._clients[key] = self._factory(service, region)
        return self._clients[key]

    def call(self, service: str, operation: str, *, region: str | None = None, **params) -> dict:
        iam_action = check_allowed(service, operation)
        client = self._client(service, region or self.region)
        self.calls.append((service, operation))
        try:
            return getattr(client, operation)(**params)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            raise AwsCallFailed(service, operation, iam_action,
                                error.get("Code", "Unknown"), error.get("Message", str(exc))) from exc
        except BotoCoreError as exc:
            raise AwsCallFailed(service, operation, iam_action, "AwsUnavailable", str(exc)) from exc

    def pages(
        self,
        service: str,
        operation: str,
        *,
        token_in: str = "NextToken",
        token_out: str = "NextToken",
        max_pages: int = DEFAULT_MAX_PAGES,
        region: str | None = None,
        **params,
    ) -> Iterator[dict]:
        """Yield up to max_pages responses. The last yielded response keeps its next token,
        so callers can tell that more data exists."""
        token = None
        for _ in range(max_pages):
            request = dict(params)
            if token:
                request[token_in] = token
            response = self.call(service, operation, region=region, **request)
            yield response
            token = response.get(token_out)
            if not token:
                return
