"""Approvals issued by a human, never by the MCP client.

Flow: a changing MCP call without an approval value creates a *pending request* here. The
owner approves it outside the MCP conversation (approve_cli.py today, the dashboard in M5),
which creates a one-time approval value. The owner hands that value to the client, and the
next call presents it.

- The value comes from secrets.token_urlsafe(32). Only its sha256 is stored; the plain value
  is returned once by approve() and never written anywhere.
- It is single use and expires `ttl` seconds after approval (default 15 min). A pending
  request expires `ttl` seconds after it was created.
- It is bound to the *whole planned call*: a sha256 over canonical JSON of the kind, the
  incident, the action, the target, the env and the parameters. If anything in the plan
  changes between approval and use, the value no longer matches.
- It lives in one JSON file in Chaos-Pilot's data dir, shared by the MCP server and the CLI
  (separate processes). Every read-modify-write holds an exclusive fcntl lock on a sidecar
  lock file. Writes go to a temp file that then replaces the original (atomic), with mode 0600.
"""
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

DEFAULT_TTL_SECONDS = 15 * 60
FILE_NAME = "approvals.json"
LOCK_NAME = "approvals.lock"

PENDING, APPROVED, REJECTED, USED = "pending", "approved", "rejected", "used"


class ApprovalError(Exception):
    """The approval value or request cannot be used. The message is safe to show."""


def binding_hash(binding: dict) -> str:
    """sha256 over the canonical JSON of everything the approval covers."""
    canonical = json.dumps(binding, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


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
            return {"requests": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("requests"), dict):
            raise ApprovalError(f"{self.path} is not a valid approvals file")
        return data

    def _save(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.data_dir, prefix=".approvals.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def _now(self) -> datetime:
        return self._clock()

    @staticmethod
    def _expired(stamp: str, now: datetime) -> bool:
        return datetime.fromisoformat(stamp) <= now

    # ---- requests (created by the MCP layer) -----------------------------------------------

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
                "token_hash": None,
                "token_expires_at": None,
                "decided_by": None,
                "decided_at": None,
                "used_at": None,
            }
            data["requests"][rid] = rec
            self._save(data)
        return PendingRequest(rid, summary, rec["created_at"], rec["expires_at"], reused=False)

    # ---- human decisions (CLI today, dashboard in M5) --------------------------------------

    def list(self, include_closed: bool = False) -> list[dict]:
        """Requests without any hash, newest first. Expired pending ones show as expired."""
        now = self._now()
        with self._locked():
            data = self._load()
        out = []
        for rid, rec in data["requests"].items():
            status = rec["status"]
            if status == PENDING and self._expired(rec["expires_at"], now):
                status = "expired"
            if status == APPROVED and self._expired(rec["token_expires_at"], now):
                status = "expired"
            if not include_closed and status != PENDING:
                continue
            out.append({
                "request_id": rid,
                "summary": rec["summary"],
                "status": status,
                "created_at": rec["created_at"],
                "expires_at": rec["expires_at"],
                "decided_by": rec["decided_by"],
            })
        return sorted(out, key=lambda r: r["created_at"], reverse=True)

    def approve(self, request_id: str, actor: str) -> tuple[str, str]:
        """Approve a pending request. Returns (approval value, expires_at). Shown once."""
        now = self._now()
        token = secrets.token_urlsafe(32)
        with self._locked():
            data = self._load()
            rec = self._open_request(data, request_id, now)
            rec.update(
                status=APPROVED,
                token_hash=_token_hash(token),
                token_expires_at=(now + self.ttl).isoformat(),
                decided_by=actor,
                decided_at=now.isoformat(),
            )
            self._save(data)
        self._record(actor, request_id, rec, "approved")
        return token, rec["token_expires_at"]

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

    # ---- use (MCP layer) -------------------------------------------------------------------

    def _match(self, data: dict, token: str, binding: dict, now: datetime) -> tuple[str, dict]:
        if not isinstance(token, str) or not token:
            raise ApprovalError("Approval value is empty")
        wanted = _token_hash(token)
        for rid, rec in data["requests"].items():
            stored = rec.get("token_hash")
            if stored and hmac.compare_digest(stored, wanted):
                break
        else:
            raise ApprovalError("Approval value is not valid")
        if rec["status"] == USED:
            raise ApprovalError(f"Approval for request {rid} was already used")
        if rec["status"] != APPROVED:
            raise ApprovalError(f"Request {rid} is {rec['status']}, not approved")
        if self._expired(rec["token_expires_at"], now):
            raise ApprovalError(f"Approval for request {rid} expired at {rec['token_expires_at']}")
        if not hmac.compare_digest(rec["binding_hash"], binding_hash(binding)):
            raise ApprovalError(
                f"Approval for request {rid} was issued for a different call "
                f"({rec['summary']}); the incident, action, target, env or parameters differ"
            )
        return rid, rec

    def check(self, token: str, binding: dict) -> str:
        """Raise ApprovalError unless the value is valid for exactly this call. No side effects."""
        now = self._now()
        with self._locked():
            rid, _ = self._match(self._load(), token, binding, now)
        return rid

    def consume(self, token: str, binding: dict) -> str:
        """Check and mark used, atomically. A second consume of the same value fails."""
        now = self._now()
        with self._locked():
            data = self._load()
            rid, rec = self._match(data, token, binding, now)
            rec.update(status=USED, used_at=now.isoformat())
            self._save(data)
        return rid
