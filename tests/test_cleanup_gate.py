import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app, get_engine
from chaos_pilot.core.engine import AcknowledgeRefused, ChaosEngine, CleanupUnverified
from chaos_pilot.demo.scenario import DemoTimings
from chaos_pilot.demo.seed import BD, DemoEngine
from tests.test_pipeline import FakeScenario, make_pipeline


class BadCleanup(FakeScenario):
    def __init__(self):
        super().__init__()
        self.cleanup_verified = False


def make_engine(factory=FakeScenario):
    return ChaosEngine(
        task_failure=object(),
        pipeline=make_pipeline(),
        scenario_factories={"bad-deployment": factory},
        gate=lambda: True,
    )


def test_gate_is_open_with_no_incidents_and_after_verified_cleanup():
    engine = make_engine()
    assert engine.cleanup_gate()["blocked"] is False
    engine.start_scenario("bad-deployment", background=False)
    assert engine.cleanup_gate()["blocked"] is False
    engine.start_scenario("bad-deployment", background=False)  # second start is allowed


def test_unverified_cleanup_blocks_new_starts_with_a_reason():
    engine = make_engine(BadCleanup)
    first = engine.start_scenario("bad-deployment", background=False)
    assert first.cleanup.attempted and first.cleanup.verified is False

    gate = engine.cleanup_gate()
    assert gate["blocked"] and gate["incident_id"] == first.id
    with pytest.raises(CleanupUnverified, match=first.id):
        engine.start_scenario("bad-deployment", background=False)
    assert len(engine.store.list()) == 1  # nothing was started
    assert not engine._running.locked()  # and the run lock was released


def test_acknowledge_requires_a_reason_and_is_recorded_on_that_incident():
    engine = make_engine(BadCleanup)
    first = engine.start_scenario("bad-deployment", background=False)

    with pytest.raises(AcknowledgeRefused) as blank:
        engine.acknowledge_cleanup(first.id, "   ")
    assert blank.value.status == 422
    assert engine.cleanup_gate()["blocked"]

    gate = engine.acknowledge_cleanup(first.id, "checked the SG by hand")
    assert gate["blocked"] is False
    assert first.cleanup_acknowledgement["reason"] == "checked the SG by hand"
    assert first.report()["cleanup_acknowledgement"]["reason"] == "checked the SG by hand"
    assert any("acknowledged" in e.note and "checked the SG" in e.note for e in first.timeline)
    engine.start_scenario("bad-deployment", background=False)  # allowed again


def test_acknowledge_refusals():
    engine = make_engine(BadCleanup)
    with pytest.raises(AcknowledgeRefused) as missing:
        engine.acknowledge_cleanup("inc-nope", "why")
    assert missing.value.status == 404
    first = engine.start_scenario("bad-deployment", background=False)
    engine.acknowledge_cleanup(first.id, "ok")
    with pytest.raises(AcknowledgeRefused, match="already"):
        engine.acknowledge_cleanup(first.id, "again")

    ok_engine = make_engine()
    fine = ok_engine.start_scenario("bad-deployment", background=False)
    with pytest.raises(AcknowledgeRefused, match="no unverified cleanup"):
        ok_engine.acknowledge_cleanup(fine.id, "why")


def test_only_the_most_recent_incident_matters():
    engine = make_engine(BadCleanup)
    first = engine.start_scenario("bad-deployment", background=False)
    engine.acknowledge_cleanup(first.id, "ok")
    engine.scenario_factories["bad-deployment"] = FakeScenario
    engine.start_scenario("bad-deployment", background=False)  # verified, newest
    assert engine.cleanup_gate()["blocked"] is False


def test_gate_is_checked_while_holding_the_run_lock():
    engine = make_engine()
    seen = []
    original = engine.cleanup_gate
    engine.cleanup_gate = lambda: seen.append(engine._running.locked()) or original()
    engine.start_scenario("bad-deployment", background=False)
    assert seen == [True]


def test_two_simultaneous_starts_cannot_both_pass(monkeypatch):
    engine = make_engine()
    inside, release = threading.Event(), threading.Event()
    original = engine.cleanup_gate

    def slow_gate():
        inside.set()
        release.wait(5)
        return original()

    engine.cleanup_gate = slow_gate
    first = threading.Thread(
        target=lambda: engine.start_scenario("bad-deployment", background=False))
    first.start()
    assert inside.wait(5)
    with pytest.raises(Exception, match="Another experiment is already running"):
        engine.start_scenario("bad-deployment", background=False)
    release.set()
    first.join(5)
    assert len(engine.store.list()) == 1


def test_demo_mode_is_unaffected():
    engine = DemoEngine(DemoTimings.instant())
    assert engine.cleanup_gate()["blocked"] is False
    incident = engine.start_scenario(BD, background=False)
    assert incident.cleanup.verified is True
    assert engine.cleanup_gate()["blocked"] is False
    engine.start_scenario(BD, background=False)


def client_for(engine):
    app.dependency_overrides[get_engine] = lambda: engine
    return TestClient(app)


def test_api_returns_409_then_acknowledge_then_start_works():
    engine = make_engine(BadCleanup)
    try:
        client = client_for(engine)
        original = engine.start_scenario
        engine.start_scenario = lambda name: original(name, background=False)
        first = client.post("/scenarios/bad-deployment").json()["incident_id"]

        assert client.get("/api/config").json()["cleanup_gate"]["blocked"] is True
        blocked = client.post("/scenarios/bad-deployment")
        assert blocked.status_code == 409 and first in blocked.json()["detail"]

        assert client.post(f"/incidents/{first}/cleanup/acknowledge").status_code == 422
        assert client.post(
            f"/incidents/{first}/cleanup/acknowledge", params={"reason": " "}).status_code == 422
        assert client.post(
            "/incidents/inc-x/cleanup/acknowledge", params={"reason": "r"}).status_code == 404
        done = client.post(f"/incidents/{first}/cleanup/acknowledge", params={"reason": "checked"})
        assert done.status_code == 200 and done.json()["cleanup_gate"]["blocked"] is False
        assert client.post(
            f"/incidents/{first}/cleanup/acknowledge", params={"reason": "again"}).status_code == 409
        assert client.get("/api/config").json()["cleanup_gate"]["blocked"] is False
        assert client.post("/scenarios/bad-deployment").status_code == 202
    finally:
        app.dependency_overrides.clear()
