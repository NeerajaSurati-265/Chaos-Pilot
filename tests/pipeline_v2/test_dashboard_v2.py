"""Dashboard v2 API (M5): off without the flag, localhost only, Ask -> approve -> resolved on demo
data, shared kill switch, audit, and ChaosEngine.open_incident."""
import pytest
from fastapi.testclient import TestClient

from app import v2_api
from app.main import app, get_engine
from chaos_pilot.core.killswitch import KillSwitch
from chaos_pilot.core.v2_runtime import V2Runtime


class Engine:
    """Stands in for ChaosEngine: v1 in-memory kill switch + a v2 runtime."""
    v2 = object()

    def __init__(self, runtime):
        self.runtime = runtime
        self.kill_switch = KillSwitch()

    def v2_runtime(self):
        return self.runtime

    def open_incident(self, problem, services=None, env=None):
        incident = self.runtime.pipeline.open(problem, services, env, origin="dashboard")
        self.runtime.pipeline.investigate(incident.id)  # stops at the approval request
        return incident


@pytest.fixture
def demo_client(monkeypatch, tmp_path):
    from chaos_pilot.demo.v2_demo import build_demo_v2_runtime
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CHAOS_PILOT_V2", "true")
    monkeypatch.setenv("CHAOS_PILOT_DATA_DIR", str(tmp_path / "data"))
    runtime = build_demo_v2_runtime()
    engine = Engine(runtime)
    app.dependency_overrides[v2_api._engine] = lambda: engine
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        yield TestClient(app), runtime, engine
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("method, path", [
    ("get", "/v2"), ("get", "/api/v2/config"), ("get", "/api/incidents"),
    ("get", "/api/incidents/inc-12345678"), ("get", "/api/approvals"),
    ("post", "/api/approvals/abc/approve"), ("get", "/api/audit"),
])
def test_everything_v2_is_404_with_the_flag_off(monkeypatch, method, path):
    monkeypatch.delenv("CHAOS_PILOT_V2", raising=False)
    app.dependency_overrides[v2_api._engine] = lambda: pytest.fail("engine must not be built")
    try:
        response = getattr(TestClient(app), method)(path)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 404


def test_not_reachable_from_another_machine(demo_client):
    _, runtime, engine = demo_client
    remote = TestClient(app, client=("10.1.2.3", 50000))
    assert remote.get("/api/incidents").status_code == 403
    assert remote.post("/api/approvals/x/approve").status_code == 403
    local = TestClient(app, client=("127.0.0.1", 50000))
    assert local.get("/api/incidents").status_code == 200


def test_ask_approve_resolve_on_demo_data(demo_client):
    client, runtime, _ = demo_client
    page = client.get("/v2")
    assert page.status_code == 200 and "/static/js/v2/main.js" in page.text
    config = client.get("/api/v2/config").json()
    assert config["backend"] == "demo" and config["default_env"] == "staging"
    assert "payments-api" in config["environments"]["staging"]["services"]

    asked = client.post("/api/incidents", json={"problem": "Payments keep failing",
                                                "services": ["payments-api"]})
    assert asked.status_code == 202
    iid = asked.json()["incident_id"]
    listed = client.get("/api/incidents").json()
    assert [r["incident_id"] for r in listed] == [iid]
    assert listed[0]["state"] == "AWAITING_APPROVAL"
    assert listed[0]["action"] == "force_new_deployment"

    detail = client.get(f"/api/incidents/{iid}").json()
    assert detail["approval"]["status"] == "pending"
    assert detail["rehearsal"]["status"] == "not_run"
    assert detail["findings"]["evidence"][0]["call_id"] == "c1"
    pending = client.get("/api/approvals").json()
    assert [p["request_id"] for p in pending] == [detail["approval_request_id"]]

    approved = client.post(f"/api/approvals/{detail['approval_request_id']}/approve")
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    again = client.post(f"/api/approvals/{detail['approval_request_id']}/approve")
    assert again.status_code == 409
    assert client.post("/api/approvals/nope/approve").status_code == 404

    done = runtime.pipeline.wait_for_approval(iid)  # the dashboard's waiting thread
    assert done.state == "RESOLVED"
    final = client.get(f"/api/incidents/{iid}").json()
    assert final["verification"][0]["passed"] is True and final["postmortem"]
    assert final["approval"]["status"] == "used"
    assert final["approval"]["decided_by"].startswith("dashboard:")

    audit = client.get("/api/audit?limit=500").json()
    kinds = {r["event_type"] for r in audit}
    assert {"incident_stage", "approval", "action_executed", "tool_call"} <= kinds
    assert client.get("/api/audit?limit=0").status_code == 422


def test_ask_rejects_bad_input(demo_client):
    client, _, _ = demo_client
    assert client.post("/api/incidents", json={"problem": ""}).status_code == 422
    bad = client.post("/api/incidents", json={"problem": "x", "services": ["billing-api"]})
    assert bad.status_code == 400 and "Not a service" in bad.json()["detail"]
    assert client.get("/api/incidents/inc-00000000").status_code == 404


def test_reject_from_the_dashboard(demo_client):
    client, runtime, _ = demo_client
    iid = client.post("/api/incidents", json={"problem": "site is slow"}).json()["incident_id"]
    rid = client.get(f"/api/incidents/{iid}").json()["approval_request_id"]
    assert client.post(f"/api/approvals/{rid}/reject").json()["status"] == "rejected"
    assert runtime.pipeline.wait_for_approval(iid).state == "REJECTED"


def test_kill_switch_endpoints_drive_the_shared_switch(demo_client):
    client, runtime, engine = demo_client
    status = client.post("/kill-switch/engage?reason=owner").json()
    assert status["engaged"] is True and status["shared"]["engaged"] is True
    assert engine.kill_switch.engaged and runtime.kill_switch.engaged
    assert client.get("/api/v2/config").json()["kill_switch"]["engaged"] is True
    status = client.post("/kill-switch/release").json()
    assert status["engaged"] is False and not runtime.kill_switch.engaged


def test_corrupt_approvals_file_is_reported_not_trusted(demo_client):
    client, runtime, _ = demo_client
    client.post("/api/incidents", json={"problem": "Payments keep failing"})
    runtime.approvals.path.write_text("garbage")
    response = client.get("/api/approvals")
    assert response.status_code == 503 and "nothing counts as approved" in response.json()["detail"]


# ---- ChaosEngine.open_incident ------------------------------------------------------------------

def test_engine_open_incident_needs_the_flag(monkeypatch, tmp_path):
    from chaos_pilot.core.engine import ChaosEngine
    from chaos_pilot.experiments.task_failure import ExperimentNotAllowed
    monkeypatch.chdir(tmp_path)
    engine = ChaosEngine(task_failure=object())
    with pytest.raises(ExperimentNotAllowed, match="CHAOS_PILOT_V2"):
        engine.open_incident("checkout fails")


def test_engine_open_incident_runs_pipeline_v2(monkeypatch, tmp_path, make_pipeline):
    from chaos_pilot.core.engine import ChaosEngine
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CHAOS_PILOT_V2", "true")
    monkeypatch.setenv("CHAOS_PILOT_DATA_DIR", str(tmp_path / "v1data"))
    engine = ChaosEngine(task_failure=object())
    assert not (tmp_path / "v1data").exists()  # nothing built before first use
    h = make_pipeline(no_fault_found=True)
    engine.v2_runtime_builder = lambda: V2Runtime(h.safety, h.kill_switch, h.approvals, h.store,
                                                  h.pipeline)
    incident = engine.open_incident("checkout fails", env="staging", background=False)
    assert h.store.get(incident.id).state == "ESCALATED"
    assert engine.v2_runtime() is engine.v2_runtime()
