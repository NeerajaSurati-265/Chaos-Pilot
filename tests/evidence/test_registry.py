"""Registry and run_tool(): validation, clamping, errors as data, redaction BEFORE
truncation, result shape, one audit event per run, Claude tool definitions."""
import json

import pytest
from jsonschema import Draft202012Validator

from chaos_pilot.evidence.errors import EvidenceError
from chaos_pilot.evidence.redact import redact
from chaos_pilot.evidence.registry import (
    TOOL_NAME,
    EvidenceRegistry,
    Output,
    evidence_tool,
    run_tool,
)
from chaos_pilot.evidence.tools import REGISTRY
from tests.evidence.conftest import END

EXPECTED_TOOLS = {
    "list_services", "get_service_events", "get_stopped_tasks", "get_recent_deployments",
    "diff_task_definitions", "get_logs", "get_metrics", "get_alarm_history",
    "get_target_health", "describe_security_group_rules", "check_path", "get_recent_changes",
}
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


def test_registry_has_exactly_the_spec_tools():
    assert set(REGISTRY.names()) == EXPECTED_TOOLS


def test_tool_definitions_are_valid_claude_tool_schemas():
    definitions = REGISTRY.tool_definitions()
    assert len(definitions) == len(EXPECTED_TOOLS)
    for d in definitions:
        assert set(d) == {"name", "description", "input_schema"}
        assert TOOL_NAME.match(d["name"])
        assert 20 < len(d["description"]) < 1024
        schema = d["input_schema"]
        Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object"
        assert set(schema["required"]) <= set(schema["properties"])
        for prop in schema["properties"].values():
            assert prop["type"] in ("string", "integer") and prop.get("description")
        json.dumps(d)  # plain JSON


# ---- a private registry with fake tools for the generic behaviour ------------------------------

@pytest.fixture
def reg():
    r = EvidenceRegistry()

    @evidence_tool("echo", "Echo test tool.",
                   {"n": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2,
                          "description": "count"},
                    "word": {"type": "string", "enum": ["a", "b"], "description": "w"}},
                   max_items=3, max_chars=2000, max_field_chars=100, registry=r)
    def echo(aws, scope, n, word=None):
        return Output(items=[{"i": i, "word": word} for i in range(n)])

    @evidence_tool("blob", "Returns one text value.", {"text": {"type": "string", "description": "t"}},
                   required=("text",), max_items=10, max_chars=5000, max_field_chars=100,
                   registry=r)
    def blob(aws, scope, text):
        return Output(data={"text": text})

    @evidence_tool("lines", "Returns many lines.", {"text": {"type": "string", "description": "t"}},
                   required=("text",), max_items=100, max_chars=1200, max_field_chars=1000,
                   registry=r)
    def lines(aws, scope, text):
        return Output(items=[{"line": text} for _ in range(10)])

    @evidence_tool("crash", "Raises.", registry=r)
    def crash(aws, scope):
        raise RuntimeError("bug with password=hunter2hunter2")

    @evidence_tool("refuse", "Raises EvidenceError.", registry=r)
    def refuse(aws, scope):
        raise EvidenceError("NoLogs", "no logs", "hint")

    return r


@pytest.fixture
def go(reg, scope, audit):
    def _go(name, args=None):
        return run_tool(name, args, scope, aws=None, audit=audit, registry=reg,
                        clock=lambda: END, timer=lambda: 0.0)
    return _go


def test_result_shape(go):
    r = go("echo", {"n": 2, "word": "a"})
    assert set(r) == {"tool", "scope", "collected_at", "untrusted", "truncated", "notes", "items"}
    assert r["untrusted"] is True and r["truncated"] is False
    assert r["scope"]["cluster"] == "shopease-staging"
    assert r["collected_at"] == END.isoformat()
    assert r["items"] == [{"i": 0, "word": "a"}, {"i": 1, "word": "a"}]


def test_defaults_are_filled(go):
    assert len(go("echo")["items"]) == 2


@pytest.mark.parametrize("value, expected, note", [
    (50, 3, "n clamped from 50 to 5"),   # clamped to 5, then max_items 3
    (0, 1, "n clamped from 0 to 1"),
])
def test_integers_are_clamped_with_a_note(go, value, expected, note):
    r = go("echo", {"n": value})
    assert note in r["notes"] and len(r["items"]) == expected


def test_max_items_marks_truncated(go):
    r = go("echo", {"n": 5})
    assert r["truncated"] is True and len(r["items"]) == 3
    assert "showing 3 of 5 items" in r["notes"]


@pytest.mark.parametrize("args, message", [
    ({"bogus": 1}, "Unknown argument"),
    ({"n": "3"}, "must be an integer"),
    ({"n": True}, "must be an integer"),
    ({"word": "c"}, "must be one of"),
    ({"word": ""}, "non-empty string"),
    ("not a dict", "must be an object"),
])
def test_invalid_arguments_are_error_results(go, args, message):
    r = go("echo", args)
    assert r["error"]["code"] == "InvalidArgument" and message in r["error"]["message"]
    assert "items" not in r


def test_missing_required_argument(go):
    assert go("blob", {})["error"]["code"] == "InvalidArgument"


def test_unknown_tool_is_an_error_result(go):
    r = go("nope")
    assert r["error"]["code"] == "UnknownTool" and "echo" in r["error"]["hint"]


def test_tool_crash_is_an_error_result_not_an_exception(go):
    r = go("crash")
    assert r["error"]["code"] == "InternalError"
    assert "hunter2" not in json.dumps(r)


def test_evidence_error_passes_through(go):
    assert go("refuse")["error"] == {"code": "NoLogs", "message": "no logs", "hint": "hint"}


def test_long_values_are_shortened_with_marker(go):
    r = go("blob", {"text": "x" * 500})
    assert r["truncated"] is True
    assert len(r["data"]["text"]) == 100 and r["data"]["text"].endswith("…[cut]")


def test_max_chars_drops_items(go):
    r = go("lines", {"text": "y" * 200})
    assert r["truncated"] is True
    assert len(json.dumps(r)) <= 1200 and 0 < len(r["items"]) < 10
    assert any("dropped" in n for n in r["notes"])


@pytest.mark.parametrize("offset", range(84, 100, 3))
def test_secret_straddling_the_cut_point_never_leaks(go, offset):
    """max_field_chars is 100: put an AWS key so the cut lands inside it."""
    text = "a" * (offset - 1) + " " + AWS_KEY + " tail"  # key starts at `offset`
    # Show the danger is real: truncating first would leave a prefix the pattern misses.
    naive = redact(text[:94] + "…[cut]").text
    if offset < 94 < offset + len(AWS_KEY):
        assert AWS_KEY[: 94 - offset] in naive
    r = go("blob", {"text": text})
    dumped = json.dumps(r)
    for n in range(4, len(AWS_KEY) + 1):
        for i in range(len(AWS_KEY) - n + 1):
            assert AWS_KEY[i:i + n] not in dumped


def test_secret_straddling_item_cut_never_leaks(go):
    secret = "postgres://admin:Sup3rS3cretPw@db.internal:5432/cart"
    r = go("lines", {"text": "z" * 150 + secret})
    dumped = json.dumps(r)
    assert "Sup3r" not in dumped and "S3cret" not in dumped


def test_one_audit_event_per_run_and_chain_verifies(go, audit):
    go("echo", {"n": 9})
    go("blob", {"text": "token=abcdefghijklmnop"})
    go("nope")
    go("crash")
    events = audit.read()
    assert [e["event_type"] for e in events] == ["tool_call"] * 4
    first = events[0]["payload"]
    assert first["tool"] == "echo" and first["args"] == {"n": 9}
    assert first["clamped"] == ["n clamped from 9 to 5"]
    assert first["item_count"] == 3 and first["truncated"] is True
    assert first["env"] == "staging" and first["duration_ms"] == 0.0
    assert events[2]["payload"]["error"] == "UnknownTool"
    assert events[3]["payload"]["error"] == "InternalError"
    assert "abcdefghijklmnop" not in audit.path.read_text()
    assert audit.verify() == 4


def test_duplicate_or_bad_names_are_refused():
    r = EvidenceRegistry()
    evidence_tool("ok_name", "d", registry=r)(lambda aws, scope: Output())
    with pytest.raises(ValueError, match="duplicate"):
        evidence_tool("ok_name", "d", registry=r)(lambda aws, scope: Output())
    with pytest.raises(ValueError, match="invalid"):
        evidence_tool("bad name!", "d", registry=r)(lambda aws, scope: Output())
