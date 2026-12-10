"""Wiring for the v2 runtime (M5): shared kill switch, approvals, incident store and pipeline v2,
built the same way by the dashboard, the MCP server (real backend) and ChaosEngine.

Everything shared lives in the config's data_dir, so separate processes see the same kill
switch, approvals and incidents. Built lazily: v2 startup alone writes nothing.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from chaos_pilot.core.config import build_v2_safety
from chaos_pilot.core.killswitch import FileKillSwitch
from chaos_pilot.core.pipeline_v2 import PipelineV2
from chaos_pilot.incidents.store import JsonIncidentStore
from chaos_pilot.mcp_server.approvals import ApprovalStore


@dataclass
class V2Runtime:
    safety: object  # core.config.V2Safety (its policy uses the file kill switch)
    kill_switch: FileKillSwitch
    approvals: ApprovalStore
    store: JsonIncidentStore
    pipeline: PipelineV2
    backend: str = "real"  # real | demo

    @property
    def config(self):
        return self.safety.config


def _real_investigator_factory(safety) -> Callable:
    from chaos_pilot.agent.investigator import Budgets, Investigator
    from chaos_pilot.agent.llm import AnthropicLLM

    agent = safety.config.agent
    llm = AnthropicLLM()  # the client itself is created on the first request

    def factory(aws):
        return Investigator(llm, aws, safety.audit, model=agent.model, effort=agent.effort,
                            budgets=Budgets.from_settings(agent))
    return factory


def _real_aws_factory(region: str):
    from chaos_pilot.evidence.client import ReadOnlyAws
    return ReadOnlyAws(region)


def build_v2_runtime(config_path: str | Path | None = None, *,
                     investigator_factory: Callable | None = None,
                     aws_factory: Callable | None = None,
                     client_factory: Callable | None = None,
                     verifier_factory: Callable | None = None,
                     notifier=None, backend: str = "real",
                     approval_poll_seconds: float = 5.0) -> V2Runtime:
    from chaos_pilot.core.config import load_config

    data_dir = load_config(config_path).data_dir
    kill_switch = FileKillSwitch(data_dir)
    safety = build_v2_safety(kill_switch=kill_switch, config_path=config_path)
    return assemble_v2_runtime(
        safety, kill_switch,
        investigator_factory=investigator_factory or _real_investigator_factory(safety),
        aws_factory=aws_factory or _real_aws_factory, client_factory=client_factory,
        verifier_factory=verifier_factory, notifier=notifier, backend=backend,
        approval_poll_seconds=approval_poll_seconds)


def assemble_v2_runtime(safety, kill_switch, *, investigator_factory: Callable,
                        aws_factory: Callable, client_factory: Callable | None = None,
                        verifier_factory: Callable | None = None, notifier=None,
                        backend: str = "real", approval_poll_seconds: float = 5.0) -> V2Runtime:
    from chaos_pilot.notify.log import LogNotifier

    approvals = ApprovalStore(safety.config.data_dir, audit=safety.audit)
    store = JsonIncidentStore(safety.config.data_dir)
    pipeline = PipelineV2(
        config=safety.config, policy=safety.policy, history=safety.history,
        audit=safety.audit, store=store, approvals=approvals, kill_switch=kill_switch,
        investigator_factory=investigator_factory, aws_factory=aws_factory,
        client_factory=client_factory, verifier_factory=verifier_factory,
        notifier=notifier if notifier is not None else LogNotifier(),
        approval_poll_seconds=approval_poll_seconds,
    )
    return V2Runtime(safety, kill_switch, approvals, store, pipeline, backend)
