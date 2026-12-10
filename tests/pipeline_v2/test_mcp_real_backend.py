"""MCP real backend (v2 M6b): the MCP tools over pipeline v2, with approvals given outside the
conversation (here: straight in the approvals store, as the dashboard does)."""
import json
import re

import pytest
from mcp import Client

from chaos_pilot.core.pipeline_v2 import fix_binding_for
from chaos_pilot.core.v2_runtime import V2Runtime
from chaos_pilot.mcp_server.guards import fix_binding
from chaos_pilot.mcp_server.real_backend import RealService
from chaos_pilot.mcp_server.server import build_server
from tests.mcp_helpers import error_text, ok
from tests.pipeline_v2.conftest import SCALE_HINT, stub_list_services

pytestmark = pytest.mark.anyio
PROBLEM = "Payments keep failing, db password=hunter2secret, card 4111 1111 1111 1111"


@pytest.fixture
def mcp(make_pipeline, stubs):
    def build(**findings):
        h = make_pipeline(**({"suggested_fix": SCALE_HINT} | findings))
        runtime = V2Runtime(h.safety, h.kill_switch, h.approvals, h.store, h.pipeline)
        service = RealService(runtime, apply_wait_seconds=30)
        server = build_server(service, h.safety, h.kill_switch, h.approvals)
        return h, service, server
    return build


async def test_investigate_then_approve_then_apply_once(mcp, stubs):
    h, service, server = mcp()
    stub_list_services(stubs)
    async with Client(server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": PROBLEM}))
        iid = inv["incident_id"]
        assert inv["backend"] == "real" and inv["evidence"][0]["source"] == "list_services [c1]"
        incident = h.store.get(iid)
        assert incident.state == "AWAITING_APPROVAL" and incident.origin == "mcp"
        # The MCP layer's binding is the pipeline's binding: one request, not two.
        assert fix_binding(service.plan_fix(iid)) == fix_binding_for(incident)
        waiting = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert waiting["status"] == "awaiting_approval"
        assert waiting["request_id"] == incident.approval_request_id
        assert len(h.approvals.list()) == 1 and h.ecs.updates == []

        h.approvals.approve(incident.approval_request_id, "dashboard:owner")
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert done["status"] == "executed" and "RESOLVED" in done["detail"]
        again = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert "already applied" in again or "will not be applied" in again
        rec = ok(await c.call_tool("verify_recovery", {"incident_id": iid}))
        assert rec["recovered"] is True and rec["backend"] == "real"
        report = ok(await c.call_tool("get_incident", {"incident_id": iid}))
        assert report["status"] == "RESOLVED"
        postmortem = (await c.read_resource(f"postmortem://{iid}")).contents[0].text
        assert "## Cost" in postmortem
    assert h.ecs.updates == [{"cluster": "shopease-staging", "service": "payments-api",
                              "desiredCount": 3}]
    assert h.store.get(iid).state == "RESOLVED"


async def test_rejected_in_the_dashboard(mcp, stubs):
    h, _, server = mcp()
    stub_list_services(stubs)
    async with Client(server, raise_exceptions=True) as c:
        iid = ok(await c.call_tool("investigate", {"problem": PROBLEM}))["incident_id"]
        h.approvals.reject(h.store.get(iid).approval_request_id, "dashboard:owner")
        result = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert result["status"] == "rejected" and h.ecs.updates == []


async def test_kill_switch_from_another_process_refuses_apply(mcp, stubs):
    h, _, server = mcp()
    stub_list_services(stubs)
    async with Client(server, raise_exceptions=True) as c:
        iid = ok(await c.call_tool("investigate", {"problem": PROBLEM}))["incident_id"]
        h.approvals.approve(h.store.get(iid).approval_request_id, "owner")
        h.other_kill_switch().engage("stop from the dashboard")
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert "Kill switch" in text and h.ecs.updates == []


async def test_escalated_incident_has_nothing_to_fix(mcp):
    h, _, server = mcp(no_fault_found=True, suggested_fix=None)
    async with Client(server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": "all fine?"}))
        text = error_text(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))
    assert "No fix" in text


async def test_chaos_and_regression_are_refused_in_the_real_backend(mcp):
    h, _, server = mcp()
    async with Client(server, raise_exceptions=True) as c:
        chaos = error_text(await c.call_tool("run_chaos_experiment",
                                             {"fault": "stop_task", "target": "payments-api"}))
        regression = error_text(await c.call_tool("run_regression_tests", {}))
        tests = ok(await c.call_tool("list_regression_tests", {}))
    assert "Unknown fault" in chaos and "No regression tests" in regression
    assert tests["tests"] == []


async def test_no_secret_reaches_responses_or_audit(mcp, stubs):
    h, _, server = mcp()
    stub_list_services(stubs)
    outputs = []
    async with Client(server, raise_exceptions=True) as c:
        inv = await c.call_tool("investigate", {"problem": PROBLEM})
        iid = inv.structured_content["incident_id"]
        outputs.append(json.dumps(inv.structured_content))
        h.approvals.approve(h.store.get(iid).approval_request_id, "owner")
        for tool in ("get_incident", "apply_fix", "verify_recovery"):
            outputs.append(json.dumps((await c.call_tool(tool, {"incident_id": iid}))
                                      .structured_content))
        for uri in (f"incident://{iid}", f"postmortem://{iid}", "audit://recent"):
            outputs += [x.text for x in (await c.read_resource(uri)).contents]
    blob = "\n".join(outputs) + h.safety.audit.path.read_text()
    blob += json.dumps(h.store.get(iid).to_dict()) + h.approvals.path.read_text()
    assert "hunter2secret" not in blob and "4111 1111 1111 1111" not in blob
    assert not re.search(r"token[_-]?(hash|value)", blob)
