"""Small read helpers shared by the evidence tools (all calls go through ReadOnlyAws)."""
from datetime import datetime

from chaos_pilot.evidence.errors import EvidenceError


def iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def tail(arn: str | None) -> str | None:
    """Last path element of an ARN: task id, 'family:revision', ..."""
    return arn.rsplit("/", 1)[-1] if arn else arn


def family_revision(task_definition_arn: str) -> tuple[str, int]:
    family, revision = tail(task_definition_arn).rsplit(":", 1)
    return family, int(revision)


def describe_service(aws, scope, service: str) -> dict:
    """The ECS service record for an in-scope service. EvidenceError if it does not exist."""
    scope.require_service(service)
    response = aws.call("ecs", "describe_services", cluster=scope.cluster, services=[service])
    for record in response.get("services", []):
        if record.get("serviceName") == service and record.get("status") != "INACTIVE":
            return record
    raise EvidenceError(
        "NotFound",
        f"Service '{service}' was not found in cluster '{scope.cluster}'",
        "It is configured in chaos-pilot.yaml but does not exist (or is inactive) in AWS.",
    )


def describe_services(aws, scope, services) -> list[dict]:
    """Records for several in-scope services (ECS allows 10 per call). Missing ones are skipped."""
    names = list(services)
    found = []
    for i in range(0, len(names), 10):
        response = aws.call("ecs", "describe_services", cluster=scope.cluster,
                            services=names[i:i + 10])
        found += [s for s in response.get("services", []) if s.get("status") != "INACTIVE"]
    return found


def task_definition(aws, ref: str) -> dict:
    return aws.call("ecs", "describe_task_definition", taskDefinition=ref)["taskDefinition"]


def service_container(task_def: dict, service: dict) -> dict:
    """The service's main container: the one its load balancer targets, else one named like
    the service, else the first."""
    containers = task_def.get("containerDefinitions", [])
    wanted = [lb.get("containerName") for lb in service.get("loadBalancers", [])]
    wanted.append(service.get("serviceName"))
    for name in wanted:
        for c in containers:
            if c.get("name") == name:
                return c
    if not containers:
        raise EvidenceError("NotFound", "The task definition has no containers")
    return containers[0]


def target_group_arns(service: dict) -> list[str]:
    return [lb["targetGroupArn"] for lb in service.get("loadBalancers", [])
            if lb.get("targetGroupArn")]


def security_groups(service: dict) -> list[str]:
    net = service.get("networkConfiguration", {}).get("awsvpcConfiguration", {})
    return list(net.get("securityGroups", []))
