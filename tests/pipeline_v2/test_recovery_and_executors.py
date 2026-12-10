"""verify/recovery.py and the v2 executors (ForceNewDeployment, ScaleServiceUp)."""
from datetime import timedelta

import pytest

from chaos_pilot.core.config import VerifySettings, load_config
from chaos_pilot.remediation.engine import PreconditionFailed, RemediationContext
from chaos_pilot.remediation.executors import ForceNewDeployment, ScaleServiceUp
from chaos_pilot.verify.recovery import RecoveryChecker
from tests.evidence.conftest import CLUSTER, END
from tests.evidence.data import LB_ARN, service_record, services_response, tg_arn
from tests.pipeline_v2.conftest import FakeEcs, write_config

SERVICE = "payments-api"


def _groups():
    return {"TargetGroups": [{"TargetGroupArn": tg_arn(SERVICE), "Port": 8000,
                              "TargetGroupName": f"{CLUSTER}-{SERVICE}", "Protocol": "HTTP",
                              "LoadBalancerArns": [LB_ARN]}]}


def _one_check(stubs, *, running=2, desired=2, states=("healthy", "healthy"), errors_5xx=0.0,
               fail_health=False):
    stubs.add("ecs", "describe_services", services_response(
        service_record(SERVICE, running=running, desired=desired)))
    stubs.add("ecs", "describe_services", services_response(service_record(SERVICE)))
    if fail_health:
        stubs.error("elbv2", "describe_target_groups", "AccessDenied", "no", 403)
    else:
        stubs.add("elbv2", "describe_target_groups", _groups())
        stubs.add("elbv2", "describe_target_health", {"TargetHealthDescriptions": [
            {"Target": {"Id": f"10.0.1.{i}", "Port": 8000}, "TargetHealth": {"State": s}}
            for i, s in enumerate(states)]})
    stubs.add("ecs", "describe_services", services_response(service_record(SERVICE)))
    stubs.add("elbv2", "describe_target_groups", _groups())
    stubs.add("cloudwatch", "get_metric_data", {"MetricDataResults": [{
        "Id": "m0", "Label": "Sum", "StatusCode": "Complete",
        "Timestamps": [END - timedelta(minutes=1)], "Values": [errors_5xx]}]})


class Clock:
    def __init__(self):
        self.now = END

    def __call__(self):
        return self.now


def _checker(tmp_path, aws, audit, clock, **settings):
    config = load_config(write_config(tmp_path))
    sleeps = []

    def sleeper(seconds):
        sleeps.append(seconds)
        clock.now += timedelta(seconds=seconds)
    checker = RecoveryChecker(config, aws, audit, settings=VerifySettings(**settings),
                              clock=clock, sleeper=sleeper)
    return checker, sleeps


def test_all_checks_pass(tmp_path, aws, audit, stubs):
    checker, _ = _checker(tmp_path, aws, audit, Clock())
    _one_check(stubs)
    result = checker.check_once("staging", SERVICE)
    assert result.passed
    assert [c.name for c in result.checks] == ["running == desired", "targets healthy",
                                               "ALB 5xx low"]


@pytest.mark.parametrize("kwargs, failing", [
    ({"running": 1}, "running == desired"),
    ({"states": ("healthy", "unhealthy")}, "targets healthy"),
    ({"states": ()}, "targets healthy"),
    ({"errors_5xx": 40.0}, "ALB 5xx low"),
    ({"fail_health": True}, "targets healthy"),
])
def test_each_check_can_fail(tmp_path, aws, audit, stubs, kwargs, failing):
    checker, _ = _checker(tmp_path, aws, audit, Clock())
    _one_check(stubs, **kwargs)
    result = checker.check_once("staging", SERVICE)
    assert not result.passed
    assert [c.name for c in result.checks if not c.passed] == [failing]


def test_checks_must_hold_for_the_hold_period(tmp_path, aws, audit, stubs):
    clock = Clock()
    checker, sleeps = _checker(tmp_path, aws, audit, clock, hold_seconds=60, poll_seconds=30,
                               timeout_seconds=600)
    _one_check(stubs, running=1)   # t=0 fails
    _one_check(stubs)              # t=30 passes, hold starts
    _one_check(stubs)              # t=60
    _one_check(stubs)              # t=90 held 60 s
    result = checker.verify("staging", SERVICE)
    assert result.passed and sleeps == [30, 30, 30]


def test_gives_up_after_the_timeout(tmp_path, aws, audit, stubs):
    clock = Clock()
    checker, sleeps = _checker(tmp_path, aws, audit, clock, hold_seconds=30, poll_seconds=30,
                               timeout_seconds=60)
    for _ in range(3):
        _one_check(stubs, errors_5xx=99.0)
    result = checker.verify("staging", SERVICE)
    assert not result.passed and sleeps == [30, 30]


# ---- executors -----------------------------------------------------------------------------

CTX = dict(cluster=CLUSTER, service=SERVICE)


def test_force_new_deployment():
    ecs = FakeEcs()
    executor = ForceNewDeployment(ecs)
    executor.check_preconditions(RemediationContext(**CTX))
    assert "new deployment" in executor.execute(RemediationContext(**CTX))
    assert ecs.updates == [{**CTX, "forceNewDeployment": True}]


def test_force_new_deployment_needs_an_active_service():
    with pytest.raises(PreconditionFailed, match="not ACTIVE"):
        ForceNewDeployment(FakeEcs(status="DRAINING")).check_preconditions(
            RemediationContext(**CTX))


def test_scale_up_within_limits():
    ecs = FakeEcs(desired=3)
    executor = ScaleServiceUp(ecs, max_increase=2, max_desired=6)
    ctx = RemediationContext(**CTX, desired_count=3, increase=1)
    executor.check_preconditions(ctx)
    assert executor.execute(ctx) == f"Scaled {SERVICE} from 3 to 4 tasks"
    assert ecs.updates == [{**CTX, "desiredCount": 4}]


@pytest.mark.parametrize("live, desired, increase, message", [
    (3, 3, 3, "outside 1..2"),
    (6, 6, 1, "exceeds the limit of 6"),
    (4, 3, 1, "desired count is now 4"),
    (3, None, 1, "no current desired count"),
])
def test_scale_up_refusals(live, desired, increase, message):
    executor = ScaleServiceUp(FakeEcs(desired=live), max_increase=2, max_desired=6)
    with pytest.raises(PreconditionFailed, match=message):
        executor.check_preconditions(
            RemediationContext(**CTX, desired_count=desired, increase=increase))
