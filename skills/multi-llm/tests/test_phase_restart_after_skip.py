"""A native retry's started record supersedes a previous skip."""

import pytest

import full_workflow_orchestrator as fwo
from tests.support.workflow_world import (
    APPLY_PHASE_BATCH_ROWS,
    _record,
    _status,
    _workflow_plan,
)
from utils.state_manager import StateManager


@pytest.mark.parametrize(
    "phase,batch_id,fixture,completed", APPLY_PHASE_BATCH_ROWS,
    ids=[row[0] for row in APPLY_PHASE_BATCH_ROWS],
)
def test_a_restarted_skipped_apply_stays_owed(
    tmp_path, phase, batch_id, fixture, completed,
):
    plan = _workflow_plan(tmp_path)
    fixture(plan)
    _record(plan, completed=completed, skipped=(phase,))
    restarted = StateManager(plan)
    restarted.mark_phase_started(phase)
    restarted.save()

    # The host can stop after emitting batches but before recording any of
    # them. Workflow status must still offer this phase's continuation.
    status = _status(plan)
    assert status["phases"][phase]["status"] == "in_progress"
    current = StateManager(plan, read_only=True)
    assert current.is_phase_started(phase)
    assert not current.is_phase_skipped(phase)
    assert phase in current.state["phases_skipped"]  # keep the history


def test_full_resume_does_not_pass_over_a_restarted_skipped_phase(tmp_path):
    plan = _workflow_plan(tmp_path)
    _record(plan, completed=("review-plan",), skipped=("apply-suggestions",))
    restarted = StateManager(plan)
    restarted.mark_phase_started("apply-suggestions")
    restarted.save()

    workflow = fwo.FullWorkflow(fwo.parse_args([
        "--plan-file", str(plan), "--yes", "--resume",
    ]))
    assert workflow._recorded("apply-suggestions") is None


def test_a_new_skip_ends_the_restarted_phase(tmp_path):
    plan = _workflow_plan(tmp_path)
    state = StateManager(plan)
    state.mark_phase_skipped("apply-suggestions", "earlier skip")
    state.mark_phase_started("apply-suggestions")
    state.mark_phase_skipped("apply-suggestions", "skip the retry too")
    state.save()

    current = StateManager(plan, read_only=True)
    assert current.is_phase_skipped("apply-suggestions")
    assert not current.is_phase_started("apply-suggestions")
    assert current.get_phase_skip_reason("apply-suggestions") == "skip the retry too"
