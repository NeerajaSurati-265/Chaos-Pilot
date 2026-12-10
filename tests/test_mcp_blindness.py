"""Blindness rule (v2 rule 14) for the MCP server: what a client sees never names a hidden
failure class, and chaos_pilot.mcp_server never imports fault or evaluation code."""
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client

from tests.mcp_helpers import make_harness, ok

pytestmark = pytest.mark.anyio
REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "chaos_pilot" / "mcp_server"

FORBIDDEN_WORDS = re.compile(
    r"scenario|categor|inject|ground.?truth|bad.?deploy|config(uration)?.?change"
    r"|resource.?exhaustion|dependency.?failure|cascading",
    re.IGNORECASE,
)
FORBIDDEN_MODULES = ("chaos_pilot.scenarios", "chaos_pilot.experiments", "chaos_pilot.demo",
                     "chaos_pilot.chaos", "chaos_pilot.investigator", "eval")
PROBLEMS = [
    "Customers say checkout keeps failing since this morning, browsing works.",
    "The site is super slow at peak, checkout takes ages.",
    "We had a traffic spike at noon, is anything wrong?",
    "Something feels off with the shop.",
]


async def _everything_a_client_sees(h) -> str:
    seen = []
    async with Client(h.server, raise_exceptions=True) as c:
        seen.append(h.server.instructions or "")
        for t in (await c.list_tools()).tools:
            seen += [t.name, t.description or "", json.dumps(t.input_schema),
                     json.dumps(t.output_schema)]
        for r in (await c.list_resources()).resources:
            seen += [r.uri, r.description or ""]
        for r in (await c.list_resource_templates()).resource_templates:
            seen += [r.uri_template, r.description or ""]
        for problem in PROBLEMS:
            inv = ok(await c.call_tool("investigate", {"problem": problem}))
            iid = inv["incident_id"]
            seen.append(json.dumps(inv))
            seen.append(json.dumps(ok(await c.call_tool("get_incident", {"incident_id": iid}))))
            fix = await c.call_tool("propose_fix", {"incident_id": iid})
            seen.append(json.dumps(fix.structured_content) if not fix.is_error
                        else fix.content[0].text)
            apply = await c.call_tool("apply_fix", {"incident_id": iid})
            seen.append(json.dumps(apply.structured_content) if not apply.is_error
                        else apply.content[0].text)
            seen.append(json.dumps(ok(await c.call_tool("verify_recovery", {"incident_id": iid}))))
            for uri in (f"incident://{iid}", f"postmortem://{iid}"):
                seen += [x.text for x in (await c.read_resource(uri)).contents]
        seen.append(json.dumps(ok(await c.call_tool("list_regression_tests", {}))))
        for fault in ("stop_task", "nope"):
            res = await c.call_tool("run_chaos_experiment",
                                    {"fault": fault, "target": "staging/payments-api"})
            seen.append(res.content[0].text)
        seen += [x.text for x in (await c.read_resource("audit://recent")).contents]
    return "\n".join(seen)


async def test_client_visible_text_has_no_hidden_class_words(tmp_path):
    text = await _everything_a_client_sees(make_harness(tmp_path))
    found = sorted({m.group(0).lower() for m in FORBIDDEN_WORDS.finditer(text)})
    assert found == [], f"forbidden words visible to the MCP client: {found}"


def test_package_source_has_no_hidden_class_words():
    for path in PACKAGE.glob("*.py"):
        found = [m.group(0) for m in FORBIDDEN_WORDS.finditer(path.read_text(encoding="utf-8"))]
        assert not found, f"{path.name} contains {found}"


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _forbidden(name: str) -> bool:
    return any(name == m or name.startswith(m + ".") for m in FORBIDDEN_MODULES)


def test_package_never_imports_forbidden_modules_statically():
    for path in PACKAGE.glob("*.py"):
        bad = sorted(n for n in _imports(path) if _forbidden(n))
        assert not bad, f"{path.name} imports {bad}"


def test_demo_backend_imports_only_mcp_models_and_stdlib():
    chaos_pilot_imports = {n for n in _imports(PACKAGE / "demo_backend.py")
                           if n.startswith("chaos_pilot")}
    assert chaos_pilot_imports == {"chaos_pilot.mcp_server.models", "chaos_pilot.mcp_server.service"}


def test_running_server_loads_no_forbidden_module(tmp_path):
    code = (
        "import sys, json\n"
        "from chaos_pilot.core.config import build_v2_safety\n"
        "from chaos_pilot.core.killswitch import KillSwitch\n"
        "from chaos_pilot.mcp_server import approve_cli, server\n"
        "from chaos_pilot.mcp_server.approvals import ApprovalStore\n"
        "from chaos_pilot.mcp_server.demo_backend import DemoService\n"
        "ks = KillSwitch(); s = build_v2_safety(kill_switch=ks)\n"
        "server.build_server(DemoService(), s, ks, ApprovalStore(s.config.data_dir))\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(CHAOS_PILOT_V2="true", CHAOS_PILOT_DATA_DIR=str(tmp_path), PYTHONPATH=str(REPO))
    proc = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    modules = json.loads(proc.stdout)
    assert "chaos_pilot.mcp_server.server" in modules
    bad = sorted(m for m in modules if _forbidden(m))
    assert bad == []
