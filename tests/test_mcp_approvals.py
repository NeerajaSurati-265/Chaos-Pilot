"""MCP approvals (v2 M6a, reworked in M5): human-issued, single use, expiring, bound to the full
planned call, with no approval value at all, and checked together with the kill switch.
The approvals file fails closed when it is missing (after it existed), unreadable or corrupt."""
import io
import json
import logging
import multiprocessing
import os
import stat

import pytest
from mcp import Client

from chaos_pilot.mcp_server import approve_cli
from chaos_pilot.mcp_server.approvals import (
    ApprovalError,
    ApprovalStore,
    ApprovalsUnavailable,
    binding_hash,
)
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
    assert "dashboard" in req["detail"] and "no approval value" in req["detail"]
    assert again["request_id"] == req["request_id"]  # an open request is reused
    pending = h.approvals.list()
    assert [p["request_id"] for p in pending] == [req["request_id"]]
    assert "rollback_to_previous_revision on payments-api in prod" in pending[0]["summary"]
    assert pending[0]["kind"] == "apply_fix" and pending[0]["incident_id"] == iid
    assert h.service.applied == []
    assert h.safety.history.actions_in_last_hour() == 0


async def test_approved_request_executes_once_then_is_refused(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert done["status"] == "executed" and done["request_id"] == req["request_id"]
        assert "Nothing real was changed" in done["detail"]
        again = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert "already applied" in again
        rec = ok(await c.call_tool("verify_recovery", {"incident_id": iid}))
        assert rec["recovered"] is True
    assert len(h.service.applied) == 1
    assert h.safety.history.services_changed(iid) == {"payments-api"}
    assert h.approvals.status_for(fix_binding(h.service.plan_fix(iid)))["status"] == "used"


async def test_expired_approval_is_not_used(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        h.clock.advance(minutes=16)
        again = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert again["status"] == "awaiting_approval" and again["request_id"] != req["request_id"]
    assert h.service.applied == []


async def test_expired_request_cannot_be_approved(h):
    async with Client(h.server, raise_exceptions=True) as c:
        _, req = await _open_and_request(c)
    h.clock.advance(minutes=16)
    with pytest.raises(ApprovalError, match="expired"):
        h.approvals.approve(req["request_id"], "owner")


async def test_approval_for_other_incident_does_not_match(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid1, req1 = await _open_and_request(c)
        iid2, req2 = await _open_and_request(c)
        h.approvals.approve(req1["request_id"], "owner")
        other = ok(await c.call_tool("apply_fix", {"incident_id": iid2}))
        assert other["status"] == "awaiting_approval"
        assert other["request_id"] == req2["request_id"]
        # Still usable for the incident it was given for: nothing was consumed.
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid1}))
        assert done["status"] == "executed"
    assert [p.incident_id for p in h.service.applied] == [iid1]


async def test_approval_for_other_action_does_not_match(h):
    async with Client(h.server, raise_exceptions=True) as c:
        _, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        chaos = ok(await c.call_tool("run_chaos_experiment",
                                     {"fault": "stop_task", "target": "staging/payments-api"}))
    assert chaos["status"] == "awaiting_approval" and chaos["request_id"] != req["request_id"]
    assert h.service.chaos_runs == []


async def test_approval_is_bound_to_full_planned_call(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        # The backend's proposal changes after approval (different target revision).
        h.service.incidents[iid].fix.params["to_revision"] = 50
        h.service.incidents[iid].fix.call.params["taskDefinition"] = "payments-api:50"
        changed = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert changed["status"] == "awaiting_approval"
        assert changed["request_id"] != req["request_id"]
        # Changing only the env is caught too.
        h.service.incidents[iid].fix.params["to_revision"] = 57
        h.service.incidents[iid].fix.call.params["taskDefinition"] = "payments-api:57"
        h.service.incidents[iid].fix.env = "sandbox"
        env_changed = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert env_changed["status"] == "awaiting_approval"
        assert env_changed["request_id"] not in (req["request_id"], changed["request_id"])
    assert h.service.applied == []


async def test_plan_changing_during_the_call_is_refused(h, monkeypatch):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        real_state = h.approvals.status_for

        def state_then_change(binding):
            state = real_state(binding)
            h.service.incidents[iid].fix.call.params["taskDefinition"] = "payments-api:1"
            return state

        monkeypatch.setattr(h.approvals, "status_for", state_then_change)
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert "changed during this call" in text and h.service.applied == []


@pytest.mark.parametrize("extra", [{"approval_token": "garbage"}, {"token": "x" * 43}])
async def test_a_made_up_approval_argument_changes_nothing(h, extra):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        result = await c.call_tool("apply_fix", {"incident_id": iid, **extra})
    if not result.is_error:  # the SDK drops unknown arguments
        assert result.structured_content["status"] == "awaiting_approval"
        assert result.structured_content["request_id"] == req["request_id"]
    assert h.service.applied == []
    assert all("token" not in json.dumps(e["payload"]["args"]) for e in h.tool_events())


async def test_rejected_request_is_reported_once_then_a_new_request_opens(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.reject(req["request_id"], "owner")
        with pytest.raises(ApprovalError, match="already rejected"):
            h.approvals.approve(req["request_id"], "owner")
        rejected = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert rejected["status"] == "rejected" and rejected["request_id"] == req["request_id"]
        assert "Nothing was run" in rejected["detail"]
        new = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert new["status"] == "awaiting_approval" and new["request_id"] != req["request_id"]
    assert h.service.applied == []


async def test_kill_switch_refuses_even_with_approval(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        h.kill_switch.engage("owner pressed stop")
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert "Kill switch is engaged" in text and "owner pressed stop" in text
        # Read-only tools still work while it is engaged.
        ok(await c.call_tool("get_incident", {"incident_id": iid}))
        chaos = error_text(await c.call_tool("run_chaos_experiment",
                                             {"fault": "stop_task", "target": "payments-api"}))
        assert "Kill switch" in chaos
        # The refused call did not use the approval.
        h.kill_switch.release()
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
        assert done["status"] == "executed"
    assert len(h.service.applied) == 1


async def test_kill_switch_engaged_between_approval_check_and_run(h, monkeypatch):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        real_state = h.approvals.status_for

        def state_then_engage(binding):
            state = real_state(binding)
            h.kill_switch.engage("engaged mid-call")
            return state

        monkeypatch.setattr(h.approvals, "status_for", state_then_engage)
        text = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert "Kill switch" in text and h.service.applied == []
    assert real_state(fix_binding(h.service.plan_fix(iid)))["status"] == "approved"


async def test_policy_change_between_approval_and_run_denies(h):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        for i in range(3):  # blast radius used up after approval
            h.safety.history.record_executed(f"inc-x{i}", "cart-api", "force_new_deployment")
        result = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert result["status"] == "denied" and h.service.applied == []


async def test_chaos_run_with_approval_executes_once(h):
    args = {"fault": "add_latency", "target": "staging/checkout-api"}
    async with Client(h.server, raise_exceptions=True) as c:
        req = ok(await c.call_tool("run_chaos_experiment", args))
        h.approvals.approve(req["request_id"], "owner")
        done = ok(await c.call_tool("run_chaos_experiment", args))
        assert done["status"] == "executed"
        again = ok(await c.call_tool("run_chaos_experiment", args))
        assert again["status"] == "awaiting_approval"  # a new run needs a new approval
        assert again["request_id"] != req["request_id"]
    assert h.service.chaos_runs == [("add_latency", "staging", "checkout-api")]
    assert h.safety.history.actions_in_last_hour() == 0  # chaos is not remediation


async def test_regression_run_with_approval(h):
    async with Client(h.server, raise_exceptions=True) as c:
        req = ok(await c.call_tool("run_regression_tests", {"service": "payments-api"}))
        h.approvals.approve(req["request_id"], "owner")
        # An approval for payments-api's tests does not cover all tests.
        everything = ok(await c.call_tool("run_regression_tests", {}))
        assert everything["status"] == "awaiting_approval"
        done = ok(await c.call_tool("run_regression_tests", {"service": "payments-api"}))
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
        h.approvals.approve(req.request_id, "owner")
        result = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert result["status"] == "dry_run"
    assert result["planned_call"]["params"]["taskDefinition"] == "payments-api:57"
    assert h.service.applied == []
    assert h.approvals.status_for(binding)["status"] == "approved"  # still unused


# ---- fail closed ---------------------------------------------------------------------------

@pytest.mark.parametrize("damage", ["delete", "corrupt", "wrong_shape", "unreadable"])
async def test_damaged_approvals_file_grants_nothing(h, damage, caplog):
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        path = h.approvals.path
        if damage == "delete":
            path.unlink()
        elif damage == "corrupt":
            path.write_text("{not json")
        elif damage == "wrong_shape":
            path.write_text(json.dumps({"requests": []}))
        else:
            path.unlink()
            path.mkdir()  # reading it fails with an OSError
        with caplog.at_level(logging.ERROR, logger="chaos_pilot.mcp_server.approvals"):
            text = error_text(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert "Approval refused" in text and "nothing counts as approved" in text
    assert h.service.applied == []
    assert any("fail closed" in r.message for r in caplog.records)
    binding = fix_binding(h.service.plan_fix(iid))
    assert h.approvals.consume_approved(binding) is None
    with pytest.raises(ApprovalsUnavailable):
        h.approvals.list()


def test_fresh_data_dir_has_no_approvals_and_is_not_closed(tmp_path):
    store = ApprovalStore(tmp_path / "new")
    assert store.list() == [] and store.consume_approved({"kind": "x"}) is None
    assert store.status_for({"kind": "x"}) == {"status": "none", "request_id": None}


# ---- nothing about an approval leaks --------------------------------------------------------

async def test_no_tool_takes_or_returns_an_approval_value(h):
    async with Client(h.server, raise_exceptions=True) as c:
        tools = (await c.list_tools()).tools
        assert not any("approv" in t.name or "token" in t.name for t in tools)
        for t in tools:
            assert not any("token" in p for p in t.input_schema.get("properties", {}))
        iid, req = await _open_and_request(c)
        h.approvals.approve(req["request_id"], "owner")
        done = ok(await c.call_tool("apply_fix", {"incident_id": iid}))
    assert set(done) >= {"status", "request_id"} and done["status"] == "executed"
    stored = json.loads(h.approvals.path.read_text())["requests"][req["request_id"]]
    assert "token_hash" not in stored and "token_expires_at" not in stored


async def test_one_audit_event_per_call_and_chain_verifies(h):
    calls = 0
    async with Client(h.server, raise_exceptions=True) as c:
        iid, req = await _open_and_request(c)
        calls += 2
        await c.call_tool("apply_fix", {"incident_id": iid})  # still awaiting
        calls += 1
        h.approvals.approve(req["request_id"], "owner")
        for _ in range(2):
            await c.call_tool("apply_fix", {"incident_id": iid})
            calls += 1
        await c.call_tool("get_incident", {"incident_id": "inc-9999"})
        await c.call_tool("run_chaos_experiment", {"fault": "stop_task", "target": "prod/payments-api"})
        calls += 2

    events = h.tool_events()
    assert len(events) == calls
    statuses = [e["payload"]["status"] for e in events]
    assert statuses == ["ok", "awaiting_approval", "awaiting_approval", "executed", "refused",
                        "error", "refused"]
    assert events[1]["payload"]["approval_requested"] is True
    assert events[3]["payload"]["approval_consumed"] is True
    assert events[3]["payload"]["approval_request_id"] == req["request_id"]
    assert events[3]["payload"]["args"] == {"incident_id": iid}
    assert events[3]["payload"]["policy"]["decision"] == "HUMAN_APPROVAL"
    assert "Kill switch" not in events[6]["payload"]["error"]
    approvals = [r for r in h.safety.audit.read() if r["event_type"] == "approval"]
    assert len(approvals) == 1 and approvals[0]["actor"] == "owner"
    assert approvals[0]["payload"]["decision"] == "approved"
    assert h.safety.audit.verify() == len(h.safety.audit.read())


# ---- the store itself --------------------------------------------------------------------------

def test_store_file_is_private_and_has_no_secret_fields(tmp_path):
    store = ApprovalStore(tmp_path)
    req = store.request({"kind": "x", "n": 1}, "test")
    store.approve(req.request_id, "owner")
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    rec = json.loads(store.path.read_text())["requests"][req.request_id]
    assert rec["status"] == "approved" and not any("token" in k for k in rec)


def test_binding_hash_is_order_independent_and_param_sensitive():
    a = {"incident_id": "i", "params": {"a": 1, "b": 2}}
    assert binding_hash(a) == binding_hash({"params": {"b": 2, "a": 1}, "incident_id": "i"})
    assert binding_hash(a) != binding_hash({"incident_id": "i", "params": {"a": 1, "b": 3}})


def test_consume_only_matches_the_same_binding(tmp_path):
    store = ApprovalStore(tmp_path)
    req = store.request({"kind": "x"}, "test")
    store.approve(req.request_id, "owner")
    assert store.consume_approved({"kind": "y"}) is None
    assert store.consume_approved({"kind": "x"}) == req.request_id
    assert store.consume_approved({"kind": "x"}) is None


def _consume_in_process(data_dir, binding, queue):
    queue.put("ok" if ApprovalStore(data_dir).consume_approved(binding) else "refused")


def test_concurrent_processes_consume_once(tmp_path):
    store = ApprovalStore(tmp_path)
    binding = {"kind": "x"}
    req = store.request(binding, "test")
    store.approve(req.request_id, "owner")
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_consume_in_process, args=(tmp_path, binding, queue))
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
    assert code == 0 and "Approved request" in out and "call the same tool again" in out
    assert store.consume_approved({"kind": "a"}) == r1.request_id

    code, out, _ = _cli(["reject", r2.request_id], monkeypatch, tmp_path)
    assert code == 0 and "Rejected" in out

    code, _, err = _cli(["approve", r2.request_id], monkeypatch, tmp_path)
    assert code == 1 and "already rejected" in err
    code, _, err = _cli(["approve", "nope"], monkeypatch, tmp_path)
    assert code == 1 and "No approval request" in err

    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [a["payload"]["decision"] for a in audit] == ["approved", "rejected"]


def test_cli_reports_a_corrupt_file(tmp_path, monkeypatch):
    store = ApprovalStore(tmp_path)
    store.request({"kind": "a"}, "s")
    store.path.write_text("garbage")
    code, _, err = _cli(["list"], monkeypatch, tmp_path)
    assert code == 1 and "nothing counts as approved" in err


def test_cli_refuses_without_v2_flag(tmp_path, monkeypatch):
    code, out, err = _cli(["list"], monkeypatch, tmp_path, v2="false")
    assert code == 2 and "CHAOS_PILOT_V2" in err and out == ""
