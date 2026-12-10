"""Pipeline v2 harness: real pipeline, policy v2, approvals, file kill switch and JSON store
under tmp_path; scripted or fake investigator; Stubber for evidence reads; fake ECS/EC2
clients for the executors; fake recovery checker. No network, no sleeping."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from chaos_pilot.agent.findings import Findings
from chaos_pilot.agent.investigator import Budgets, InvestigationResult, Investigator
from chaos_pilot.core.config import build_v2_safety
from chaos_pilot.core.killswitch import FileKillSwitch
from chaos_pilot.core.pipeline_v2 import PipelineV2
from chaos_pilot.incidents.models import CheckResult, VerificationResult
from chaos_pilot.incidents.store import JsonIncidentStore
from chaos_pilot.mcp_server.approvals import ApprovalStore
from tests.agent.conftest import MODEL, findings_input
from tests.evidence.conftest import (  # noqa: F401  (fixtures)
    CLUSTER,
    END,
    REGION,
    SERVICES,
    audit,
    aws,
    no_sleep,
    scope,
    stubs,
)
from tests.evidence.data import service_record, services_response

SCALE_HINT = {"action": "scale_service_up", "service": "payments-api", "reason": "too few tasks"}


class FakeEcs:
    def __init__(self, desired=2, status="ACTIVE"):
        self.desired = desired
        self.status = status
        self.updates: list[dict] = []

    def describe_services(self, cluster, services):
        return {"services": [{"serviceName": services[0], "status": self.status,
                              "desiredCount": self.desired}]}

    def describe_task_definition(self, taskDefinition):
        return {"taskDefinition": {"taskDefinitionArn": taskDefinition, "status": "ACTIVE"}}

    def update_service(self, **kwargs):
        self.updates.append(kwargs)
        return {}


class FakeEc2:
    def __init__(self):
        self.authorized: list[dict] = []

    def describe_security_groups(self, GroupIds):
        return {"SecurityGroups": [{"GroupId": g} for g in GroupIds]}

    def authorize_security_group_ingress(self, **kwargs):
        self.authorized.append(kwargs)


class FakeVerifier:
    def __init__(self, passed=True):
        self.passed = passed
        self.calls: list[tuple] = []

    def verify(self, env, service, guard=None):
        self.calls.append((env, service))
        return VerificationResult((CheckResult("running == desired", self.passed, "3/3"),))

    def check_once(self, env, service):
        return self.verify(env, service)


class FakeInvestigator:
    """Returns fixed findings; records exactly what it was given."""

    def __init__(self, calls, **overrides):
        self.calls = calls
        self.overrides = overrides

    def investigate(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.overrides.get("crash"):
            raise RuntimeError("agent exploded")
        data = {k: v for k, v in self.overrides.items() if k != "crash"}
        return InvestigationResult(Findings(**findings_input(**data)), [])


class Notifier:
    def __init__(self):
        self.sent = []

    def notify(self, notification):
        self.sent.append(notification)


class ApprovalClock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@dataclass
class PipelineHarness:
    pipeline: PipelineV2
    store: JsonIncidentStore
    approvals: ApprovalStore
    kill_switch: FileKillSwitch
    safety: object
    ecs: FakeEcs
    ec2: FakeEc2
    verifier: FakeVerifier
    notifier: Notifier
    approval_clock: ApprovalClock
    data_dir: object
    agent_calls: list = field(default_factory=list)
    sleeps: list = field(default_factory=list)
    on_sleep: list = field(default_factory=list)

    def other_kill_switch(self) -> FileKillSwitch:
        return FileKillSwitch(self.data_dir)


def write_config(tmp_path, *, rules=None, dry_run=False):
    config = {
        "data_dir": "data",
        "dry_run": dry_run,
        "environments": {
            "prod": {"tier": "prod", "cluster": "shopease-prod", "services": list(SERVICES),
                     "region": REGION},
            "staging": {"tier": "staging", "cluster": CLUSTER, "services": list(SERVICES),
                        "region": REGION},
        },
    }
    if rules is not None:
        (tmp_path / "rules.yaml").write_text(yaml.safe_dump({"version": 1, "rules": rules}))
        config["policy_rules"] = "rules.yaml"
    path = tmp_path / "chaos-pilot.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


@pytest.fixture
def make_pipeline(tmp_path, aws):
    def make(*, investigator=None, llm=None, rules=None, dry_run=False, verified=True,
             desired=2, **findings):
        path = write_config(tmp_path, rules=rules, dry_run=dry_run)
        data_dir = tmp_path / "data"
        sleeps, on_sleep = [], []

        def sleeper(seconds):
            sleeps.append(seconds)
            if on_sleep:
                on_sleep.pop(0)()
            elif len(sleeps) > 50:
                raise AssertionError("pipeline kept waiting")

        kill_switch = FileKillSwitch(data_dir, sleeper=sleeper)
        safety = build_v2_safety(kill_switch=kill_switch, config_path=path)
        clock = ApprovalClock()
        approvals = ApprovalStore(data_dir, clock=clock, audit=safety.audit)
        store = JsonIncidentStore(data_dir)
        ecs, ec2, verifier, notifier = FakeEcs(desired), FakeEc2(), FakeVerifier(verified), Notifier()
        calls: list = []
        if llm is not None:
            timer = iter(range(0, 100_000)).__next__

            def factory(a):
                return Investigator(llm, a, safety.audit, model=MODEL, effort="high",
                                    budgets=Budgets(), timer=lambda: float(timer()))
        else:
            def factory(a):
                return investigator or FakeInvestigator(calls, **findings)
        pipeline = PipelineV2(
            config=safety.config, policy=safety.policy, history=safety.history,
            audit=safety.audit, store=store, approvals=approvals, kill_switch=kill_switch,
            investigator_factory=factory, aws_factory=lambda region: aws,
            client_factory=lambda service, region: {"ecs": ecs, "ec2": ec2}[service],
            verifier_factory=lambda a: verifier, notifier=notifier, clock=lambda: END,
            approval_poll_seconds=5,
        )
        return PipelineHarness(pipeline, store, approvals, kill_switch, safety, ecs, ec2,
                               verifier, notifier, clock, data_dir, calls, sleeps, on_sleep)
    return make


def stub_list_services(stubs, desired=2, times=1):
    for _ in range(times):
        stubs.add("ecs", "describe_services", services_response(
            *[service_record(s, desired=desired) for s in SERVICES]))
