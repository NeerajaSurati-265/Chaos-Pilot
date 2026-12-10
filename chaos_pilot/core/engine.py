import os
import threading

from chaos_pilot.core.config import build_v2_safety, v2_enabled
from chaos_pilot.core.killswitch import KillSwitch
from chaos_pilot.core.pipeline import Pipeline
from chaos_pilot.experiments.task_failure import (
    ExperimentNotAllowed,
    TaskFailureExperiment,
)
from chaos_pilot.incidents.models import Incident
from chaos_pilot.incidents.store import IncidentStore
from chaos_pilot.investigator.llm import LLMInvestigator
from chaos_pilot.investigator.rule_based import RuleBasedInvestigator
from chaos_pilot.policy.engine import PolicyEngine
from chaos_pilot.remediation.engine import RemediationEngine
from chaos_pilot.remediation.executors import (
    RestoreSecurityGroupRule,
    RollbackToPreviousRevision,
)
from chaos_pilot.scenarios.bad_deployment import BadDeploymentScenario
from chaos_pilot.scenarios.config_change import ConfigChangeScenario

class CleanupUnverified(Exception):
    """New starts are refused: the last incident's cleanup could not be verified."""


class AcknowledgeRefused(Exception):
    """The acknowledge call does not apply to that incident."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status  # HTTP status the API should use


DEFAULT_CLUSTER_NAME = "chaos-pilot-cluster"
DEFAULT_SERVICE_NAME = "chaos-pilot-service"


def experiments_enabled() -> bool:
    # Kill switch: experiments are refused unless explicitly enabled.
    return os.getenv("CHAOS_PILOT_EXPERIMENTS_ENABLED", "false").lower() == "true"


def build_investigator(actions: list[str]):
    """CHAOS_PILOT_INVESTIGATOR=llm uses Claude (needs ANTHROPIC_API_KEY); default is rules."""
    rules = RuleBasedInvestigator()
    if os.getenv("CHAOS_PILOT_INVESTIGATOR", "rules").lower() == "llm":
        return LLMInvestigator(allowed_actions=actions, fallback=rules)
    return rules


class ChaosEngine:

    def __init__(
        self,
        task_failure: TaskFailureExperiment | None = None,
        pipeline: Pipeline | None = None,
        scenario_factories: dict | None = None,
        gate=None,
        policy: PolicyEngine | None = None,
    ):
        # The env gate unless the demo engine passes its own.
        self._experiments_enabled = gate or experiments_enabled
        self.cluster = os.getenv("CHAOS_PILOT_CLUSTER", DEFAULT_CLUSTER_NAME)
        self.service = os.getenv("CHAOS_PILOT_SERVICE", DEFAULT_SERVICE_NAME)
        self.target_group_arn = os.getenv("CHAOS_PILOT_TARGET_GROUP_ARN", "")
        self.ecs_security_group_id = os.getenv("CHAOS_PILOT_ECS_SECURITY_GROUP_ID", "")
        self.alb_security_group_id = os.getenv("CHAOS_PILOT_ALB_SECURITY_GROUP_ID", "")

        self.task_failure = task_failure or TaskFailureExperiment(
            cluster_name=self.cluster,
            service_name=self.service
        )
        self.store = IncidentStore()
        policy = policy or PolicyEngine()
        executors = [RollbackToPreviousRevision(), RestoreSecurityGroupRule()]
        self.pipeline = pipeline or Pipeline(
            store=self.store,
            investigator=build_investigator([e.action for e in executors]),
            policy=policy,
            remediation=RemediationEngine(
                executors=executors,
                # The policy instance's allow-list is the only allow-list.
                allowed_actions=policy.rules,
            ),
            experiments_enabled=self._experiments_enabled,
            kill_switch=KillSwitch(),
        )
        self.store = self.pipeline.store
        self.kill_switch = self.pipeline.kill_switch
        # v2 safety components (policy v2, audit log), built and validated only when
        # CHAOS_PILOT_V2=true; a bad chaos-pilot.yaml or rules.yaml stops startup here.
        # They share the pipeline's kill switch. The v1 pipeline above never uses them.
        self.v2 = build_v2_safety(kill_switch=self.kill_switch) if v2_enabled() else None
        self.scenario_factories = scenario_factories or {
            "bad-deployment": self._bad_deployment,
            "config-change": self._config_change,
        }
        # Only one experiment runs at a time against the test service.
        self._running = threading.Lock()
        # v2 runtime (M5): shared kill switch, approvals, incident store, pipeline v2. Built
        # on first use (startup writes nothing); never touched while CHAOS_PILOT_V2 is off.
        self._v2_runtime = None
        self._v2_runtime_lock = threading.Lock()
        self.v2_runtime_builder = None  # tests/demo may set: () -> V2Runtime

    def v2_runtime(self):
        if self.v2 is None:
            raise ExperimentNotAllowed("Pipeline v2 needs CHAOS_PILOT_V2=true")
        with self._v2_runtime_lock:
            if self._v2_runtime is None:
                if self.v2_runtime_builder is not None:
                    self._v2_runtime = self.v2_runtime_builder()
                else:
                    from chaos_pilot.core.v2_runtime import build_v2_runtime
                    self._v2_runtime = build_v2_runtime()
            return self._v2_runtime

    def open_incident(self, problem: str, services: list[str] | None = None,
                      env: str | None = None, *, background: bool = True):
        """v2 only: open an incident from a problem described in plain words and run the v2
        pipeline (investigate -> ... -> wait for approval -> fix -> verify) in a thread."""
        runtime = self.v2_runtime()
        incident = runtime.pipeline.open(problem, services, env, origin="dashboard")
        if background:
            threading.Thread(target=runtime.pipeline.run, args=(incident.id,),
                             name=f"pipeline-v2-{incident.id}", daemon=True).start()
        else:
            runtime.pipeline.run(incident.id)
        return incident

    def _bad_deployment(self):
        if not self.target_group_arn:
            raise ExperimentNotAllowed("CHAOS_PILOT_TARGET_GROUP_ARN is not set")
        return BadDeploymentScenario(
            cluster=self.cluster,
            service=self.service,
            target_group_arn=self.target_group_arn,
        )

    def _config_change(self):
        missing = [
            name for name, value in (
                ("CHAOS_PILOT_TARGET_GROUP_ARN", self.target_group_arn),
                ("CHAOS_PILOT_ECS_SECURITY_GROUP_ID", self.ecs_security_group_id),
                ("CHAOS_PILOT_ALB_SECURITY_GROUP_ID", self.alb_security_group_id),
            ) if not value
        ]
        if missing:
            raise ExperimentNotAllowed(f"Not set: {', '.join(missing)}")
        return ConfigChangeScenario(
            cluster=self.cluster,
            service=self.service,
            target_group_arn=self.target_group_arn,
            ecs_security_group_id=self.ecs_security_group_id,
            alb_security_group_id=self.alb_security_group_id,
        )

    def _refuse_if_engaged(self):
        if self.kill_switch.engaged:
            raise ExperimentNotAllowed(
                f"Kill switch engaged: {self.kill_switch.reason}. "
                "Release it at POST /kill-switch/release to start experiments."
            )

    def cleanup_gate(self) -> dict:
        """Blocked while the most recent incident's cleanup is unverified and unacknowledged.
        In memory only: a restart clears it (known MVP limitation)."""
        incidents = self.store.list()
        last = incidents[-1] if incidents else None
        cleanup = last.cleanup if last else None
        if (
            last is None or cleanup is None or not cleanup.attempted or cleanup.verified
            or last.cleanup_acknowledgement
        ):
            return {"blocked": False, "incident_id": None, "reason": None}
        return {
            "blocked": True,
            "incident_id": last.id,
            "reason": (
                f"Cleanup of {last.id} could not be verified, so the test workload may still "
                f"be faulted ({cleanup.verification_detail}). Check it, then acknowledge at "
                f"POST /incidents/{last.id}/cleanup/acknowledge with a reason."
            ),
        }

    def acknowledge_cleanup(self, incident_id: str, reason: str) -> dict:
        incident = self.store.get(incident_id)
        if incident is None:
            raise AcknowledgeRefused("Incident not found", status=404)
        reason = (reason or "").strip()
        if not reason:
            raise AcknowledgeRefused("A reason is required", status=422)
        # Same lock as starts, so an acknowledge cannot interleave with one; never waits.
        if not self._running.acquire(blocking=False):
            raise AcknowledgeRefused("Another experiment is running; try again when it ends")
        try:
            cleanup = incident.cleanup
            if cleanup is None or not cleanup.attempted or cleanup.verified:
                raise AcknowledgeRefused("This incident has no unverified cleanup")
            if incident.cleanup_acknowledgement:
                raise AcknowledgeRefused("Cleanup was already acknowledged")
            incident.acknowledge_cleanup(reason)
        finally:
            self._running.release()
        return self.cleanup_gate()

    def get_status(self):
        return {
            "platform": "Chaos-Pilot",
            "status": "busy" if self._running.locked() else "ready",
            "experiments_enabled": self._experiments_enabled(),
            "kill_switch_engaged": self.kill_switch.engaged,
            "scenarios": sorted(self.scenario_factories),
            "message": "Chaos engine is ready"
        }

    def run_task_failure(self, task_id: str):
        if not self._experiments_enabled():
            raise ExperimentNotAllowed(
                "Experiments are disabled. "
                "Set CHAOS_PILOT_EXPERIMENTS_ENABLED=true to allow them."
            )

        self._refuse_if_engaged()
        return self.task_failure.stop_task(task_id)

    def start_scenario(self, name: str, background: bool = True) -> Incident:
        if not self._experiments_enabled():
            raise ExperimentNotAllowed(
                "Experiments are disabled. "
                "Set CHAOS_PILOT_EXPERIMENTS_ENABLED=true to allow them."
            )
        self._refuse_if_engaged()
        factory = self.scenario_factories.get(name)
        if factory is None:
            raise ExperimentNotAllowed(f"Unknown scenario '{name}'")
        if not self._running.acquire(blocking=False):
            raise ExperimentNotAllowed("Another experiment is already running")

        try:
            # Checked while holding the run lock, so two simultaneous starts cannot both pass.
            gate = self.cleanup_gate()
            if gate["blocked"]:
                raise CleanupUnverified(gate["reason"])
            scenario = factory()
            incident = self.pipeline.start(scenario)
        except Exception:
            self._running.release()
            raise

        def run():
            try:
                self.pipeline.run(incident, scenario)
            finally:
                self._running.release()

        if background:
            threading.Thread(target=run, daemon=True).start()
        else:
            run()
        return incident

    def answer_approval(self, incident_id: str, approved: bool) -> bool:
        return self.pipeline.answer_approval(incident_id, approved)
