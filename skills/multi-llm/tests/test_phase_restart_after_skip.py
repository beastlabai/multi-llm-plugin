"""A retry supersedes a previous skip: while it runs, and once it completed."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

import full_workflow_orchestrator as fwo
from tests.support.workflow_world import (
    APPLY_PHASE_BATCH_ROWS,
    _record,
    _status,
    _workflow_plan,
)
from utils.state_manager import StateManager

SKILL_DIR = Path(__file__).resolve().parent.parent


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


# -- a skip a later completion superseded ----------------------------------

def _record_in_order(plan, *steps):
    """Apply each ``(method, *args)`` through a manager of its own, one
    distinct stamp apart whatever the clock's resolution."""
    for name, *args in steps:
        manager = StateManager(plan)
        getattr(manager, name)(*args)
        manager.save()
        time.sleep(0.02)


def _skipped_then_completed(plan, phase):
    _record_in_order(
        plan, ("mark_phase_skipped", phase, "first cycle"), ("mark_phase_completed", phase))


def _full(plan):
    return fwo.FullWorkflow(fwo.parse_args(["--plan-file", str(plan), "--yes"]))


def test_a_stale_completion_does_not_bring_its_older_skip_back(tmp_path):
    """Skip, retry, complete, then a second implement and review: the new
    review's fixes are owed, whatever the first cycle skipped."""
    plan = _workflow_plan(tmp_path)
    phase = "apply-code-fixes"
    _record_in_order(plan, ("mark_phase_completed", "implement"),
                     ("mark_phase_completed", "code-review"),
                     ("mark_phase_skipped", phase, "first cycle"),
                     ("mark_phase_started", phase), ("mark_phase_completed", phase),
                     ("mark_phase_completed", "implement"),
                     ("mark_phase_completed", "code-review"))

    current = StateManager(plan, read_only=True)
    assert current.phase_completion_is_stale(phase)
    assert not current.is_phase_skipped(phase)
    assert phase in current.state["phases_skipped"]  # history, not state
    workflow = _full(plan)
    step = next(step for step in workflow.steps() if step.phase == phase)
    assert workflow.skip_reason(step) is None


def test_a_skip_newer_than_the_stale_completion_counts(tmp_path):
    plan = _workflow_plan(tmp_path)
    phase = "apply-code-fixes"
    _record_in_order(plan, ("mark_phase_completed", phase),
                     ("mark_phase_completed", "implement"),
                     ("mark_phase_skipped", phase, "second cycle"))
    assert StateManager(plan, read_only=True).is_phase_skipped(phase)


def test_reopening_a_phase_does_not_bring_its_older_skip_back(tmp_path):
    plan = _workflow_plan(tmp_path)
    _skipped_then_completed(plan, "review-tasks")
    _record_in_order(plan, ("reopen_phase", "review-tasks"))

    current = StateManager(plan, read_only=True)
    assert not current.is_phase_completed("review-tasks")
    assert not current.is_phase_skipped("review-tasks")
    assert _full(plan)._recorded("review-tasks") is None


def test_reopening_keeps_a_skip_newer_than_the_completion(tmp_path):
    plan = _workflow_plan(tmp_path)
    _record_in_order(plan, ("mark_phase_completed", "review-tasks"),
                     ("mark_phase_skipped", "review-tasks", "later"),
                     ("reopen_phase", "review-tasks"))
    assert StateManager(plan, read_only=True).is_phase_skipped("review-tasks")


def test_a_round_handed_out_again_does_not_bring_the_skip_back(tmp_path):
    from utils.review_orchestrator_base import reopen_phase_for_validation

    plan = _workflow_plan(tmp_path)
    _skipped_then_completed(plan, "review-tasks")
    phase_dir = plan.with_suffix("") / "review-tasks"
    phase_dir.mkdir(parents=True, exist_ok=True)
    reopen_phase_for_validation(plan, "review-tasks", phase_dir)
    assert _full(plan)._recorded("review-tasks") is None


def test_a_restarted_commit_round_does_not_bring_the_skip_back(tmp_path):
    plan = _workflow_plan(tmp_path)
    _skipped_then_completed(plan, "code-review")
    StateManager(plan).record_commit_range({}, clear_phases=["code-review"])
    current = StateManager(plan, read_only=True)
    assert not current.is_phase_completed("code-review")
    assert not current.is_phase_skipped("code-review")


@pytest.mark.parametrize("script,phase", [
    ("review_plan_orchestrator.py", "review-plan"),
    ("code_review_orchestrator.py", "code-review"),
])
def test_a_forced_review_does_not_bring_the_skip_back(tmp_path, script, phase):
    """``--force`` drops the completion before a fan-out that then fails (no
    such provider): the review is owed, not skipped."""
    plan = _workflow_plan(tmp_path)
    _skipped_then_completed(plan, phase)
    result = subprocess.run(
        [sys.executable, str(SKILL_DIR / script), "--plan-file", str(plan),
         "--models", "test:model", "--force"],
        capture_output=True, text=True, cwd=str(SKILL_DIR), timeout=60, encoding="utf-8")
    assert "Cleared previous phase completion" in result.stdout, result.stdout + result.stderr
    assert _full(plan)._recorded(phase) is None


@pytest.mark.parametrize("skip,completed", [
    ({"skipped_at": "garbage", "reason": "r"}, "2026-12-27T12:00:00"),
    ({"reason": "no date"}, "2026-12-27T12:00:00"),
    ("not a record", "2026-12-27T12:00:00"),
    ({"skipped_at": "2026-12-27T11:00:00", "reason": "r"}, "garbage"),
    ({"skipped_at": "2026-12-27T12:00:00", "reason": "r"}, "2026-12-27T12:00:00"),
])
def test_a_skip_no_date_proves_older_keeps_counting(tmp_path, skip, completed):
    """The absence of a date is not staleness, and neither is a tie."""
    phase = "review-tasks"
    current = StateManager(_workflow_plan(tmp_path))
    current.state["phases_skipped"] = {phase: skip}
    current.state["phases_completed"] = {phase: completed}
    assert current.is_phase_skipped(phase)
    current.reopen_phase(phase)
    assert current.is_phase_skipped(phase)
    assert current.state["phases_skipped"] == {phase: skip}
