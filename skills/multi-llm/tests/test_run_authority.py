"""Writable checkpoint data must never authorize a process signal."""
import json
import os

import pytest

from utils import detach, process_control, run_authority


@pytest.fixture
def authority(tmp_path):
    phase = tmp_path / "repo" / "phase"
    phase.mkdir(parents=True)
    record = {"run_id": "test-run", "pid": 2147483000, "pgid": None,
              "process_start_time": "1234", "detached": True}
    run_authority.publish(str(phase), record, str(tmp_path / "repo"))
    return phase, record


def test_forged_checkpoint_and_legacy_record_never_signal(tmp_path, monkeypatch):
    phase = tmp_path / "phase"
    phase.mkdir()
    run = {"run_id": "forged", "pid": 2147483000, "pgid": None, "process_start_time": "1234"}
    (phase / process_control.cli_record_name("forged")).write_text(
        json.dumps({"run": "forged", "launch": "x"}) + "\n" +
        json.dumps({"run": "forged", "cli": "x", "pid": 2147483000, "start": "1234"}) + "\n")
    monkeypatch.setattr(process_control, "kill_run_tree", lambda *a, **k: pytest.fail("untrusted signal"))
    assert detach.stop_recorded_run(str(phase), run, start_time="1234") == "unresolved"


@pytest.mark.parametrize("changed", [{"pid": 2147483001}, {"pgid": 2147483001}, {"process_start_time": "reused"}])
def test_changed_checkpoint_identity_never_signals(authority, monkeypatch, changed):
    phase, run = authority
    monkeypatch.setattr(process_control, "kill_run_tree", lambda *a, **k: pytest.fail("untrusted signal"))
    assert detach.kill_recorded_tree(str(phase), dict(run, **changed), start_time="1234") == "unresolved"


def test_trusted_identity_supplies_start_time(authority, monkeypatch):
    phase, run = authority
    seen = []
    monkeypatch.setattr(process_control, "kill_run_tree", lambda *a, **k: seen.append((a, k)) or "gone")
    assert detach.kill_recorded_tree(str(phase), run, start_time="forged") == "gone"
    assert seen[0][1]["start_time"] == "1234"
    if process_control.signals_by_identity():
        assert seen[0][1]["members_complete"] is False


@pytest.mark.skipif(not process_control.signals_by_identity(), reason="identity record platform")
def test_deleted_phase_copy_does_not_delete_authority(authority):
    phase, run = authority
    with process_control._locked_record(str(phase), run["run_id"]) as fd:
        process_control._write_line(fd, {"run": run["run_id"], "launch": "a"})
        process_control._write_line(fd, {"run": run["run_id"], "cli": "a", "pid": 2147483000, "start": "1234"})
    fake = phase / process_control.cli_record_name(run["run_id"])
    fake.write_text("forged\n")
    fake.unlink()
    record = process_control.read_cli_record(str(phase), run["run_id"])
    assert record.complete and len(record.members) == 1
    os.unlink(detach.cli_record_path(str(phase), run["run_id"]))
    assert not process_control.read_cli_record(str(phase), run["run_id"]).complete


def test_authority_inside_repo_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with pytest.raises(OSError, match="inside the repository"):
        run_authority.publish(str(tmp_path / "phase"), {"run_id": "r"}, str(tmp_path))


def test_landlock_grant_cannot_include_authority(tmp_path, monkeypatch):
    from utils.landlock_dispatch import AllowEntry, JailRefused, KIND_DIR, _protect_run_authority
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with pytest.raises(JailRefused, match="protected run cleanup"):
        _protect_run_authority([AllowEntry(str(tmp_path), KIND_DIR, True, "repo")])


def test_deleted_worker_authority_never_falls_back_to_checkpoint(authority, monkeypatch):
    phase, run = authority
    (run_authority.directory(str(phase)) / run_authority._name(run["run_id"])).unlink()
    monkeypatch.setattr(process_control, "kill_run_tree", lambda *a, **k: pytest.fail("untrusted signal"))
    assert detach.stop_recorded_run(str(phase), run, start_time="1234") == "unresolved"


def test_legacy_registry_cannot_replay_another_runs_trusted_identity(authority, tmp_path, monkeypatch):
    from utils import run_registry, run_sweep

    phase, run = authority
    project = tmp_path / "another-repo"
    legacy = project / ".multi-llm" / "runs" / (run["run_id"] + ".json")
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(dict(run, phase_dir=str(phase))))
    monkeypatch.setattr(process_control, "probe", lambda *a: process_control.DEAD)
    monkeypatch.setattr(process_control, "kill_run_tree", lambda *a, **k: pytest.fail("replayed legacy signal"))
    rows = run_sweep.sweep(str(project))
    assert len(rows) == 1
    assert rows[0]["action"] == run_registry.NEEDS_ATTENTION
    assert rows[0]["kill_verdict"] == "unresolved"
    assert legacy.exists()
