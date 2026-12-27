"""A retry publishes its run identity and retires its predecessor atomically."""

from utils import status_file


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
