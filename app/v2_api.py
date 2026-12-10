"""Dashboard v2 API (M5): Ask, Incident and Approvals views. v2 only, localhost only.

Every route answers 404 while CHAOS_PILOT_V2 is off (v1 behaves exactly as before) and 403 to
any client that is not on this machine. Approve/reject here is the human decision the MCP
layer and the pipeline wait for; the actor is recorded as dashboard:<OS user>.
"""
import getpass
import ipaddress

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from chaos_pilot.core.config import v2_enabled
from chaos_pilot.core.pipeline_v2 import PipelineError, default_env
from chaos_pilot.mcp_server.approvals import ApprovalError, ApprovalsUnavailable

router = APIRouter()
AUDIT_MAX = 500


def _local_only(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host == "testclient":  # FastAPI's TestClient; never a network peer
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise HTTPException(status_code=403, detail="The v2 dashboard is localhost only")


def _engine():
    from app.main import get_engine
    return get_engine()


def require_v2(request: Request):
    """The v2 runtime. Checks the flag and the client first, so nothing (not even the v1
    engine) is built for a request that gets 404 or 403."""
    if not v2_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    _local_only(request)
    provider = request.app.dependency_overrides.get(_engine, _engine)
    engine = provider()
    request.state.engine = engine
    return engine.v2_runtime()


class AskRequest(BaseModel):
    problem: str = Field(min_length=1, max_length=4000)
    services: list[str] = []
    env: str | None = None


def _summary(incident) -> dict:
    findings = incident.findings or {}
    return {
        "incident_id": incident.id, "state": incident.state, "env": incident.env,
        "problem": incident.problem_description, "services": incident.services,
        "opened_at": incident.opened_at, "origin": incident.origin,
        "root_cause": findings.get("root_cause"), "confidence": findings.get("confidence"),
        "action": (incident.fix_proposal or {}).get("action"),
        "approval_request_id": incident.approval_request_id,
    }


@router.get("/v2", include_in_schema=False)
def v2_page(runtime=Depends(require_v2)):
    from app.main import STATIC_DIR
    return FileResponse(STATIC_DIR / "v2.html")


@router.get("/api/v2/config")
def v2_config(runtime=Depends(require_v2)):
    config = runtime.config
    envs = {name: {"tier": e.tier, "services": list(e.services), "prod": e.is_prod}
            for name, e in config.environments.items() if e.cluster and e.services}
    try:
        default = default_env(config)
    except PipelineError:
        default = None
    return {"backend": runtime.backend, "environments": envs, "default_env": default,
            "kill_switch": runtime.kill_switch.status(), "dry_run": config.dry_run,
            "model": config.agent.model}


@router.post("/api/incidents", status_code=202)
def ask(body: AskRequest, request: Request, runtime=Depends(require_v2)):
    try:
        incident = request.state.engine.open_incident(body.problem, body.services or None,
                                                      body.env)
    except PipelineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"incident_id": incident.id, "state": incident.state}


@router.get("/api/incidents")
def list_incidents(runtime=Depends(require_v2)):
    return [_summary(i) for i in runtime.store.list()]


@router.get("/api/incidents/{incident_id}")
def get_incident(incident_id: str, runtime=Depends(require_v2)):
    incident = runtime.store.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    data = incident.to_dict()
    data["approval"] = None
    if incident.approval_request_id:
        try:
            match = [r for r in runtime.approvals.list(include_closed=True)
                     if r["request_id"] == incident.approval_request_id]
        except ApprovalsUnavailable as exc:
            match = [{"status": "unavailable", "detail": str(exc)}]
        data["approval"] = match[0] if match else None
    return data


@router.get("/api/approvals")
def list_approvals(all: bool = False, runtime=Depends(require_v2)):
    try:
        return runtime.approvals.list(include_closed=all)
    except ApprovalsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _actor() -> str:
    try:
        return f"dashboard:{getpass.getuser()}"
    except Exception:  # noqa: BLE001 - no user name available
        return "dashboard:unknown"


def _decide(request_id: str, runtime, approve: bool) -> dict:
    try:
        if approve:
            expires = runtime.approvals.approve(request_id, _actor())
            return {"request_id": request_id, "status": "approved",
                    "approval_expires_at": expires}
        runtime.approvals.reject(request_id, _actor())
        return {"request_id": request_id, "status": "rejected"}
    except ApprovalsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ApprovalError as exc:
        code = 404 if str(exc).startswith("No approval request") else 409
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@router.post("/api/approvals/{request_id}/approve")
def approve(request_id: str, runtime=Depends(require_v2)):
    return _decide(request_id, runtime, approve=True)


@router.post("/api/approvals/{request_id}/reject")
def reject(request_id: str, runtime=Depends(require_v2)):
    return _decide(request_id, runtime, approve=False)


@router.get("/api/audit")
def audit(limit: int = Query(50, ge=1, le=AUDIT_MAX), runtime=Depends(require_v2)):
    return runtime.safety.audit.read()[-limit:]
