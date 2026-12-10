"""scripts/agent_smoke.py: refuses without the opt-in; --dry-api flow with a fake client."""
import importlib.util
from pathlib import Path

from tests.agent.conftest import ScriptedLLM, response, submit, thinking, tool_use

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "agent_smoke.py"


def _load():
    spec = importlib.util.spec_from_file_location("agent_smoke", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_refuses_without_opt_in(monkeypatch, capsys):
    monkeypatch.delenv("CHAOS_PILOT_LIVE_LLM", raising=False)
    assert _load().main(["--dry-api"]) == 2
    assert "CHAOS_PILOT_LIVE_LLM=1" in capsys.readouterr().err


def test_dry_api_sends_the_agent_request_shape_and_passes_thinking_back(monkeypatch, capsys):
    monkeypatch.setenv("CHAOS_PILOT_LIVE_LLM", "1")
    module = _load()
    llm = ScriptedLLM([
        response(thinking("plan"), tool_use("list_services", id="t1")),
        submit(evidence=[], no_fault_found=True, confidence=0.5),
    ])
    monkeypatch.setattr(module, "AnthropicLLM", lambda: llm)
    assert module.main(["--dry-api", "--model", "claude-test"]) == 0
    first, second = llm.requests
    assert first["tool_choice"] == {"type": "auto"} and first["thinking"] == {"type": "adaptive"}
    assert first["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert second["messages"][1]["content"][0]["type"] == "thinking"
    assert second["messages"][2]["content"][0]["tool_use_id"] == "t1"
    out = capsys.readouterr().out
    assert "OK: both requests accepted" in out and "strict schema accepted" in out
