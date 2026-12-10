"""FileKillSwitch (v2 M5): one kill switch shared by the dashboard, the MCP server and the CLI,
failing closed (ENGAGED) when its state file is missing, unreadable or corrupt."""
import json
import logging
import multiprocessing

import pytest

from chaos_pilot.core.killswitch import UNREADABLE, Aborted, FileKillSwitch


def test_fresh_data_dir_starts_released(tmp_path):
    ks = FileKillSwitch(tmp_path / "data")
    assert ks.engaged is False and ks.engage_count == 0
    assert ks.status() == {"engaged": False, "reason": None, "engaged_at": None}
    assert (tmp_path / "data" / "killswitch.json").exists()


def test_engage_in_one_instance_is_seen_by_another(tmp_path):
    a, b = FileKillSwitch(tmp_path), FileKillSwitch(tmp_path)
    assert a.engage("owner pressed stop") is True
    assert b.engaged is True and b.reason == "owner pressed stop" and b.engaged_at
    assert b.engage("again") is False  # already engaged
    assert b.release() is True
    assert a.engaged is False and a.release() is False


def test_restarted_process_keeps_the_state(tmp_path):
    FileKillSwitch(tmp_path).engage("before restart")
    assert FileKillSwitch(tmp_path).engaged is True


def test_engage_sticks_for_a_run_across_processes(tmp_path):
    here, there = FileKillSwitch(tmp_path), FileKillSwitch(tmp_path)
    guard = here.guard()
    guard.checkpoint("start")
    there.engage("from the dashboard")
    there.release()
    assert here.engaged is False
    with pytest.raises(Aborted):
        guard.checkpoint("after release")  # the engage still counts for this run
    here.guard().checkpoint("a new run starts clean")


def _engage_in_process(data_dir):
    FileKillSwitch(data_dir).engage("other process")


def test_engage_from_a_real_other_process(tmp_path):
    ks = FileKillSwitch(tmp_path)
    ctx = multiprocessing.get_context("fork")
    proc = ctx.Process(target=_engage_in_process, args=(tmp_path,))
    proc.start()
    proc.join(30)
    assert ks.engaged is True and ks.reason == "other process"


def test_callbacks_fire_locally(tmp_path):
    ks, fired = FileKillSwitch(tmp_path), []
    ks.on_engage(lambda: fired.append(1))
    ks.engage("x")
    assert fired == [1]


def test_wait_polls_and_returns_early_when_engaged(tmp_path):
    other = FileKillSwitch(tmp_path)
    slept, armed = [], [True]

    def sleeper(seconds):
        slept.append(seconds)
        if len(slept) == 2 and armed[0]:
            armed[0] = False
            other.engage("mid wait")

    ks = FileKillSwitch(tmp_path, poll_seconds=1.0, sleeper=sleeper)
    assert ks.wait(10) is True and slept == [1.0, 1.0]
    other.release()
    slept.clear()
    assert ks.wait(2.5) is False and slept == [1.0, 1.0, 0.5]


def test_guard_pause_aborts_when_engaged_elsewhere(tmp_path):
    other = FileKillSwitch(tmp_path)
    ks = FileKillSwitch(tmp_path, sleeper=lambda s: other.engage("stop"))
    with pytest.raises(Aborted):
        ks.guard().pause(30, "waiting for approval")


@pytest.mark.parametrize("damage", ["delete", "corrupt", "wrong_shape", "unreadable"])
def test_damaged_state_file_reads_as_engaged(tmp_path, damage, caplog):
    ks = FileKillSwitch(tmp_path)
    path = tmp_path / "killswitch.json"
    if damage == "delete":
        path.unlink()
    elif damage == "corrupt":
        path.write_text("{oops")
    elif damage == "wrong_shape":
        path.write_text(json.dumps({"engaged": "no", "engage_count": 0}))
    else:
        path.unlink()
        path.mkdir()
    with caplog.at_level(logging.ERROR, logger="chaos_pilot.core.killswitch"):
        assert ks.engaged is True
        assert ks.reason == UNREADABLE
        assert ks.status()["engaged"] is True
        with pytest.raises(Aborted):
            ks.guard().checkpoint("start")
    assert any("treating it as ENGAGED" in r.message for r in caplog.records)
    # A new process on the same data dir does not silently recreate a released file.
    assert FileKillSwitch(tmp_path).engaged is True


@pytest.mark.parametrize("damage", ["delete", "corrupt"])
def test_explicit_release_repairs_the_file(tmp_path, damage):
    ks = FileKillSwitch(tmp_path)
    ks.engage("first")
    path = tmp_path / "killswitch.json"
    if damage == "delete":
        path.unlink()
    else:
        path.write_text("x")
    assert ks.release() is True
    assert ks.engaged is False and ks.engage_count >= 0


def test_engage_on_a_damaged_file_writes_a_valid_engaged_state(tmp_path):
    ks = FileKillSwitch(tmp_path)
    (tmp_path / "killswitch.json").write_text("x")
    assert ks.engage("owner") is True
    state = json.loads((tmp_path / "killswitch.json").read_text())
    assert state["engaged"] is True and state["reason"] == "owner"
