"""Demo data for the v2 dashboard (CHAOS_PILOT_V2=true + CHAOS_PILOT_DEMO_DATA=true).

The real pipeline v2, policy v2, approvals, file kill switch and JSON incident store run
unchanged; only the edges are canned: a scripted investigator (no LLM), an in-memory fake
ECS behind the read-only evidence client (no AWS), fake executor clients and an instant
recovery check. Demo incidents live in <data_dir>/demo, apart from real ones.

Two canned problems: a description mentioning "slow" gets a scale-up of checkout-api;
anything else gets a fresh deployment of payments-api.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from chaos_pilot.agent.findings import Findings
from chaos_pilot.agent.investigator import InvestigationResult, TraceEntry
from chaos_pilot.core.config import Environment, load_config
from chaos_pilot.core.killswitch import FileKillSwitch
from chaos_pilot.core.v2_runtime import V2Runtime, assemble_v2_runtime
from chaos_pilot.evidence.client import ReadOnlyAws
from chaos_pilot.evidence.registry import run_tool
from chaos_pilot.incidents.models import CheckResult, VerificationResult

DEMO_ENV = "staging"
DEMO_CLUSTER = "shopease-staging"
DEMO_REGION = "ap-south-1"
DEMO_SERVICES = ("frontend", "catalog-api", "cart-api", "checkout-api", "payments-api")


class DemoEcs:
    """In-memory ECS: describe_services / describe_task_definition / update_service."""

    def __init__(self):
        self.state = {s: {"desired": 2, "running": 2} for s in DEMO_SERVICES}
        self.state["payments-api"]["running"] = 0
        self.updates = []

    def _record(self, name):
        st = self.state[name]
        td = f"arn:aws:ecs:{DEMO_REGION}:123456789012:task-definition/{DEMO_CLUSTER}-{name}:7"
        when = datetime.now(timezone.utc) - timedelta(hours=3)
        return {
            "serviceName": name, "status": "ACTIVE", "desiredCount": st["desired"],
            "runningCount": st["running"], "pendingCount": 0, "launchType": "FARGATE",
            "taskDefinition": td, "events": [],
            "deployments": [{"id": "ecs-svc/1", "status": "PRIMARY", "taskDefinition": td,
                             "desiredCount": st["desired"], "runningCount": st["running"],
                             "pendingCount": 0, "failedTasks": 0, "createdAt": when,
                             "updatedAt": when, "rolloutState": "COMPLETED",
                             "rolloutStateReason": "ECS deployment completed."}],
        }

    def describe_services(self, cluster, services):
        return {"services": [self._record(s) for s in services if s in self.state],
                "failures": []}

    def describe_task_definition(self, taskDefinition):
        return {"taskDefinition": {"taskDefinitionArn": taskDefinition, "status": "ACTIVE"}}

    def update_service(self, cluster, service, **kwargs):
        self.updates.append({"service": service, **kwargs})
        st = self.state[service]
        if "desiredCount" in kwargs:
            st["desired"] = kwargs["desiredCount"]
        st["running"] = st["desired"]
        return {}


class DemoInvestigator:
    def __init__(self, aws, audit):
        self.aws = aws
        self.audit = audit

    def investigate(self, problem, scope):
        result = run_tool("list_services", {}, scope, aws=self.aws, audit=self.audit)
        trace = [TraceEntry("c1", "list_services", {}, len(result.get("items", [])),
                            bool(result.get("truncated")), None, 1, result)]
        if "slow" in problem.lower():
            data = dict(
                summary="checkout-api is saturated at peak load",
                root_cause="checkout-api runs too few tasks for the current traffic",
                affected_components=["checkout-api"],
                evidence=[{"tool": "list_services", "call_id": "c1",
                           "fact": "checkout-api runs 2 of 2 tasks"}],
                suggested_fix={"action": "scale_service_up", "service": "checkout-api",
                               "reason": "add capacity"},
                customer_impact="checkout is slow at peak")
        else:
            data = dict(
                summary="payments-api has no running tasks",
                root_cause="payments-api tasks stopped and were not replaced",
                affected_components=["payments-api"],
                evidence=[{"tool": "list_services", "call_id": "c1",
                           "fact": "payments-api runs 0 of 2 tasks"}],
                suggested_fix={"action": "force_new_deployment", "service": "payments-api",
                               "reason": "replace the stuck tasks"},
                customer_impact="payments fail at checkout")
        findings = Findings(
            started_at=None, triggering_change={"type": "unknown", "ref": None},
            ruled_out=[{"hypothesis": "network", "why": "other services are healthy"}],
            confidence=0.8, no_fault_found=False, escalate_to_human=False,
            notes=["Demo data: canned investigation, no LLM and no AWS."], **data)
        return InvestigationResult(findings, trace)


class DemoVerifier:
    def __init__(self, ecs):
        self.ecs = ecs

    def verify(self, env, service, guard=None):
        st = self.ecs.state[service]
        ok = st["running"] == st["desired"]
        return VerificationResult((
            CheckResult("running == desired", ok, f"{st['running']}/{st['desired']} running"),
            CheckResult("targets healthy", ok, "demo"),
            CheckResult("ALB 5xx low", ok, "demo"),
        ))


def build_demo_v2_runtime(config_path=None) -> V2Runtime:
    from chaos_pilot.policy.v2 import ActionHistory, PolicyEngine, load_rules
    from chaos_pilot.audit.log import AuditLog
    from chaos_pilot.core.config import V2Safety

    base = load_config(config_path)
    config = replace(
        base, data_dir=base.data_dir / "demo", dry_run=False,
        environments={DEMO_ENV: Environment(DEMO_ENV, "staging", cluster=DEMO_CLUSTER,
                                            services=DEMO_SERVICES, region=DEMO_REGION)})
    kill_switch = FileKillSwitch(config.data_dir)
    history = ActionHistory()
    policy = PolicyEngine(load_rules(config.policy_rules, config), config,
                          kill_switch=kill_switch, history=history)
    safety = V2Safety(config, policy, history, AuditLog(config.audit_log_path))
    ecs = DemoEcs()
    aws = ReadOnlyAws(DEMO_REGION, client_factory=lambda service, region: ecs)
    return assemble_v2_runtime(
        safety, kill_switch,
        investigator_factory=lambda a: DemoInvestigator(a, safety.audit),
        aws_factory=lambda region: aws,
        client_factory=lambda service, region: ecs,
        verifier_factory=lambda a: DemoVerifier(ecs),
        backend="demo", approval_poll_seconds=1.0)
