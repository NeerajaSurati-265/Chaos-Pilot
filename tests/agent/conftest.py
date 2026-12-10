"""Agent test fixtures: a scripted fake LLM on top of the M3 Stubber fixtures. No network.

ScriptedLLM plays back responses (or raises exceptions) in order and keeps a JSON copy of
every request exactly as it would be sent, so tests can check its shape and that no secret
reaches the model.
"""
import json
from types import SimpleNamespace

import pytest

from chaos_pilot.agent.investigator import Budgets, Investigator
from chaos_pilot.agent.llm import block_to_dict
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

MODEL = "claude-test-model"


def tool_use(name: str, args: dict | None = None, id: str | None = None):
    return SimpleNamespace(type="tool_use", id=id or f"tu_{name}_{abs(hash(json.dumps(args, sort_keys=True))) % 10_000}",
                           name=name, input=args or {})


def text(value: str):
    return SimpleNamespace(type="text", text=value)


def thinking(value: str = "", signature: str = "sig-abc"):
    return SimpleNamespace(type="thinking", thinking=value, signature=signature)


def response(*blocks, stop="tool_use", input_tokens=1000, output_tokens=200):
    return SimpleNamespace(
        content=list(blocks), stop_reason=stop,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                              cache_read_input_tokens=0, cache_creation_input_tokens=0),
    )


def findings_input(**overrides) -> dict:
    data = {
        "summary": "payments-api tasks keep stopping",
        "root_cause": "the containers exit shortly after start",
        "affected_components": ["payments-api"],
        "started_at": None,
        "triggering_change": {"type": "unknown", "ref": None},
        "evidence": [{"tool": "list_services", "call_id": "c1", "fact": "payments-api 0 of 2"}],
        "ruled_out": [{"hypothesis": "network", "why": "targets were never registered"}],
        "confidence": 0.8,
        "no_fault_found": False,
        "customer_impact": "payments fail",
        "escalate_to_human": False,
        "suggested_fix": None,
    }
    data.update(overrides)
    return data


def submit(**overrides):
    return response(tool_use("submit_findings", findings_input(**overrides), id="tu_submit"))


class ScriptedLLM:
    def __init__(self, script, on_call=None):
        self.script = list(script)
        self.requests: list[dict] = []
        self.raw: list[dict] = []
        self.on_call = on_call

    def create(self, request: dict, timeout: float):
        self.raw.append(request)
        self.requests.append(json.loads(json.dumps(request, default=block_to_dict)))
        if self.on_call:
            self.on_call(len(self.requests))
        if not self.script:
            raise AssertionError("the agent made more LLM requests than scripted")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def dumps(self) -> str:
        return json.dumps(self.requests)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def make_agent(aws, audit, clock):
    def make(llm, **budgets):
        return Investigator(llm, aws, audit, model=MODEL, effort="high",
                            budgets=Budgets(**budgets) if budgets else Budgets(), timer=clock)
    return make
