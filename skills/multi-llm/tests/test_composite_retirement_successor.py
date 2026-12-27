"""A composite's close-out cannot retire a newly claimed sibling's model map."""

import threading

import pytest

from utils import detach, process_control, status_file


@pytest.mark.parametrize("mode,phase", [
    ("full", "review-plan"),
    ("improve-plan", "review-plan"),
    ("improve-code", "code-review"),
])
def test_sibling_successor_claim_cannot_interleave_with_retirement(
    tmp_path, monkeypatch, mode, phase,
):
    composite = tmp_path / mode
    sibling = tmp_path / phase
    composite.mkdir()
    sibling.mkdir()
    status_file.write_status(str(sibling), {
        "progress": {"models": {"previous": {"state": "running"}}},
    })

    attempting = threading.Event()
    claimed = threading.Event()
    errors = []

    def start_successor():
        try:
            attempting.set()
            status_file.claim_run(str(sibling), {
                "run_id": "successor", "state": "running",
            })
            status_file.update_progress(str(sibling), {
                "models": {"new": {"state": "running"}}, "models_done": 0,
            })
            claimed.set()
        except BaseException as exc:
            errors.append(exc)

    successor = threading.Thread(target=start_successor, daemon=True)
    read_run = status_file.read_run
    guarded = []

    def read_then_claim(directory):
        before = read_run(directory)
        if directory == str(sibling) and not guarded:
            guarded.append(True)
            successor.start()
            assert attempting.wait(5), "successor did not try to claim the sibling"
            # A real contender can publish here only if the ownership check
            # failed to hold the sibling's lock through map retirement.
            claimed.wait(1)
        return before

    monkeypatch.setattr(status_file, "read_run", read_then_claim)
    try:
        detach._retire_driven_phase_maps(str(composite), mode)
    finally:
        if successor.ident is not None:
            successor.join(5)

    assert guarded and not successor.is_alive()
    assert not errors
    assert claimed.is_set()
    after = status_file.read_status(str(sibling))
    assert after["run"] == {"run_id": "successor", "state": "running"}
    assert after["progress"]["models"] == {"new": {"state": "running"}}
    assert after["progress"]["models_done"] == 0


def test_unavailable_sibling_mutex_leaves_the_map_untouched(tmp_path, monkeypatch):
    composite = tmp_path / "full"
    sibling = tmp_path / "review-plan"
    composite.mkdir()
    sibling.mkdir()
    status_file.write_status(str(sibling), {
        "progress": {"models": {"previous": {"state": "running"}}},
    })
    before = status_file.read_status(str(sibling))
    monkeypatch.setattr(process_control.FileMutex, "acquire", lambda self: False)

    assert detach._retire_driven_phase_maps(str(composite), "full") == 0
    assert status_file.read_status(str(sibling)) == before
