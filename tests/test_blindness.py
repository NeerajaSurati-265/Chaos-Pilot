"""Blindness rule (PROJECT_CONTEXT_V2 rule 14, spec §13) for the code the investigation
agent uses: chaos_pilot/evidence/ (M3) and chaos_pilot/agent/ (M4, once it exists).

- They never import fault, evaluation or demo code.
- Tool names, descriptions and schemas, and their source, never name a hidden failure
  class or a diagnosis.
- No evidence tool reads resource tags.

The MCP server has its own checks in tests/test_mcp_blindness.py.
"""
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
AGENT_SIDE = [REPO / "chaos_pilot" / "evidence", REPO / "chaos_pilot" / "agent"]
FORBIDDEN_MODULES = ("chaos_pilot.scenarios", "chaos_pilot.experiments", "chaos_pilot.demo",
                     "chaos_pilot.chaos", "chaos_pilot.mcp_server.demo_backend", "eval")
FORBIDDEN_WORDS = re.compile(
    r"scenario|categor|inject|ground.?truth|bad.?deploy|config(uration)?.?change"
    r"|resource.?exhaust|dependency.?fail|cascad|memory.?leak|\boom|out.?of.?memory"
    r"|crash.?loop|misconfig",
    re.IGNORECASE,
)


def _sources():
    return sorted(p for d in AGENT_SIDE if d.exists() for p in d.rglob("*.py"))


def _forbidden(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in FORBIDDEN_MODULES)


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names |= {f"{node.module}.{a.name}" for a in node.names}
    return names


def test_there_is_agent_side_code_to_check():
    assert any(p.name == "registry.py" for p in _sources())


@pytest.mark.parametrize("path", _sources(), ids=lambda p: str(p.relative_to(REPO)))
def test_no_forbidden_imports(path):
    bad = sorted(n for n in _imports(path) if _forbidden(n))
    assert not bad, f"{path.name} imports {bad}"


@pytest.mark.parametrize("path", _sources(), ids=lambda p: str(p.relative_to(REPO)))
def test_source_has_no_hidden_class_words(path):
    found = [m.group(0) for m in FORBIDDEN_WORDS.finditer(path.read_text(encoding="utf-8"))]
    assert not found, f"{path.name} contains {found}"


def test_tool_definitions_have_no_hidden_class_words():
    from chaos_pilot.evidence.tools import REGISTRY
    text = json.dumps(REGISTRY.tool_definitions())
    found = sorted({m.group(0).lower() for m in FORBIDDEN_WORDS.finditer(text)})
    assert found == [], found


def test_no_evidence_tool_reads_resource_tags():
    for path in _sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in ("tags", "Tags", "TAGS", "TagList", "include"), \
                    f"{path.name}:{node.lineno} reads tags ({node.value!r})"
            if isinstance(node, ast.keyword):
                assert node.arg not in ("include", "Tags"), f"{path.name}:{node.lineno}"


def test_importing_evidence_loads_no_forbidden_module(tmp_path):
    code = ("import sys, json\n"
            "import chaos_pilot.evidence.tools\n"
            "print(json.dumps(sorted(sys.modules)))\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(REPO)
    proc = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    modules = json.loads(proc.stdout)
    assert "chaos_pilot.evidence.registry" in modules
    assert sorted(m for m in modules if _forbidden(m)) == []


# ---- the agent (M4) ----------------------------------------------------------------------------

def test_agent_prompt_task_and_submit_schema_have_no_hidden_class_words():
    from chaos_pilot.agent.findings import submit_findings_tool
    from chaos_pilot.agent.prompts import (
        NO_SUBMIT_MESSAGE,
        SYSTEM_PROMPT,
        TOOL_BUDGET_MESSAGE,
        render_task,
    )
    texts = [SYSTEM_PROMPT, NO_SUBMIT_MESSAGE, TOOL_BUDGET_MESSAGE,
             render_task("checkout is slow", {"env": "staging", "services": ["cart-api"]}),
             json.dumps(submit_findings_tool())]
    for text in texts:
        found = sorted({m.group(0).lower() for m in FORBIDDEN_WORDS.finditer(text)})
        assert found == [], found


def test_agent_input_is_only_problem_and_scope():
    import inspect

    from chaos_pilot.agent.investigator import Investigator
    params = list(inspect.signature(Investigator.investigate).parameters)
    assert params == ["self", "problem", "scope"]


def test_findings_have_no_label_field():
    from chaos_pilot.agent.findings import Findings
    fields = set(Findings.model_fields)
    assert not {f for f in fields if FORBIDDEN_WORDS.search(f) or f in {"category", "label",
                                                                         "kind", "fault_type"}}


# ---- pipeline v2, recovery checks and the real MCP backend (M5/M6b) ---------------------------

PIPELINE_SIDE = [REPO / "chaos_pilot" / "core" / "pipeline_v2.py",
                 REPO / "chaos_pilot" / "core" / "v2_runtime.py",
                 REPO / "chaos_pilot" / "mcp_server" / "real_backend.py",
                 *sorted((REPO / "chaos_pilot" / "verify").rglob("*.py"))]


@pytest.mark.parametrize("path", PIPELINE_SIDE, ids=lambda p: str(p.relative_to(REPO)))
def test_pipeline_side_has_no_forbidden_imports(path):
    bad = sorted(n for n in _imports(path) if _forbidden(n))
    assert not bad, f"{path.name} imports {bad}"


def test_importing_the_real_pipeline_loads_no_forbidden_module(tmp_path):
    code = ("import sys, json\n"
            "import chaos_pilot.core.v2_runtime, chaos_pilot.mcp_server.real_backend\n"
            "import chaos_pilot.verify.recovery\n"
            "print(json.dumps(sorted(sys.modules)))\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(REPO)
    proc = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    modules = json.loads(proc.stdout)
    assert "chaos_pilot.core.pipeline_v2" in modules
    assert sorted(m for m in modules if _forbidden(m)) == []
