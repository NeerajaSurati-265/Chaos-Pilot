"""Append-only JSONL audit log with a hash chain, and a dry-run wrapper for actions.

One JSON object per line:
    {"seq", "ts", "actor", "event_type", "payload", "prev_hash", "hash"}

- Append-only by construction: the class has no update or delete method, and every write
  opens the file in append mode. Nothing in Chaos-Pilot rewrites it.
- Tamper-evident: hash = sha256(prev_hash + canonical JSON of the record without "hash").
  verify() recomputes the chain, so an edited, deleted or reordered line is detected.
  (This detects tampering; it cannot prevent someone with file access from rewriting the
  whole chain.)
- Payload strings are redacted (chaos_pilot/evidence/redact.py) before they reach disk.
- The file and its directory are created lazily on the first record(), so building an
  AuditLog writes nothing.
"""
import hashlib
import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from chaos_pilot.evidence.redact import redact_value

GENESIS_HASH = "0" * 64


class EventType(str, Enum):
    PROPOSAL = "proposal"
    POLICY_DECISION = "policy_decision"
    APPROVAL = "approval"
    ACTION_PLANNED = "action_planned"
    ACTION_DRY_RUN = "action_dry_run"
    ACTION_EXECUTED = "action_executed"
    ACTION_RESULT = "action_result"
    # Reserved for M4 (investigation agent).
    TOOL_CALL = "tool_call"
    LLM_REQUEST = "llm_request"
    # One per call from an MCP client (v2 M6a), kept apart from the agent's internal tool calls.
    MCP_TOOL_CALL = "mcp_tool_call"
    # One per v2 incident stage (M5 pipeline): state, note, the stage's outcome.
    INCIDENT_STAGE = "incident_stage"


class AuditLogCorrupt(Exception):
    """verify() found a line that does not belong to an unbroken chain."""


def _hash(prev_hash: str, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev_hash + canonical).encode()).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AuditLog:
    def __init__(self, path: str | Path, clock: Callable[[], datetime] = _utc_now):
        self.path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._seq: int | None = None
        self._last_hash: str | None = None

    def _load_tail(self):
        """Find the last seq and hash so a reopened log continues the chain."""
        self._seq, self._last_hash = 0, GENESIS_HASH
        if not self.path.exists():
            return
        last = None
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    last = line
        if last is not None:
            record = json.loads(last)
            self._seq, self._last_hash = record["seq"], record["hash"]

    def record(self, actor: str, event_type: EventType | str, payload: dict | None = None) -> dict:
        """Append one event and return the record as written (redacted)."""
        event = EventType(event_type).value
        clean_payload, _counts = redact_value(dict(payload or {}))
        with self._lock:
            if self._seq is None:
                self._load_tail()
            body = {
                "seq": self._seq + 1,
                "ts": self._clock().isoformat(),
                "actor": str(actor),
                "event_type": event,
                "payload": clean_payload,
                "prev_hash": self._last_hash,
            }
            record = {**body, "hash": _hash(self._last_hash, body)}
            line = json.dumps(record, sort_keys=True, default=str)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
            self._seq, self._last_hash = body["seq"], record["hash"]
            return record

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def verify(self) -> int:
        """Check the whole chain. Returns the number of records; raises AuditLogCorrupt."""
        prev = GENESIS_HASH
        count = 0
        if not self.path.exists():
            return 0
        with self.path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise AuditLogCorrupt(f"line {lineno}: not JSON ({exc})") from exc
                count += 1
                body = {k: v for k, v in record.items() if k != "hash"}
                if record.get("seq") != count:
                    raise AuditLogCorrupt(
                        f"line {lineno}: seq {record.get('seq')} != expected {count}"
                    )
                if record.get("prev_hash") != prev:
                    raise AuditLogCorrupt(f"line {lineno}: prev_hash does not match line before")
                if _hash(prev, body) != record.get("hash"):
                    raise AuditLogCorrupt(f"line {lineno}: hash mismatch (record was edited)")
                prev = record["hash"]
        return count


@dataclass(frozen=True)
class PlannedCall:
    """Exactly what would be sent to AWS: service, API operation and parameters."""
    service: str
    operation: str
    params: dict = field(default_factory=dict)


def perform(
    audit: AuditLog,
    call: PlannedCall,
    invoke: Callable[[], Any],
    *,
    dry_run: bool,
    actor: str,
    incident_id: str | None = None,
) -> Any:
    """Run one infra-changing call with an audit trail, or only record it in dry-run.

    Dry-run: writes action_dry_run with the exact call and returns None; invoke is never
    called. Otherwise: action_executed before the call, action_result after it (success or
    the error). Errors are re-raised so the caller still fails the incident.
    """
    base = {"incident_id": incident_id, "call": asdict(call)}
    if dry_run:
        audit.record(actor, EventType.ACTION_DRY_RUN, {**base, "executed": False})
        return None
    audit.record(actor, EventType.ACTION_EXECUTED, base)
    try:
        result = invoke()
    except Exception as exc:
        audit.record(
            actor,
            EventType.ACTION_RESULT,
            {**base, "succeeded": False, "error": f"{type(exc).__name__}: {exc}"},
        )
        raise
    audit.record(actor, EventType.ACTION_RESULT, {**base, "succeeded": True})
    return result
