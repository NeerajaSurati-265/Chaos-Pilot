"""MCP approvals (v2 M6a): human-issued, single use, expiring, bound to the full planned call,
never returned or logged by the server, and checked together with the kill switch."""
import io
import json
import multiprocessing
import os
import stat

import pytest
from mcp import Client

from chaos_pilot.mcp_server import approve_cli
from chaos_pilot.mcp_server.approvals import ApprovalError, ApprovalStore, binding_hash
from chaos_pilot.mcp_server.guards import fix_binding
from tests.mcp_helpers import error_text, make_harness, ok

pytestmark = pytest.mark.anyio

PAYMENTS = "Customers say checkout keeps failing since this morning, browsing works."
SLOW = "The site is super slow at peak, checkout takes ages."


@pytest.fixture
def h(tmp_path):
    return make_harness(tmp_path)


async def _open_and_request(c, problem=PAYMENTS):
    inv = ok(await c.call_tool("investigate", {"problem": problem}))
    req = ok(await c.call_tool("apply_fix", {"incident_id": inv["incident_id"]}))
    return inv["incident_id"], req


async def test_apply_without_approval_creates_pending_request_and_runs_nothing(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        again = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert req["status"] == "awaiting_approval"
    assert req["request_id"] and req["expires_at"]
    assert req["approve_command"] == (
        f"python -m chaos_pilot.mcp_server.approve_cli approve {req['request_id']}")
    assert again["request_id"] == req["request_id"]  # an open request is reused
    pending = h.approvals.list()
    assert [p["request_id"] for p in pending] == [req["request_id"]]
    assert "rollback_to_previous_revision on payments-api in prod" in pending[0]["summary"]
    assert h.service.applied == []
    assert h.safety.history.actions_in_last_hour() == 0


async def test_valid_approval_executes_once_then_is_refused(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
        assert done["status"] == "executed"
        assert "Nothing real was changed" in done["detail"]
        again = error_text(await c.call_tool("apply_fix",
                                             {"incident_id": iid, "approval_token": token}))
        assert "already used" in again
        rec = ok(await c.call_tool("verify_recovery", {"incident_id": iid}))
        assert rec["recovered"] is True
    assert len(h.service.applied) == 1
    assert h.safety.history.services_changed(iid) == {"payments-api"}


async def test_expired_approval_is_refused(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        h.clock.advance(minutes=16)
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
    assert "expired" in text and h.service.applied == []


async def test_expired_request_cannot_be_approved(h):
    async with Client(h.server, raise_exceptions=True) as c:
        _, req = await _open_and_request(c)
    h.clock.advance(minutes=16)
    with pytest.raises(ApprovalError, match="expired"):
        h.approvals.approve(req["request_id"], "owner")


async def test_approval_for_other_incident_is_refused(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid1, req1 = await _open_and_request(c)
        iid2, _ = await _open_and_request(c)
        token, _ = h.approvals.approve(req1["request_id"], "owner")
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid2, "approval_token": token}))
        assert "different call" in text
        # Still usable for the incident it was issued for: a refused call consumes nothing.
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid1, "approval_token": token}))
        assert done["status"] == "executed"
    assert [p.incident_id for p in h.service.applied] == [iid1]


async def test_approval_for_other_action_is_refused(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        # The same value presented for a chaos run (another action) does not match.
        text = error_text(await c.call_tool("run_chaos_experiment", {
            "fault": "stop_task", "target": "staging/payments-api", "approval_token": token}))
    assert "different call" in text
    assert h.service.chaos_runs == []


async def test_approval_is_bound_to_full_planned_call(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        # The backend's proposal changes after approval (different target revision).
        h.service.incidents[iid].fix.params["to_revision"] = 50
        h.service.incidents[iid].fix.call.params["taskDefinition"] = "payments-api:50"
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
        assert "different call" in text
        # Changing only the env is caught too.
        h.service.incidents[iid].fix.params["to_revision"] = 57
        h.service.incidents[iid].fix.call.params["taskDefinition"] = "payments-api:57"
        h.service.incidents[iid].fix.env = "sandbox"
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
        assert "different call" in text
    assert h.service.applied == []


@pytest.mark.parametrize("token", ["garbage", "x" * 43, "", "  "])
async def test_garbage_approval_is_refused(h, token):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, _ = await _open_and_request(c)
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
    assert "Approval refused" in text and h.service.applied == []


async def test_rejected_request_cannot_be_used(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.reject(req["request_id"], "owner")
        with pytest.raises(ApprovalError, match="already rejected"):
            h.approvals.approve(req["request_id"], "owner")
        # A new call opens a fresh request instead of reusing the rejected one.
        new = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert new["request_id"] != req["request_id"]


async def test_kill_switch_refuses_even_with_valid_approval(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        h.kill_switch.engage("owner pressed stop")
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
        assert "Kill switch is engaged" in text and "owner pressed stop" in text
        # Read-only tools still work while it is engaged.
        ok(await c.call_tool("get_incident", {"incident_id": iid}))
        chaos = error_text(await c.call_tool("run_chaos_experiment",
                                             {"fault": "stop_task", "target": "payments-api"}))
        assert "Kill switch" in chaos
        # The refused call did not burn the approval.
        h.kill_switch.release()
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
        assert done["status"] == "executed"
    assert len(h.service.applied) == 1


async def test_kill_switch_engaged_between_approval_check_and_run(h, monkeypatch):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        real_check = h.approvals.check

        def check_then_engage(*args, **kwargs):
            rid = real_check(*args, **kwargs)
            h.kill_switch.engage("engaged mid-call")
            return rid

        monkeypatch.setattr(h.approvals, "check", check_then_engage)
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
    assert "Kill switch" in text and h.service.applied == []


async def test_policy_change_between_approval_and_run_denies(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        for i in range(3):  # blast radius used up after approval
            h.safety.history.record_executed(f"inc-x{i}", "cart-api", "force_new_deployment")
        result = ok(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
    assert result["status"] == "denied" and h.service.applied == []


async def test_chaos_run_with_approval_executes_once(h):
    args = {"fault": "add_latency", "target": "staging/checkout-api"}
    async with Client(h.server, raise_exceptions=True) as c:
        req = ok(await c.call_tool("run_chaos_experiment", args))
        token, _ = h.approvals.approve(req["request_id"], "owner")
        done = ok(await c.call_tool("run_chaos_experiment", {**args, "approval_token": token}))
        assert done["status"] == "executed"
        again = error_text(await c.call_tool("run_chaos_experiment", {**args, "approval_token": token}))
        assert "already used" in again
    assert h.service.chaos_runs == [("add_latency", "staging", "checkout-api")]
    assert h.safety.history.actions_in_last_hour() == 0  # chaos is not remediation


async def test_regression_run_with_approval(h):
    async with Client(h.server, raise_exceptions=True) as c:
        req = ok(await c.call_tool("run_regression_tests", {"service": "payments-api"}))
        token, _ = h.approvals.approve(req["request_id"], "owner")
        # A value for payments-api's tests does not cover all tests.
        text = error_text(await c.call_tool("run_regression_tests", {"approval_token": token}))
        assert "different call" in text
        done = ok(await c.call_tool("run_regression_tests",
                                    {"service": "payments-api", "approval_token": token}))
        tests = ok(await c.call_tool("list_regression_tests", {}))
    assert done["status"] == "executed" and done["results"][0]["name"] == "rt-001"
    assert h.service.regression_runs == [["rt-001"]]
    assert {t["test_id"]: t["last_result"] for t in tests["tests"]} == {
        "rt-001": "passed", "rt-002": "never_run"}


async def test_dry_run_does_not_consume_approval(tmp_path):
    h = make_harness(tmp_path, dry_run=True)
    async with Client(h.server, raise_exceptions=True) as c:
        inv = ok(await c.call_tool("investigate", {"problem": PAYMENTS}))
        iid = inv["incident_id"]
        binding = fix_binding(h.service.plan_fix(iid))
        req = h.approvals.request(binding, "test")
        token, _ = h.approvals.approve(req.request_id, "owner")
        result = ok(await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token}))
    assert result["status"] == "dry_run"
    assert result["planned_call"]["params"]["taskDefinition"] == "payments-api:57"
    assert h.service.applied == []
    assert h.approvals.check(token, binding) == req.request_id  # still unused


# ---- the approval value never leaks ------------------------------------------------------------

async def test_no_tool_or_resource_returns_or_issues_an_approval_value(h):
    async with Client(h.server, raise_exceptions=True) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert not any("approv" in n or "token" in n for n in names)
        iid, req = await _open_and_request(c)
        token, _ = h.approvals.approve(req["request_id"], "owner")
        token_hash = json.loads(h.approvals.path.read_text())["requests"][req["request_id"]]["token_hash"]
        outputs = [json.dumps(req)]
        done = await c.call_tool("apply_fix", {"incident_id": iid, "approval_token": token})
        outputs.append(json.dumps(done.structured_content))
        outputs += [x.text for x in done.content]
        for tool, args in [("get_incident", {"incident_id": iid}),
                           ("propose_fix", {"incident_id": iid}),
                           ("verify_recovery", {"incident_id": iid}),
                           ("list_regression_tests", {})]:
            outputs.append(json.dumps(ok(await c.call_tool(tool, args))))
        for uri in (f"incident://{iid}", f"postmortem://{iid}", "audit://recent"):
            outputs += [x.text for x in (await c.read_resource(uri)).contents]
    blob = "\n".join(outputs)
    assert token not in blob and token_hash not in blob


async def test_one_audit_event_per_call_chain_verifies_and_no_token_logged(h):
    calls = 0
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        calls += 2
        token, _ = h.approvals.approve(req["request_id"], "owner")
        for args in ({"incident_id": iid, "approval_token": "garbage"},
                     {"incident_id": iid, "approval_token": token},
                     {"incident_id": iid, "approval_token": token}):
            await c.call_tool("apply_fix", args)
            calls += 1
        await c.call_tool("get_incident", {"incident_id": "inc-9999"})
        await c.call_tool("run_chaos_experiment", {"fault": "stop_task", "target": "prod/payments-api"})
        calls += 2

    events = h.tool_events()
    assert len(events) == calls
    statuses = [e["payload"]["status"] for e in events]
    assert statuses == ["ok", "awaiting_approval", "refused", "executed", "refused", "error", "refused"]
    assert events[1]["payload"]["approval_requested"] is True
    assert events[3]["payload"]["approval_consumed"] is True
    assert events[3]["payload"]["args"] == {"incident_id": iid, "approval_token_provided": True}
    assert events[3]["payload"]["policy"]["decision"] == "HUMAN_APPROVAL"
    assert "Kill switch" not in events[6]["payload"]["error"]
    approvals = [r for r in h.safety.audit.read() if r["event_type"] == "approval"]
    assert len(approvals) == 1 and approvals[0]["actor"] == "owner"
    assert approvals[0]["payload"]["decision"] == "approved"
    assert h.safety.audit.verify() == len(h.safety.audit.read())
    raw = h.audit_path.read_text()
    assert token not in raw and "garbage" not in raw


# ---- the store itself --------------------------------------------------------------------------

def test_store_keeps_only_hashes_and_private_file(tmp_path):
    store = ApprovalStore(tmp_path)
    req = store.request({"kind": "x", "n": 1}, "test")
    token, _ = store.approve(req.request_id, "owner")
    text = store.path.read_text()
    assert token not in text
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert "token_hash" not in json.dumps(store.list(include_closed=True))


def test_binding_hash_is_order_independent_and_param_sensitive():
    a = {"incident_id": "i", "params": {"a": 1, "b": 2}}
    assert binding_hash(a) == binding_hash({"params": {"b": 2, "a": 1}, "incident_id": "i"})
    assert binding_hash(a) != binding_hash({"incident_id": "i", "params": {"a": 1, "b": 3}})


def _consume_in_process(data_dir, token, binding, queue):
    try:
        ApprovalStore(data_dir).consume(token, binding)
        queue.put("ok")
    except ApprovalError:
        queue.put("refused")


def test_concurrent_processes_consume_once(tmp_path):
    store = ApprovalStore(tmp_path)
    binding = {"kind": "x"}
    req = store.request(binding, "test")
    token, _ = store.approve(req.request_id, "owner")
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_consume_in_process, args=(tmp_path, token, binding, queue))
             for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    results = sorted(queue.get(timeout=5) for _ in procs)
    assert results == ["ok", "refused", "refused", "refused"]


# ---- approve CLI -------------------------------------------------------------------------------

def _cli(argv, monkeypatch, tmp_path, v2="true"):
    monkeypatch.setenv("CHAOS_PILOT_V2", v2)
    monkeypatch.setenv("CHAOS_PILOT_DATA_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)  # no stray chaos-pilot.yaml
    out, err = io.StringIO(), io.StringIO()
    code = approve_cli.main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_list_approve_reject(tmp_path, monkeypatch):
    store = ApprovalStore(tmp_path)
    r1 = store.request({"kind": "a"}, "rollback_to_previous_revision on payments-api in prod")
    r2 = store.request({"kind": "b"}, "chaos experiment stop_task on payments-api in staging")

    code, out, _ = _cli(["list"], monkeypatch, tmp_path)
    assert code == 0 and r1.request_id in out and r2.request_id in out

    code, out, _ = _cli(["approve", r1.request_id], monkeypatch, tmp_path)
    assert code == 0
    token = out.strip().splitlines()[-1]
    assert store.check(token, {"kind": "a"}) == r1.request_id

    code, out, _ = _cli(["reject", r2.request_id], monkeypatch, tmp_path)
    assert code == 0 and "Rejected" in out

    code, _, err = _cli(["approve", r2.request_id], monkeypatch, tmp_path)
    assert code == 1 and "already rejected" in err
    code, _, err = _cli(["approve", "nope"], monkeypatch, tmp_path)
    assert code == 1 and "No approval request" in err

    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [a["payload"]["decision"] for a in audit] == ["approved", "rejected"]
    assert token not in (tmp_path / "audit.jsonl").read_text()


def test_cli_refuses_without_v2_flag(tmp_path, monkeypatch):
    code, out, err = _cli(["list"], monkeypatch, tmp_path, v2="false")
    assert code == 2 and "CHAOS_PILOT_V2" in err and out == ""
