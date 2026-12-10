import contextlib
import fcntl
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from threading import Lock

from chaos_pilot.incidents.models import Incident

logger = logging.getLogger(__name__)
_ID = re.compile(r"^inc-[0-9a-f]{8}$")


class IncidentStore:
    """In-memory store. The MVP scope guard rules out a database for now."""

    def __init__(self):
        self._incidents: dict[str, Incident] = {}
        self._lock = Lock()

    def add(self, incident: Incident) -> Incident:
        with self._lock:
            self._incidents[incident.id] = incident
        return incident

    def get(self, incident_id: str) -> Incident | None:
        return self._incidents.get(incident_id)

    def list(self) -> list[Incident]:
        return list(self._incidents.values())


class JsonIncidentStore:
    """v2 incidents, one JSON file each under <data_dir>/incidents/ (M5).

    Shared by the dashboard, the MCP server and the CLI: every read goes to disk, writes are
    atomic (temp file + replace, mode 0600) under an exclusive flock, so incidents opened in
    one process are visible in the others and survive restarts. A file that cannot be read
    is skipped in list() and logged; get() of it raises.
    """

    def __init__(self, data_dir: str | Path):
        self.dir = Path(data_dir) / "incidents"
        self.lock_path = Path(data_dir) / "incidents.lock"

    @contextlib.contextmanager
    def locked(self):
        """Hold the store lock (also around a read-modify-write of one incident)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _path(self, incident_id: str) -> Path:
        if not _ID.match(incident_id or ""):
            raise KeyError(incident_id)
        return self.dir / f"{incident_id}.json"

    def save(self, incident) -> None:
        """Write an IncidentV2. Call inside locked() when it was read-modified-written."""
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".inc.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(incident.to_dict(), f, indent=2, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path(incident.id))
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def add(self, incident):
        with self.locked():
            self.save(incident)
        return incident

    def get(self, incident_id: str):
        from chaos_pilot.incidents.v2 import IncidentV2
        try:
            path = self._path(incident_id)
        except KeyError:
            return None
        if not path.exists():
            return None
        return IncidentV2.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list(self) -> list:
        from chaos_pilot.incidents.v2 import IncidentV2
        out = []
        if not self.dir.exists():
            return out
        for path in self.dir.glob("inc-*.json"):
            try:
                out.append(IncidentV2.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError, TypeError) as exc:
                logger.error("Skipping unreadable incident file %s: %s", path, exc)
        return sorted(out, key=lambda i: i.opened_at, reverse=True)

    def update(self, incident_id: str, change) -> object:
        """Read, apply change(incident), write, all under the lock. Returns the incident."""
        with self.locked():
            incident = self.get(incident_id)
            if incident is None:
                raise KeyError(incident_id)
            change(incident)
            self.save(incident)
            return incident
