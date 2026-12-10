"""Approvals issued by a human, never by the MCP client, and never passed through the LLM.

Flow (v2 M5): a changing call (MCP apply_fix, a dashboard incident, a chaos or regression run)
that needs approval creates a *pending request* here, bound to the exact planned call. A human
approves or rejects it outside the conversation (dashboard, or approve_cli.py). The next call
for that exact planned call finds the approved request and consumes it. No approval value is
created, shown, stored or typed anywhere, so there is nothing a model could see, guess or leak.

- Single use: consume_approved() marks the request USED atomically; a second call finds it used.
- Expiry: a pending request expires `ttl` seconds after it was created, an approval `ttl`
  seconds after it was given (default 15 min each).
- Bound to the *whole planned call*: a sha256 over canonical JSON of the kind, the incident,
  the action, the target, the env and the parameters. If anything changes, the approval does
  not match and a new request is needed.
- One JSON file in Chaos-Pilot's data dir, shared by the dashboard, the MCP server and the CLI
  (separate processes). Every read-modify-write holds an exclusive fcntl lock on a sidecar lock
  file; writes go to a temp file that replaces the original (atomic), mode 0600.
- Fail closed: once the file has been created (a marker records that), a missing, unreadable
  or corrupt file means nothing is approved: consume_approved() returns None and every other
  call raises ApprovalsUnavailable. It is logged.
"""
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 15 * 60
FILE_NAME = "approvals.json"
LOCK_NAME = "approvals.lock"
MARKER_NAME = "approvals.created"

PENDING, APPROVED, REJECTED, USED = "pending", "approved", "rejected", "used"


class ApprovalError(Exception):
    """The request cannot be approved, rejected or created. The message is safe to show."""


class ApprovalsUnavailable(ApprovalError):
    """The approvals file is missing (after it existed), unreadable or corrupt: fail closed."""


def binding_hash(binding: dict) -> str:
    """sha256 over the canonical JSON of everything the approval covers."""
    canonical = json.dumps(binding, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class PendingRequest:
    request_id: str
    summary: str
    created_at: str
    expires_at: str
    reused: bool


class ApprovalStore:
    def __init__(
        self,
        data_dir: str | Path,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
        audit=None,
    ):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FILE_NAME
        self.lock_path = self.data_dir / LOCK_NAME
        self.marker_path = self.data_dir / MARKER_NAME
        self.ttl = timedelta(seconds=ttl_seconds)
        self._clock = clock
        self._audit = audit  # chaos_pilot.audit.log.AuditLog or None

    # ---- file handling ---------------------------------------------------------------------

    @contextlib.contextmanager
    def _locked(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _load(self) -> dict:
        if not self.path.exists():
            if self.marker_path.exists():
                self._unavailable("missing")
            return {"requests": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._unavailable("unreadable or corrupt")
        if not isinstance(data, dict) or not isinstance(data.get("requests"), dict):
            self._unavailable("not a valid approvals file")
        return data

    def _unavailable(self, why: str):
        logger.error("Approvals file %s is %s: nothing counts as approved (fail closed)",
                     self.path, why)
        raise ApprovalsUnavailable(
            f"The approvals file is {why}, so nothing counts as approved. "
            f"Check {self.path} before approving anything again.")

    def _save(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.data_dir, prefix=".approvals.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            if not self.marker_path.exists():
                self.marker_path.write_text("created\n", encoding="utf-8")
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def _now(self) -> datetime:
        return self._clock()

    @staticmethod
    def _expired(stamp: str | None, now: datetime) -> bool:
        return stamp is None or datetime.fromisoformat(stamp) <= now

    # ---- requests --------------------------------------------------------------------------

    def request(self, binding: dict, summary: str) -> PendingRequest:
        """Create a pending request for this exact call, or return the open one for it."""
        digest = binding_hash(binding)
        now = self._now()
        with self._locked():
            data = self._load()
            for rid, rec in data["requests"].items():
                if (rec["binding_hash"] == digest and rec["status"] == PENDING
                        and not self._expired(rec["expires_at"], now)):
                    return PendingRequest(rid, rec["summary"], rec["created_at"],
                                          rec["expires_at"], reused=True)
            rid = uuid.uuid4().hex[:12]
            rec = {
                "summary": summary,
                "binding": binding,
                "binding_hash": digest,
                "status": PENDING,
                "created_at": now.isoformat(),
                "expires_at": (now + self.ttl).isoformat(),
                "approval_expires_at": None,
                "decided_by": None,
                "decided_at": None,
                "used_at": None,
            }
            data["requests"][rid] = rec
            self._save(data)
        return PendingRequest(rid, summary, rec["created_at"], rec["expires_at"], reused=False)

    # ---- human decisions (dashboard, approve_cli) ------------------------------------------

    def list(self, include_closed: bool = False) -> list[dict]:
        """Requests, newest first. Expired ones show as expired."""
        now = self._now()
        with self._locked():
            data = self._load()
        out = []
        for rid, rec in data["requests"].items():
            status = rec["status"]
            if status == PENDING and self._expired(rec["expires_at"], now):
                status = "expired"
            if status == APPROVED and self._expired(rec.get("approval_expires_at"), now):
                status = "expired"
            if not include_closed and status != PENDING:
                continue
            binding = rec.get("binding") or {}
            out.append({
                "request_id": rid,
                "summary": rec["summary"],
                "status": status,
                "created_at": rec["created_at"],
                "expires_at": rec["expires_at"],
                "approval_expires_at": rec.get("approval_expires_at"),
                "decided_by": rec["decided_by"],
                "kind": binding.get("kind"),
                "incident_id": binding.get("incident_id"),
            })
        return sorted(out, key=lambda r: r["created_at"], reverse=True)

    def approve(self, request_id: str, actor: str) -> str:
        """Approve a pending request. Returns when the approval expires. Nothing is handed
        out: the next call for the same planned call consumes it."""
        now = self._now()
        with self._locked():
            data = self._load()
            rec = self._open_request(data, request_id, now)
            rec.update(
                status=APPROVED,
                approval_expires_at=(now + self.ttl).isoformat(),
                decided_by=actor,
                decided_at=now.isoformat(),
            )
            self._save(data)
        self._record(actor, request_id, rec, "approved")
        return rec["approval_expires_at"]

    def reject(self, request_id: str, actor: str) -> None:
        now = self._now()
        with self._locked():
            data = self._load()
            rec = self._open_request(data, request_id, now)
            rec.update(status=REJECTED, decided_by=actor, decided_at=now.isoformat())
            self._save(data)
        self._record(actor, request_id, rec, "rejected")

    def _open_request(self, data: dict, request_id: str, now: datetime) -> dict:
        rec = data["requests"].get(request_id)
        if rec is None:
            raise ApprovalError(f"No approval request {request_id!r}")
        if rec["status"] != PENDING:
            raise ApprovalError(f"Request {request_id} is already {rec['status']}")
        if self._expired(rec["expires_at"], now):
            raise ApprovalError(f"Request {request_id} expired at {rec['expires_at']}")
        return rec

    def _record(self, actor: str, request_id: str, rec: dict, decision: str) -> None:
        if self._audit is None:
            return
        self._audit.record(actor, "approval", {
            "request_id": request_id,
            "decision": decision,
            "summary": rec["summary"],
            "binding_hash": rec["binding_hash"],
            "decided_at": rec["decided_at"],
        })

    # ---- use (MCP layer, pipeline v2) -------------------------------------------------------

    def status_for(self, binding: dict) -> dict:
        """The newest request for exactly this planned call: {status, request_id, ...}.
        status is pending, approved, rejected, used, expired or none."""
        digest = binding_hash(binding)
        now = self._now()
        with self._locked():
            data = self._load()
        matches = [(rid, rec) for rid, rec in data["requests"].items()
                   if rec["binding_hash"] == digest]
        if not matches:
            return {"status": "none", "request_id": None}
        rid, rec = max(matches, key=lambda m: m[1]["created_at"])
        status = rec["status"]
        if status == PENDING and self._expired(rec["expires_at"], now):
            status = "expired"
        if status == APPROVED and self._expired(rec.get("approval_expires_at"), now):
            status = "expired"
        return {"status": status, "request_id": rid, "summary": rec["summary"],
                "expires_at": rec["expires_at"], "decided_by": rec["decided_by"],
                "used_at": rec.get("used_at"), "reported": bool(rec.get("reported"))}

    def mark_reported(self, request_id: str) -> None:
        """Remember that a rejection was told to the caller once; the next call for the same
        planned call then opens a fresh request instead of repeating the rejection."""
        with self._locked():
            data = self._load()
            rec = data["requests"].get(request_id)
            if rec is not None and not rec.get("reported"):
                rec["reported"] = True
                self._save(data)

    def consume_approved(self, binding: dict) -> str | None:
        """Atomically find an approved, unexpired request for exactly this planned call and
        mark it used. Returns its id, or None: not approved, used, expired, or the file cannot
        be trusted (fail closed)."""
        digest = binding_hash(binding)
        now = self._now()
        try:
            with self._locked():
                data = self._load()
                for rid, rec in data["requests"].items():
                    if (rec["binding_hash"] == digest and rec["status"] == APPROVED
                            and not self._expired(rec.get("approval_expires_at"), now)):
                        rec.update(status=USED, used_at=now.isoformat())
                        self._save(data)
                        return rid
        except ApprovalsUnavailable:
            return None
        return None
