import contextlib
import fcntl
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from chaos_pilot.incidents.models import utc_now

logger = logging.getLogger(__name__)


class Aborted(Exception):
    """Raised at a checkpoint when the kill switch has stopped the run."""

    def __init__(self, reason: str, where: str):
        super().__init__(f"{reason} (at {where})")
        self.reason = reason
        self.where = where


class KillSwitch:
    """In-memory runtime kill switch shared by the app, the pipeline and scenarios.

    Not persisted: a restart releases it. engage_count increases on every
    released → engaged change, so a run that started earlier still sees an
    engage that was released again before its next checkpoint.
    """

    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks = []
        self.engage_count = 0
        self.reason: str | None = None
        self.engaged_at: datetime | None = None

    @property
    def engaged(self) -> bool:
        return self._event.is_set()

    def on_engage(self, callback):
        self._callbacks.append(callback)

    def engage(self, reason: str) -> bool:
        """True if this call engaged it, False if it already was (first reason kept)."""
        with self._lock:
            if self._event.is_set():
                logger.warning(
                    "Kill switch engage ignored at %s, already engaged since %s: %s",
                    utc_now().isoformat(), self.engaged_at.isoformat(), reason,
                )
                return False
            self.engage_count += 1
            self.reason = reason
            self.engaged_at = utc_now()
            self._event.set()
            logger.warning(
                "Kill switch ENGAGED at %s: %s", self.engaged_at.isoformat(), reason
            )
        for callback in self._callbacks:
            callback()
        return True

    def release(self) -> bool:
        with self._lock:
            if not self._event.is_set():
                logger.info("Kill switch release at %s: was not engaged", utc_now().isoformat())
                return False
            self._event.clear()
            self.engaged_at = None
            logger.warning(
                "Kill switch RELEASED at %s (was engaged for: %s)",
                utc_now().isoformat(), self.reason,
            )
            return True

    def status(self) -> dict:
        return {
            "engaged": self.engaged,
            "reason": self.reason if self.engaged else None,
            "engaged_at": self.engaged_at.isoformat() if self.engaged_at else None,
        }

    def guard(self) -> "RunGuard":
        return RunGuard(self)

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; returns early (True) when engaged."""
        return self._event.wait(seconds)


STATE_FILE = "killswitch.json"
MARKER_FILE = "killswitch.created"
LOCK_FILE = "killswitch.lock"
UNREADABLE = "kill switch state file is missing, unreadable or corrupt (fail closed)"


class FileKillSwitch:
    """The kill switch shared by separate processes (dashboard, MCP server, CLI), v2 only.

    Same interface as KillSwitch. The state lives in <data_dir>/killswitch.json, written
    atomically (temp file + replace) under an exclusive flock. Every read goes to the file, so
    an engage in one process is seen by the others at their next checkpoint; engage_count is
    stored too, so RunGuard's "an engage sticks for the run" works across processes.

    Fail closed: a fresh data dir gets a released state file plus a marker. From then on the
    file is expected, and if it is missing, unreadable or corrupt the switch reads as ENGAGED
    (logged). Only an explicit release() writes a valid file again.
    """

    def __init__(self, data_dir: str | Path, *, poll_seconds: float = 1.0,
                 sleeper: Callable[[float], None] = time.sleep,
                 clock: Callable[[], datetime] = utc_now):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / STATE_FILE
        self.marker = self.data_dir / MARKER_FILE
        self.lock_path = self.data_dir / LOCK_FILE
        self.poll_seconds = poll_seconds
        self._sleep = sleeper
        self._clock = clock
        self._callbacks = []
        self._warned = False
        with self._locked():
            if not self.path.exists() and not self.marker.exists():
                self._write({"engaged": False, "reason": None, "engaged_at": None,
                             "engage_count": 0})
                self.marker.write_text("created\n", encoding="utf-8")

    # ---- file ----------------------------------------------------------------------------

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

    def _write(self, state: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.data_dir, prefix=".killswitch.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def _read(self) -> dict | None:
        """The stored state, or None when it cannot be trusted."""
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if (isinstance(state, dict) and isinstance(state.get("engaged"), bool)
                    and isinstance(state.get("engage_count"), int)
                    and not isinstance(state.get("engage_count"), bool)):
                self._warned = False
                return state
        except (OSError, ValueError):
            pass
        if not self._warned:
            logger.error("Kill switch: %s (%s); treating it as ENGAGED", UNREADABLE, self.path)
            self._warned = True
        return None

    # ---- KillSwitch interface ----------------------------------------------------------------

    @property
    def engaged(self) -> bool:
        state = self._read()
        return True if state is None else state["engaged"]

    @property
    def reason(self) -> str | None:
        state = self._read()
        return UNREADABLE if state is None else state.get("reason")

    @property
    def engaged_at(self) -> datetime | None:
        state = self._read()
        stamp = None if state is None else state.get("engaged_at")
        return datetime.fromisoformat(stamp) if stamp else None

    @property
    def engage_count(self) -> int:
        state = self._read()
        return -1 if state is None else state["engage_count"]

    def on_engage(self, callback):
        self._callbacks.append(callback)

    def engage(self, reason: str) -> bool:
        with self._locked():
            state = self._read()
            if state is not None and state["engaged"]:
                logger.warning("Kill switch engage ignored, already engaged since %s: %s",
                               state.get("engaged_at"), reason)
                return False
            count = (state or {}).get("engage_count", 0)
            now = self._clock().isoformat()
            self._write({"engaged": True, "reason": reason, "engaged_at": now,
                         "engage_count": max(count, 0) + 1})
            logger.warning("Kill switch ENGAGED at %s: %s", now, reason)
        for callback in self._callbacks:
            callback()
        return True

    def release(self) -> bool:
        """Explicit human action; also repairs a missing or corrupt state file."""
        with self._locked():
            state = self._read()
            if state is not None and not state["engaged"]:
                logger.info("Kill switch release: was not engaged")
                return False
            count = (state or {}).get("engage_count", 0)
            self._write({"engaged": False, "reason": (state or {}).get("reason"),
                         "engaged_at": None, "engage_count": max(count, 0)})
            logger.warning("Kill switch RELEASED at %s", self._clock().isoformat())
            return True

    def status(self) -> dict:
        state = self._read()
        if state is None:
            return {"engaged": True, "reason": UNREADABLE, "engaged_at": None}
        return {
            "engaged": state["engaged"],
            "reason": state.get("reason") if state["engaged"] else None,
            "engaged_at": state.get("engaged_at"),
        }

    def guard(self) -> "RunGuard":
        return RunGuard(self)

    def wait(self, seconds: float) -> bool:
        """Poll the file for up to `seconds`; True as soon as it reads engaged."""
        waited = 0.0
        while True:
            if self.engaged:
                return True
            if waited >= seconds:
                return False
            step = min(self.poll_seconds, seconds - waited)
            self._sleep(step)
            waited += step


class RunGuard:
    """The kill switch as seen by one run, fixed at the engage count when it started.

    An engage sticks for the run: it aborts even if released before the next checkpoint.
    """

    def __init__(self, switch: KillSwitch):
        self.switch = switch
        self.start_count = switch.engage_count

    @property
    def engaged(self) -> bool:
        return self.switch.engaged or self.switch.engage_count != self.start_count

    def checkpoint(self, where: str):
        if self.engaged:
            raise Aborted(self.switch.reason or "kill switch engaged", where)

    def pause(self, seconds: float, where: str):
        """Sleep that ends immediately on engage, then abort."""
        self.switch.wait(seconds)
        self.checkpoint(where)
