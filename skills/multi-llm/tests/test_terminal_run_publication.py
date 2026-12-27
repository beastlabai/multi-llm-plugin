"""Lock-free status readers see a run and its retired slots together."""

import os

import pytest

from utils import detach, process_control, run_record, status_file


@pytest.fixture
def running(tmp_path, monkeypatch):
    monkeypatch.setattr(process_control, "install_worker_signal_handlers", lambda cb: None)
    monkeypatch.setattr(run_record, "_ACTIVE", None)
    monkeypatch.setattr(detach, "stop_recorded_run", lambda *args, **kwargs: "killed")
    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n", encoding="utf-8")
    directory = str(tmp_path / "plan" / "review-plan")
    os.makedirs(directory)
    handle = detach.RunHandle(
        directory, run_id="run-publication", mode="review-plan",
        plan_file=str(plan), detached=False,
    )
    handle.start()
    status_file.update_progress(directory, {
        "step": "reviewing", "models_total": 3,
        "models_done": 1, "models_succeeded": 1,
        "models": {
            "finished": {"state": "done", "source": "file", "elapsed_s": 1},
            "dispatched": {"state": "running", "started_at": status_file.now_iso()},
            "waiting": {"state": "queued", "started_at": status_file.now_iso()},
        },
    })
    try:
        yield handle, directory
    finally:
        handle._closed = True
        handle._stop.set()
        handle._lock.release()


@pytest.mark.parametrize("ending", ["worker-failure", "dead-worker", "abort"])
def test_each_terminal_publication_includes_retired_progress(running, monkeypatch, ending):
    handle, directory = running
    published = []
    original = status_file.write_in_plan_dir

    def publish(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if os.fspath(path) == status_file.status_path(directory):
            # This read runs at a boundary another process can observe after
            # os.replace. classify_run deliberately does not take the mutex.
            view = detach.classify_run(directory, close_out=False)
            if view["run"].get("state") in status_file.TERMINAL_RUN_STATES:
                published.append(view)
        return result

    monkeypatch.setattr(status_file, "write_in_plan_dir", publish)
    if ending == "worker-failure":
        handle.finish(1)
    elif ending == "dead-worker":
        assert detach.close_out_dead_run(directory, reason="heartbeat_timeout")
    else:
        assert detach.abort_run(directory)["result"] == "aborted"

    assert published
    for view in published:
        progress = view["progress"]
        models = progress["models"]
        assert {row["state"] for row in models.values()} == {"done", "failed"}
        assert (progress["models_done"], progress["models_succeeded"]) == (3, 1)
        assert models["finished"]["source"] == "file"
        assert progress["step"] == "reviewing"


def test_a_stale_finish_cannot_retire_the_successors_map(running):
    handle, directory = running
    status_file.claim_run(directory, {
        "run_id": "run-successor", "state": "running", "mode": "review-plan",
    })
    status_file.update_progress(directory, {
        "models": {"successor": {"state": "running"}}, "models_done": 0,
    })
    before = status_file.read_status(directory)

    handle.finish(1)

    assert status_file.read_status(directory) == before
