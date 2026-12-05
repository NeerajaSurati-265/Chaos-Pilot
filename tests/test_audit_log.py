import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from botocore.stub import Stubber

from chaos_pilot.audit.log import (
    GENESIS_HASH,
    AuditLog,
    AuditLogCorrupt,
    EventType,
    PlannedCall,
    perform,
)
from chaos_pilot.core.aws import make_client

AWS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "data" / "audit.jsonl"


@pytest.fixture
def audit(log_path):
    return AuditLog(log_path, clock=Clock())


def lines(path):
    return path.read_text().splitlines()


def test_nothing_is_created_until_the_first_record(log_path, audit):
    assert not log_path.parent.exists()
    assert audit.read() == []
    assert audit.verify() == 0
    audit.record("system", EventType.PROPOSAL, {"action": "x"})
    assert log_path.exists()


def test_records_have_required_fields_and_append_in_order(log_path, audit):
    audit.record("agent", EventType.PROPOSAL, {"action": "force_new_deployment"})
    audit.record("policy", EventType.POLICY_DECISION, {"decision": "HUMAN_APPROVAL"})
    audit.record("user:owner", EventType.APPROVAL, {"approved": True})
    audit.record("remediation", "action_executed", {"call": "UpdateService"})
    audit.record("remediation", EventType.ACTION_RESULT, {"succeeded": True})

    records = audit.read()
    assert [r["seq"] for r in records] == [1, 2, 3, 4, 5]
    assert [r["event_type"] for r in records] == [
        "proposal", "policy_decision", "approval", "action_executed", "action_result",
    ]
    assert records[2]["actor"] == "user:owner"
    assert records[0]["prev_hash"] == GENESIS_HASH
    for prev, cur in zip(records, records[1:]):
        assert cur["prev_hash"] == prev["hash"]
        assert cur["ts"] > prev["ts"]
    assert all(datetime.fromisoformat(r["ts"]).tzinfo is not None for r in records)
    assert len(lines(log_path)) == 5
    assert audit.verify() == 5


def test_unknown_event_type_is_refused(audit):
    with pytest.raises(ValueError):
        audit.record("x", "rewrite_history", {})


def test_api_has_no_way_to_change_or_remove_records():
    public = {name for name in dir(AuditLog) if not name.startswith("_")}
    assert public == {"record", "read", "verify"}


def test_writes_only_append(log_path, audit):
    audit.record("a", EventType.PROPOSAL, {"n": 1})
    first = log_path.read_text()
    audit.record("a", EventType.PROPOSAL, {"n": 2})
    assert log_path.read_text().startswith(first)


def test_reopened_log_keeps_old_lines_and_continues_the_chain(log_path, audit):
    audit.record("a", EventType.PROPOSAL, {"n": 1})
    audit.record("a", EventType.PROPOSAL, {"n": 2})
    before = lines(log_path)

    reopened = AuditLog(log_path)
    reopened.record("b", EventType.APPROVAL, {"n": 3})

    after = lines(log_path)
    assert after[:2] == before
    assert json.loads(after[2])["seq"] == 3
    assert reopened.verify() == 3


@pytest.mark.parametrize("tamper", ["edit", "delete", "reorder", "insert"])
def test_verify_detects_tampering(log_path, audit, tamper):
    for n in range(4):
        audit.record("a", EventType.PROPOSAL, {"n": n})
    rows = lines(log_path)
    if tamper == "edit":
        record = json.loads(rows[1])
        record["payload"]["n"] = 99
        rows[1] = json.dumps(record, sort_keys=True)
    elif tamper == "delete":
        del rows[1]
    elif tamper == "reorder":
        rows[1], rows[2] = rows[2], rows[1]
    else:
        rows.insert(2, rows[1])
    log_path.write_text("\n".join(rows) + "\n")

    with pytest.raises(AuditLogCorrupt):
        AuditLog(log_path).verify()


def test_payload_secrets_are_redacted_on_disk(log_path, audit):
    audit.record(
        "agent",
        EventType.PROPOSAL,
        {
            "evidence": f"log line: aws key {AWS_KEY_ID} password=hunter2",
            "env": {"password": "plain", "DATABASE_URL": "postgres://u:pw@db/x"},
            "who": "ops@example.com",
        },
    )
    raw = log_path.read_text()
    for secret in (AWS_KEY_ID, "hunter2", '"plain"', "u:pw", "ops@example.com"):
        assert secret not in raw
    assert audit.verify() == 1


# ------------------------------------------------------------------ perform / dry-run

def update_service_call():
    return PlannedCall(
        service="ecs",
        operation="UpdateService",
        params={"cluster": "shop-staging", "service": "payments-api", "desiredCount": 4},
    )


def test_dry_run_records_the_exact_call_and_executes_nothing(audit):
    ecs = make_client("ecs", region_name="eu-west-1")
    invoke = Mock(side_effect=lambda: ecs.update_service(
        cluster="shop-staging", service="payments-api", desiredCount=4
    ))
    with Stubber(ecs) as stub:  # no queued responses: any real call would raise
        result = perform(
            audit, update_service_call(), invoke,
            dry_run=True, actor="remediation", incident_id="inc-7",
        )
        stub.assert_no_pending_responses()

    assert result is None
    invoke.assert_not_called()
    [record] = audit.read()
    assert record["event_type"] == "action_dry_run"
    assert record["payload"] == {
        "incident_id": "inc-7",
        "executed": False,
        "call": {
            "service": "ecs",
            "operation": "UpdateService",
            "params": {"cluster": "shop-staging", "service": "payments-api", "desiredCount": 4},
        },
    }


def test_real_run_records_executed_and_result(audit):
    ecs = make_client("ecs", region_name="eu-west-1")
    with Stubber(ecs) as stub:
        stub.add_response(
            "update_service",
            {"service": {"serviceName": "payments-api", "desiredCount": 4}},
            {"cluster": "shop-staging", "service": "payments-api", "desiredCount": 4},
        )
        result = perform(
            audit, update_service_call(),
            lambda: ecs.update_service(
                cluster="shop-staging", service="payments-api", desiredCount=4
            ),
            dry_run=False, actor="remediation", incident_id="inc-7",
        )
        stub.assert_no_pending_responses()

    assert result["service"]["desiredCount"] == 4
    executed, outcome = audit.read()
    assert executed["event_type"] == "action_executed"
    assert outcome["event_type"] == "action_result"
    assert outcome["payload"]["succeeded"] is True
    assert audit.verify() == 2


def test_failed_call_is_recorded_and_re_raised(audit):
    ecs = make_client("ecs", region_name="eu-west-1")
    with Stubber(ecs) as stub:
        stub.add_client_error("update_service", "AccessDeniedException", "not tagged")
        with pytest.raises(Exception, match="not tagged"):
            perform(
                audit, update_service_call(),
                lambda: ecs.update_service(
                    cluster="shop-staging", service="payments-api", desiredCount=4
                ),
                dry_run=False, actor="remediation", incident_id="inc-7",
            )
    executed, outcome = audit.read()
    assert outcome["payload"]["succeeded"] is False
    assert "AccessDeniedException" in outcome["payload"]["error"]
