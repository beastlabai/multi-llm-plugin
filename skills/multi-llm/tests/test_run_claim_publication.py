"""A retry publishes its run identity and retires its predecessor atomically."""

import os

import pytest

from utils import (
    detach, process_control, run_authority, run_record, run_registry, status_file,
)


def _previous_run(phase):
    status_file.write_status(str(phase), {
        "phase": "review-plan",
        "state": "runner_rejected",
        "reason_code": "old-refusal",
        "round_id": "round-to-resume",
        "run": {"run_id": "old", "state": "failed"},
        "progress": {"models_done": 2},
        "validation_counts": {"valid": 2},
    })


def test_retry_claim_never_publishes_a_runless_checkpoint(tmp_path, monkeypatch):
    _previous_run(tmp_path)
    observed = []
    publish = status_file.write_in_plan_dir

    def observe_publish(*args, **kwargs):
        publish(*args, **kwargs)
        # Status readers do not take the writer's checkpoint mutex. Observe
        # every published version at the boundary where such a reader can run.
        observed.append(status_file.read_status(str(tmp_path)))

    monkeypatch.setattr(status_file, "write_in_plan_dir", observe_publish)
    status_file.claim_run(str(tmp_path), {"run_id": "new", "state": "starting"})

    assert observed
    assert all((row.get("run") or {}).get("run_id") == "new" for row in observed)
    assert all(row["round_id"] == "round-to-resume" for row in observed)
    assert all(not row.get("progress") for row in observed)
    assert all("reason_code" not in row and "validation_counts" not in row
               and "state" not in row for row in observed)


def test_failed_retry_claim_keeps_the_previous_checkpoint(tmp_path, monkeypatch):
    _previous_run(tmp_path)
    before = status_file.read_status(str(tmp_path))
    publish = status_file.write_in_plan_dir

    def fail_new_identity(path, data, **kwargs):
        if b'"new"' in data:
            raise OSError("injected failure publishing the successor")
        publish(path, data, **kwargs)

    monkeypatch.setattr(status_file, "write_in_plan_dir", fail_new_identity)
    status_file.claim_run(str(tmp_path), {"run_id": "new", "state": "starting"})

    assert status_file.read_status(str(tmp_path)) == before


def test_a_claim_says_whether_it_published(tmp_path, monkeypatch):
    _previous_run(tmp_path)
    record = {"run_id": "new", "state": "starting"}
    assert status_file.claim_run(str(tmp_path), record) is True

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(status_file, "write_in_plan_dir", fail)
    assert status_file.claim_run(str(tmp_path), {**record, "run_id": "later"}) is False
    assert status_file.read_run(str(tmp_path))["run_id"] == "new"


def _worker(tmp_path, monkeypatch):
    """A worker about to start over a predecessor's terminal checkpoint."""
    monkeypatch.setattr(process_control, "install_worker_signal_handlers", lambda cb: None)
    monkeypatch.setattr(run_record, "_ACTIVE", None)
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    phase = tmp_path / "plan" / "review-plan"
    phase.mkdir(parents=True)
    _previous_run(phase)
    handle = detach.RunHandle(
        str(phase), run_id="new", mode="review-plan", plan_file=str(plan), detached=False,
    )
    return handle, phase


@pytest.mark.parametrize("fault", ["write", "read"])
def test_a_worker_survives_a_passing_fault_at_its_claim(tmp_path, monkeypatch, fault):
    """Only the claim's first access fails. The worker must own the
    checkpoint afterwards, or its first heartbeat stops the run."""
    handle, phase = _worker(tmp_path, monkeypatch)
    claim = status_file.claim_run
    faults = []

    def claim_through_a_fault(*args, **kwargs):
        name = "write_in_plan_dir" if fault == "write" else "_open_checkpoint"
        real = getattr(status_file, name)

        def fail_once(*a, **k):
            if not faults:
                faults.append(name)
                raise OSError("passing fault")
            return real(*a, **k)

        with monkeypatch.context() as patch:
            patch.setattr(status_file, name, fail_once)
            return claim(*args, **kwargs)

    monkeypatch.setattr(status_file, "claim_run", claim_through_a_fault)
    try:
        handle.start()
        assert faults
        run = status_file.read_run(str(phase))
        assert (run["run_id"], run["state"]) == ("new", "running")
        assert status_file.update_run(
            str(phase), {"heartbeat_at": "beat"}, expect_run_id="new")
        handle.finish(0)
        run = status_file.read_run(str(phase))
        assert (run["run_id"], run["state"], run["exit_code"]) == ("new", "done", 0)
    finally:
        handle._closed = True
        handle._stop.set()
        handle._lock.release()


def test_a_worker_that_cannot_claim_refuses_before_it_dispatches(
    tmp_path, monkeypatch, capsys,
):
    handle, phase = _worker(tmp_path, monkeypatch)
    before = status_file.read_status(str(phase))
    monkeypatch.setenv(detach.WORKER_ENV, "1")
    publish = status_file.write_in_plan_dir

    def fail_checkpoint(path, *args, **kwargs):
        if str(path) == status_file.status_path(str(phase)):
            raise OSError("disk full")
        return publish(path, *args, **kwargs)

    monkeypatch.setattr(status_file, "write_in_plan_dir", fail_checkpoint)
    try:
        with pytest.raises(detach.DetachError) as refused:
            handle.start()
    finally:
        handle._closed = True
        handle._stop.set()
        handle._lock.release()

    assert refused.value.exit_code == detach.EXIT_NEEDS_HUMAN
    assert "dispatched nothing" in str(refused.value)
    assert "[DETACHED_RUN]" not in capsys.readouterr().out
    # The launch reads the reason; the predecessor's record still stands.
    assert detach._read_worker_refusal(str(phase), "new")["message"] == str(refused.value)
    assert status_file.read_status(str(phase)) == before
    # Nothing of the refused run is left behind: no heartbeat, no active run,
    # no protected identity, no registry entry, no lock.
    assert handle._beat is None and run_record._ACTIVE is None
    assert run_authority.read(str(phase), "new") is None
    assert not os.path.exists(detach.cli_record_path(str(phase), "new"))
    assert not [entry for entry in run_registry.list_entries(handle.project_root)
                if entry.get("run_id") == "new"]
    assert not detach.holds_phase_lock(str(phase))
    successor = process_control.PhaseLock(detach.lock_path(str(phase)))
    successor.acquire({"pid": os.getpid()})
    successor.release()
