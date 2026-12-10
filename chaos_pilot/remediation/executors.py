from botocore.exceptions import ClientError

from chaos_pilot.core.aws import make_client
from chaos_pilot.remediation.engine import PreconditionFailed, RemediationContext


def _require(context: RemediationContext, *fields: str):
    missing = [name for name in fields if not getattr(context, name)]
    if missing:
        raise RuntimeError(f"Not recorded before injection: {', '.join(missing)}")


def ingress_permission(
    source_security_group_id: str, port: int, description: str | None = None
) -> dict:
    pair = {"GroupId": source_security_group_id}
    if description:
        pair["Description"] = description
    return {
        "IpProtocol": "tcp",
        "FromPort": port,
        "ToPort": port,
        "UserIdGroupPairs": [pair],
    }


def restore_ingress_rule(
    ec2,
    security_group_id: str,
    source_security_group_id: str,
    port: int,
    description: str | None = None,
):
    try:
        ec2.authorize_security_group_ingress(
            GroupId=security_group_id,
            IpPermissions=[ingress_permission(source_security_group_id, port, description)],
        )
    except ClientError as error:
        # Already there means the desired state holds.
        if error.response["Error"]["Code"] != "InvalidPermission.Duplicate":
            raise


class RollbackToPreviousRevision:
    """Puts the service back on the task definition it ran before injection."""

    action = "rollback_to_previous_revision"

    def __init__(self, ecs_client=None):
        self._ecs = ecs_client

    @property
    def ecs(self):
        # Created on first use, so wiring the engine needs no AWS credentials.
        if self._ecs is None:
            self._ecs = make_client("ecs")
        return self._ecs

    def check_preconditions(self, context: RemediationContext) -> None:
        _require(context, "cluster", "service", "known_good_task_definition")
        if not context.known_good_was_healthy:
            raise PreconditionFailed(
                f"{context.known_good_task_definition} was not recorded as healthy before injection"
            )
        revision = self.ecs.describe_task_definition(
            taskDefinition=context.known_good_task_definition
        )["taskDefinition"]
        if revision.get("status") != "ACTIVE":
            raise PreconditionFailed(
                f"{context.known_good_task_definition} is {revision.get('status')}, not ACTIVE"
            )
        response = self.ecs.describe_services(
            cluster=context.cluster, services=[context.service]
        )
        services = response.get("services", [])
        if not services or services[0].get("status") != "ACTIVE":
            raise PreconditionFailed(f"Service {context.service} is not ACTIVE")

    def execute(self, context: RemediationContext) -> str:
        _require(context, "cluster", "service", "known_good_task_definition")
        self.ecs.update_service(
            cluster=context.cluster,
            service=context.service,
            taskDefinition=context.known_good_task_definition,
        )
        return f"Rolled back to {context.known_good_task_definition}"


class RestoreSecurityGroupRule:
    """Re-adds the exact ingress rule that was removed."""

    action = "restore_security_group_rule"

    def __init__(self, ec2_client=None):
        self._ec2 = ec2_client

    @property
    def ec2(self):
        if self._ec2 is None:
            self._ec2 = make_client("ec2")
        return self._ec2

    def check_preconditions(self, context: RemediationContext) -> None:
        _require(context, "security_group_id", "source_security_group_id", "port")
        if not context.known_good_rule_captured:
            raise PreconditionFailed(
                "The known-good ingress rule was not captured before injection"
            )
        # Raises InvalidGroup.NotFound (a FAILED result) if either group is gone.
        found = self.ec2.describe_security_groups(
            GroupIds=[context.security_group_id, context.source_security_group_id]
        )["SecurityGroups"]
        if len(found) != 2:
            raise PreconditionFailed("Target or source security group does not exist")

    def execute(self, context: RemediationContext) -> str:
        _require(context, "security_group_id", "source_security_group_id", "port")
        restore_ingress_rule(
            self.ec2,
            context.security_group_id,
            context.source_security_group_id,
            context.port,
            context.rule_description,
        )
        return (
            f"Restored tcp/{context.port} from {context.source_security_group_id} "
            f"on {context.security_group_id}"
        )


def _active_service(ecs, context: RemediationContext) -> dict:
    services = ecs.describe_services(cluster=context.cluster, services=[context.service]).get(
        "services", [])
    if not services or services[0].get("status") != "ACTIVE":
        raise PreconditionFailed(f"Service {context.service} is not ACTIVE")
    return services[0]


class ForceNewDeployment:
    """Replaces the service's tasks with fresh ones on the same task definition (v2 M5)."""

    action = "force_new_deployment"

    def __init__(self, ecs_client=None, region: str | None = None):
        self._ecs = ecs_client
        self._region = region

    @property
    def ecs(self):
        if self._ecs is None:
            self._ecs = make_client("ecs", region_name=self._region)
        return self._ecs

    def check_preconditions(self, context: RemediationContext) -> None:
        _require(context, "cluster", "service")
        _active_service(self.ecs, context)

    def execute(self, context: RemediationContext) -> str:
        _require(context, "cluster", "service")
        self.ecs.update_service(cluster=context.cluster, service=context.service,
                                forceNewDeployment=True)
        return f"Started a new deployment of {context.service}"


class ScaleServiceUp:
    """Raises desiredCount by a bounded amount (v2 M5). Refuses when the live desired count is
    no longer the one the plan (and the approval) was based on."""

    action = "scale_service_up"

    def __init__(self, ecs_client=None, region: str | None = None, *, max_increase: int = 2,
                 max_desired: int = 6):
        self._ecs = ecs_client
        self._region = region
        self.max_increase = max_increase
        self.max_desired = max_desired

    @property
    def ecs(self):
        if self._ecs is None:
            self._ecs = make_client("ecs", region_name=self._region)
        return self._ecs

    def _bounds(self, context: RemediationContext) -> int:
        if context.desired_count is None or context.increase is None:
            raise PreconditionFailed("The plan has no current desired count or increase")
        if not 1 <= context.increase <= self.max_increase:
            raise PreconditionFailed(f"increase {context.increase} is outside 1..{self.max_increase}")
        target = context.desired_count + context.increase
        if target > self.max_desired:
            raise PreconditionFailed(f"{target} tasks exceeds the limit of {self.max_desired}")
        return target

    def check_preconditions(self, context: RemediationContext) -> None:
        _require(context, "cluster", "service")
        self._bounds(context)
        live = _active_service(self.ecs, context).get("desiredCount")
        if live != context.desired_count:
            raise PreconditionFailed(
                f"{context.service} desired count is now {live}, the plan was based on "
                f"{context.desired_count}; propose the fix again")

    def execute(self, context: RemediationContext) -> str:
        _require(context, "cluster", "service")
        target = self._bounds(context)
        self.ecs.update_service(cluster=context.cluster, service=context.service,
                                desiredCount=target)
        return f"Scaled {context.service} from {context.desired_count} to {target} tasks"
