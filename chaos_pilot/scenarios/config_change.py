import time
from typing import Callable

from botocore.exceptions import ClientError

from chaos_pilot.core.aws import make_client
from chaos_pilot.incidents.models import CheckResult, Signal, VerificationResult
from chaos_pilot.remediation.engine import RemediationContext
from chaos_pilot.remediation.executors import ingress_permission, restore_ingress_rule
from chaos_pilot.scenarios.base import Detection, Injection


class ConfigChangeScenario:
    """Removes the rule that lets the ALB reach the ECS tasks, so it can be restored.

    This mimics a bad network change. Restoring a security-group rule needs
    human approval under the default policy.
    """

    name = "config_change"

    def __init__(
        self,
        cluster: str,
        service: str,
        target_group_arn: str,
        ecs_security_group_id: str,
        alb_security_group_id: str,
        port: int = 80,
        ec2_client=None,
        ecs_client=None,
        elbv2_client=None,
        detect_timeout: float = 600,
        verify_timeout: float = 600,
        poll_interval: float = 15,
        cleanup_verify_timeout: float = 30,
        cleanup_verify_interval: float = 5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cluster = cluster
        self.service = service
        self.target_group_arn = target_group_arn
        self.ecs_security_group_id = ecs_security_group_id
        self.alb_security_group_id = alb_security_group_id
        self.port = port
        self.ec2 = ec2_client or make_client("ec2")
        self.ecs = ecs_client or make_client("ecs")
        self.elbv2 = elbv2_client or make_client("elbv2")
        self.detect_timeout = detect_timeout
        self.verify_timeout = verify_timeout
        self.poll_interval = poll_interval
        self.cleanup_verify_timeout = cleanup_verify_timeout
        self.cleanup_verify_interval = cleanup_verify_interval
        self.sleep = sleep
        self.clock = clock
        # Set by Pipeline.run; when set, polling aborts on the kill switch.
        self.abort_guard = None
        self.rule_removed = False
        # Captured from AWS just before the rule is removed, so the restore is exact.
        self.known_good_rule_captured = False
        self.rule_description: str | None = None

    # --- helpers -----------------------------------------------------------

    @property
    def _permission(self) -> dict:
        return ingress_permission(self.alb_security_group_id, self.port)

    def _find_rule(self) -> dict | None:
        """The ALB-to-ECS source pair as AWS has it now, or None if the rule is missing."""
        group = self.ec2.describe_security_groups(
            GroupIds=[self.ecs_security_group_id]
        )["SecurityGroups"][0]
        for permission in group.get("IpPermissions", []):
            if (
                permission.get("IpProtocol") == "tcp"
                and permission.get("FromPort") == self.port
                and permission.get("ToPort") == self.port
            ):
                for pair in permission.get("UserIdGroupPairs", []):
                    if pair.get("GroupId") == self.alb_security_group_id:
                        return pair
        return None

    def _rule_present(self) -> bool:
        return self._find_rule() is not None

    def _target_health(self) -> dict[str, int]:
        response = self.elbv2.describe_target_health(
            TargetGroupArn=self.target_group_arn
        )
        counts: dict[str, int] = {}
        for target in response["TargetHealthDescriptions"]:
            state = target["TargetHealth"]["State"]
            counts[state] = counts.get(state, 0) + 1
        return counts

    def _service(self) -> dict:
        return self.ecs.describe_services(
            cluster=self.cluster, services=[self.service]
        )["services"][0]

    def _poll(self, check: Callable[[], bool], timeout: float) -> bool:
        deadline = self.clock() + timeout
        while True:
            if self.abort_guard is not None:
                self.abort_guard.checkpoint("polling loop")
            if check():
                return True
            if self.clock() >= deadline:
                return False
            if self.abort_guard is not None:
                self.abort_guard.pause(self.poll_interval, "polling loop")
            else:
                self.sleep(self.poll_interval)

    def _restore_rule(self):
        restore_ingress_rule(
            self.ec2,
            self.ecs_security_group_id,
            self.alb_security_group_id,
            self.port,
            self.rule_description,
        )
        self.rule_removed = False

    # --- scenario steps ----------------------------------------------------

    def _rule_identity(self) -> dict:
        return {
            "security_group_id": self.ecs_security_group_id,
            "protocol": "tcp",
            "port": self.port,
            "source_security_group_id": self.alb_security_group_id,
        }

    def pre_injection_state(self) -> dict:
        if not self.known_good_rule_captured:
            return {}
        return {**self._rule_identity(), "description": self.rule_description}

    def inject(self) -> Injection:
        known_good = self._find_rule()
        if known_good is None:
            raise RuntimeError(
                "The ALB-to-ECS rule is already missing; refusing to start "
                "from an unknown state"
            )
        self.rule_description = known_good.get("Description")
        self.known_good_rule_captured = True
        try:
            self.ec2.revoke_security_group_ingress(
                GroupId=self.ecs_security_group_id,
                IpPermissions=[self._permission],
            )
        except ClientError as error:
            # A retry after a timed-out call that was applied finds the rule gone. The
            # rule was confirmed present above; accept NotFound only if it is now absent.
            if error.response["Error"]["Code"] != "InvalidPermission.NotFound":
                raise
            if self._rule_present():
                raise
        self.rule_removed = True
        return Injection(
            f"Removed tcp/{self.port} from {self.alb_security_group_id} "
            f"on {self.ecs_security_group_id}",
            {"type": "security_group_rule_removed", **self._rule_identity()},
        )

    def detect(self) -> Detection:
        latest: list[Signal] = []

        def incident_present() -> bool:
            nonlocal latest
            health = self._target_health()
            rule_present = self._rule_present()
            latest = [
                Signal("alb", "unhealthy_targets", health.get("unhealthy", 0)),
                Signal("alb", "healthy_targets", health.get("healthy", 0)),
                Signal("ec2", "alb_ingress_rule_present", rule_present),
                Signal("ec2", "security_group_id", self.ecs_security_group_id),
                Signal("ecs", "revision_changed", False),
            ]
            return health.get("unhealthy", 0) > 0

        found = self._poll(incident_present, self.detect_timeout)
        return Detection(incident_found=found, signals=latest)

    def remediation_context(self) -> RemediationContext:
        return RemediationContext(
            security_group_id=self.ecs_security_group_id,
            source_security_group_id=self.alb_security_group_id,
            port=self.port,
            known_good_rule_captured=self.known_good_rule_captured,
            rule_description=self.rule_description,
        )

    def verify(self) -> VerificationResult:
        checks: tuple[CheckResult, ...] = ()

        def recovered() -> bool:
            nonlocal checks
            health = self._target_health()
            service = self._service()
            desired = service["desiredCount"]
            checks = (
                CheckResult("alb_ingress_rule_present", self._rule_present()),
                CheckResult(
                    "running_tasks_match_desired",
                    service.get("runningCount") == desired,
                    f"{service.get('runningCount')}/{desired}",
                ),
                CheckResult(
                    "alb_targets_healthy",
                    health.get("healthy", 0) >= desired and set(health) == {"healthy"},
                    str(health),
                ),
            )
            return all(c.passed for c in checks)

        self._poll(recovered, self.verify_timeout)
        return VerificationResult(checks=checks)

    def note_remediation(self, action: str) -> None:
        # Called only after the executor succeeded: the rule is back, so cleanup must not
        # re-add it. Any other outcome leaves rule_removed True and cleanup re-adds as before.
        if action == "restore_security_group_rule":
            self.rule_removed = False

    def cleanup(self) -> str | None:
        # Only restore a rule that was confirmed present before injection; otherwise this
        # would add a rule the scenario never removed. Returns the reason if skipped.
        if not self.known_good_rule_captured:
            return "rule was not present before injection"
        # Never leave the service cut off from the load balancer.
        if self.rule_removed or not self._rule_present():
            self._restore_rule()
        return None

    def verify_cleanup(self) -> CheckResult:
        # Read-only: the exact ALB-to-ECS rule is present again according to describe.
        if not self.known_good_rule_captured:
            return CheckResult("cleanup_reverted", True, "nothing was captured, nothing changed")

        deadline = self.clock() + self.cleanup_verify_timeout
        while True:
            present = self._rule_present()
            result = CheckResult(
                "cleanup_reverted",
                present,
                f"tcp/{self.port} from {self.alb_security_group_id} on "
                f"{self.ecs_security_group_id} "
                f"{'present' if present else 'still missing'}",
            )
            if present or self.clock() >= deadline:
                return result
            self.sleep(self.cleanup_verify_interval)
