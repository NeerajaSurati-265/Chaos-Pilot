"""MCP server (v2 M6a): tools, resources, guards and policy, with the demo backend.

Uses the SDK's in-memory client; no network, no AWS, no LLM.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters
from mcp.shared.exceptions import MCPError

from chaos_pilot.mcp_server.demo_backend import default_templates
from tests.mcp_helpers import error_text, make_harness, ok

pytestmark = pytest.mark.anyio
REPO = Path(__file__).resolve().parent.parent

PAYMENTS = "Customers say checkout keeps failing since this morning, browsing works."
SLOW = "The site is super slow at peak, checkout takes ages."
SPIKE = "We had a traffic spike at noon, is anything wrong?"

EXPECTED_TOOLS = {
    # name: (read_only, destructive)
    "investigate": (True, False),
    "get_incident": (True, False),
    "propose_fix": (True, False),
    "verify_recovery": (True, False),
    "list_regression_tests": (True, False),
    "apply_fix": (False, True),
    "run_regression_tests": (False, False),
    "run_chaos_experiment": (False, True),
}


@pytest.fixture
def h(tmp_path):
    return make_harness(tmp_path)


async def test_lists_exactly_the_eight_tools_with_annotations(h):
    async with Client(h.server, raise_exceptions=True) as c:
        tools = (await c.list_tools()).tools
        assert {t.name for t in tools} == set(EXPECTED_TOOLS)
        for t in tools:
            read_only, destructive = EXPECTED_TOOLS[t.name]
            assert t.annotations.read_only_hint is read_only, t.name
            assert t.annotations.destructive_hint is destructive, t.name
            assert t.description and len(t.description) < 600
            assert t.output_schema is not None, f"{t.name} has no structured output"
        changing = [t for t in tools if not t.annotations.read_only_hint]
        assert all("approv" in t.description.lower() for t in changing)

        resources = {r.uri for r in (await c.list_resources()).resources}
        templates = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
        assert resources == {"audit://recent"}
        assert templates == {"incident://{incident_id}", "postmortem://{incident_id}"}


async def test_happy_path_investigate_get_propose_verify(h):
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        assert inv["backend"] == "demo"
        assert inv["incident_id"] == "inc-0001"
        for key in ("summary", "root_cause", "evidence", "ruled_out", "confidence",
                    "no_fault_found", "customer_impact", "affected_components",
                    "triggering_change", "started_at"):
            assert key in inv
        assert "category" not in inv
        assert inv["no_fault_found"] is False
        assert "payments-api" in inv["affected_components"]
        assert inv["evidence"] and {"source", "fact"} <= set(inv["evidence"][0])

        report = ok(await c.call_tool("get_incident", {"incident_id": inv["incident_id"]}))
        assert report["root_cause"] == inv["root_cause"]
        assert report["problem"] == PAYMENTS and report["backend"] == "demo"

        fix = ok(await c.call_tool("propose_fix", {"incident_id": inv["incident_id"]}))
        assert fix["action"] == "rollback_to_previous_revision"
        assert fix["target"] == "payments-api" and fix["env"] == "prod"
        assert fix["undo_plan"] and fix["rationale"]
        assert fix["policy"]["decision"] == "HUMAN_APPROVAL"
        assert fix["rehearsal"] == {"status": "not_run", "reason": "demo backend"}
        assert fix["backend"] == "demo"

        rec = ok(await c.call_tool("verify_recovery", {"incident_id": inv["incident_id"]}))
        assert rec["recovered"] is False  # nothing applied yet
        assert rec["checks"] and {"name", "passed"} <= set(rec["checks"][0])

        tests = ok(await c.call_tool("list_regression_tests", {}))
        assert len(tests["tests"]) == 2 and tests["backend"] == "demo"
    assert h.service.applied == []


async def test_no_fault_incident_has_nothing_to_fix(h):
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": SPIKE}))
        assert inv["no_fault_found"] is True
        text = error_text(await c.call_tool("propose_fix", {"incident_id": inv["incident_id"]}))
        assert "nothing to fix" in text.lower()
        rec = ok(await c.call_tool("verify_recovery", {"incident_id": inv["incident_id"]}))
        assert rec["recovered"] is True


async def test_demo_is_deterministic(tmp_path):
    a = make_harness(tmp_path / "a")
    b = make_harness(tmp_path / "b")
    results = []
    for h in (a, b):
        async with Client(h.server, raise_exceptions=True) as c:
            results.append([ok(await c.call_tool("investigate", {"problem": p}))
                            for p in (PAYMENTS, SLOW, SPIKE)])
    assert results[0] == results[1]


@pytest.mark.parametrize("tool", ["get_incident", "propose_fix", "verify_recovery", "apply_fix"])
async def test_unknown_incident_points_to_investigate(h, tool):
    async with Client(h.server, raise_exceptions=True) as c:
        text = error_text(await c.call_tool(tool, {"incident_id": "inc-9999"}))
    assert "inc-9999" in text and "investigate" in text


async def test_unknown_incident_resource_is_not_found(h):
    async with Client(h.server, raise_exceptions=True) as c:
        with pytest.raises(MCPError, match="investigate"):
            await c.read_resource("incident://inc-9999")


async def test_resources_return_reports_and_audit(h):
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        iid = inv["incident_id"]
        report = (await c.read_resource(f"incident://{iid}")).contents[0].text
        assert report.startswith(f"# Incident {iid}") and "Demo backend" in report
        assert inv["root_cause"] in report
        post = (await c.read_resource(f"postmortem://{iid}")).contents[0].text
        assert post.startswith(f"# Postmortem: {iid}")
        audit = json.loads((await c.read_resource("audit://recent")).contents[0].text)
        assert audit[-1]["event_type"] == "mcp_tool_call"
        assert audit[-1]["payload"]["tool"] == "investigate"


async def test_audit_recent_is_capped_at_50(h):
    for i in range(60):
        h.safety.audit.record("test", "proposal", {"i": i})
    async with Client(h.server, raise_exceptions=True) as c:
        audit = json.loads((await c.read_resource("audit://recent")).contents[0].text)
    assert len(audit) == 50 and audit[-1]["payload"]["i"] == 59


async def test_empty_problem_is_refused(h):
    async with Client(h.server, raise_exceptions=True) as c:
        assert "describe" in error_text(await c.call_tool("investigate", {"problem": "  "})).lower()


# ---- policy v2 -----------------------------------------------------------------------------

def _templates_with_fix(**changes):
    templates = default_templates()
    for t in templates:
        if t.fix and t.fix["service"] == "payments-api":
            t.fix.update(changes)
    return templates


async def _apply_payments(h):
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        return ok(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))


async def test_non_allow_listed_action_is_denied(tmp_path):
    h = make_harness(tmp_path, templates=_templates_with_fix(action="delete_service"))
    result = await _apply_payments(h)
    assert result["status"] == "denied"
    assert any("not an allow-listed action" in r for r in result["reasons"])
    assert h.service.applied == [] and h.approvals.list() == []


async def test_scale_too_high_is_denied(tmp_path):
    h = make_harness(tmp_path, templates=_templates_with_fix(
        action="scale_service_up", params={"current_desired": 5, "increase": 2}))
    result = await _apply_payments(h)
    assert result["status"] == "denied"
    assert any("exceeds max desired" in r for r in result["reasons"])
    assert h.service.applied == []


async def test_blast_radius_used_up_is_denied(h):
    for i in range(3):  # default max 3 actions per hour
        h.safety.history.record_executed(f"inc-other-{i}", "cart-api", "force_new_deployment")
    result = await _apply_payments(h)
    assert result["status"] == "denied"
    assert any("Blast radius" in r for r in result["reasons"])
    assert h.service.applied == []


async def test_escalate_is_denied_and_nothing_runs(tmp_path):
    h = make_harness(tmp_path, templates=_templates_with_fix(action="escalate_to_human"))
    result = await _apply_payments(h)
    assert result["status"] == "denied"
    assert result["policy"]["decision"] == "ESCALATE"


async def test_auto_only_where_rules_allow_it(tmp_path):
    h = make_harness(tmp_path, rules=[
        {"action": "scale_service_up", "env": "staging", "decision": "AUTO"}])
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": SLOW}))
        fix = ok(await c.call_tool("propose_fix", {"incident_id": inv["incident_id"]}))
        assert fix["policy"]["decision"] == "AUTO"
        result = ok(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))
        assert result["status"] == "executed"
        # Prod stays HUMAN_APPROVAL with the same rules file.
        inv2 = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        result2 = ok(await c.call_tool("apply_fix", {"incident_id": inv2["incident_id"]}))
        assert result2["status"] == "awaiting_approval"
    assert [p.action for p in h.service.applied] == ["scale_service_up"]
    assert h.safety.history.services_changed(inv["incident_id"]) == {"checkout-api"}


async def test_executed_fix_counts_towards_blast_radius_and_audits_the_call(tmp_path):
    h = make_harness(tmp_path, rules=[
        {"action": "scale_service_up", "env": "staging", "decision": "AUTO"}])
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": SLOW}))
        ok(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))
    assert h.safety.history.actions_in_last_hour() == 1
    kinds = [r["event_type"] for r in h.safety.audit.read()]
    assert "action_executed" in kinds and "action_result" in kinds


# ---- chaos targets -------------------------------------------------------------------------

@pytest.mark.parametrize("target", ["prod/payments-api", "staging/cart-api", "cart-api",
                                    "sandbox/payments-api", "", "nonsense"])
async def test_chaos_on_prod_or_unlisted_target_is_refused(h, target):
    async with Client(h.server, raise_exceptions=True) as c:
        text = error_text(await c.call_tool("run_chaos_experiment",
                                            {"fault": "stop_task", "target": target}))
    assert "not a configured staging/sandbox chaos target" in text
    assert h.service.chaos_runs == [] and h.approvals.list() == []


@pytest.mark.parametrize("target", ["staging/payments-api", "payments-api"])
async def test_chaos_on_staging_without_approval_awaits(h, target):
    async with Client(h.server, raise_exceptions=True) as c:
        result = ok(await c.call_tool("run_chaos_experiment",
                                      {"fault": "stop_task", "target": target}))
    assert result["status"] == "awaiting_approval"
    assert result["env"] == "staging" and result["target"] == "payments-api"
    assert result["approve_command"].endswith(result["request_id"])
    assert h.service.chaos_runs == []


@pytest.mark.parametrize("fault", ["delete_everything", "", "STOP_TASK"])
async def test_unknown_fault_refused_before_any_request(h, fault):
    async with Client(h.server, raise_exceptions=True) as c:
        text = error_text(await c.call_tool("run_chaos_experiment",
                                            {"fault": fault, "target": "staging/payments-api"}))
    assert "Unknown fault" in text and "stop_task" in text and "add_latency" in text
    assert h.approvals.list(include_closed=True) == []
    assert h.service.chaos_runs == []


async def test_regression_run_needs_approval_and_configured_targets(tmp_path):
    h = make_harness(tmp_path, targets=[{"env": "staging", "service": "payments-api"}])
    async with Client(h.server, raise_exceptions=True) as c:
        ok_one = ok(await c.call_tool("run_regression_tests", {"service": "payments-api"}))
        assert ok_one["status"] == "awaiting_approval"
        # checkout-api's test targets staging/checkout-api, which is not configured here.
        text = error_text(await c.call_tool("run_regression_tests", {}))
        assert "staging/checkout-api" in text
        text = error_text(await c.call_tool("run_regression_tests", {"service": "nope"}))
        assert "No regression tests" in text
    assert h.service.regression_runs == []


# ---- dry-run -------------------------------------------------------------------------------

async def test_dry_run_returns_planned_call_and_runs_nothing(tmp_path):
    h = make_harness(tmp_path, dry_run=True)
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        result = ok(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))
        chaos = ok(await c.call_tool("run_chaos_experiment",
                                     {"fault": "stop_task", "target": "staging/payments-api"}))
    assert result["status"] == "dry_run"
    assert result["planned_call"] == {
        "service": "ecs", "operation": "UpdateService",
        "params": {"cluster": "shopease-prod", "service": "payments-api",
                   "taskDefinition": "payments-api:57"},
    }
    assert chaos["status"] == "dry_run" and chaos["planned_call"]["operation"] == "StopTask"
    assert h.service.applied == [] and h.service.chaos_runs == []
    assert h.approvals.list(include_closed=True) == []
    assert h.safety.history.actions_in_last_hour() == 0
    dry = [r for r in h.safety.audit.read() if r["event_type"] == "action_dry_run"]
    assert len(dry) == 2 and all(r["payload"]["executed"] is False for r in dry)


async def test_dry_run_still_reports_policy_denial(tmp_path):
    h = make_harness(tmp_path, dry_run=True, templates=_templates_with_fix(action="delete_service"))
    assert (await _apply_payments(h))["status"] == "denied"


# ---- stdio entry point ---------------------------------------------------------------------

def _env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CHAOS_PILOT_V2")}
    env.update(extra)
    return env


def test_refuses_to_start_when_v2_flag_is_off(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "chaos_pilot.mcp_server.server"],
        cwd=REPO, env=_env(CHAOS_PILOT_DATA_DIR=str(tmp_path)),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "CHAOS_PILOT_V2" in proc.stderr and "refusing to start" in proc.stderr


async def test_stdio_server_works_end_to_end(tmp_path):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "chaos_pilot.mcp_server.server"], cwd=str(REPO),
        env=_env(CHAOS_PILOT_V2="true", CHAOS_PILOT_DATA_DIR=str(tmp_path),
                 CHAOS_PILOT_CONFIG=str(_write_config(tmp_path))),
    )
    async with Client(params, raise_exceptions=True) as c:
        assert len((await c.list_tools()).tools) == 8
        inv = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        result = ok(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))
        assert result["status"] == "awaiting_approval"
    assert (tmp_path / "audit.jsonl").exists() and (tmp_path / "approvals.json").exists()


def _write_config(tmp_path):
    path = tmp_path / "chaos-pilot.yaml"
    path.write_text("chaos:\n  targets:\n    - env: staging\n      service: payments-api\n")
    return path
