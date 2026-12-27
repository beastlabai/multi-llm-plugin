"""Concurrent batches must not treat hard-link names as independent files."""

# ruff: noqa: F811 - the imported pytest fixture is injected by name

from __future__ import annotations

import os
import threading

import pytest

from tests.test_write_executor import env  # noqa: F401
from utils import write_safety
from utils.task_outcome import TaskOutcome
from utils.write_batch_scheduler import SchedulerResult


def _linked_tasks(env):
    original = env.root / "src/a.py"
    alias = env.root / "src/alias.py"
    try:
        os.link(original, alias)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    return [
        {
            "task_id": name,
            "kind": "apply_code_fixes",
            "declared_files": [path],
            "can_parallelize": True,
        }
        for name, path in (("first", "src/a.py"), ("second", "src/alias.py"))
    ]


def test_hard_link_aliases_are_reported_as_overlapping(env):
    tasks = _linked_tasks(env)
    assert write_safety.overlapping_pairs(tasks, root=str(env.root)) == [
        ("first", "second", ["src/a.py", "src/alias.py"]),
    ]


def test_scheduler_preserves_both_edits_through_hard_link_aliases(env, monkeypatch):
    tasks = _linked_tasks(env)
    env.use("codex:gpt-5.5", max_concurrent_write_subagents=2)
    scheduler = env.scheduler(tasks, kind="apply_code_fixes")
    second_read = threading.Event()
    first_written = threading.Event()
    caller = threading.current_thread()

    def edit(task, _batch_index, _result):
        path = env.root / task["declared_files"][0]
        before = path.read_text()
        if task["task_id"] == "first":
            # Concurrent groups use workers; a singleton runs on the caller.
            # Make both workers read before either writes, without delaying
            # serial execution or depending on how quickly a peer starts.
            if threading.current_thread() is not caller:
                assert second_read.wait(timeout=5)
        else:
            second_read.set()
            assert first_written.wait(timeout=5)
        path.write_text(before + task["task_id"] + "\n")
        if task["task_id"] == "first":
            first_written.set()
        return TaskOutcome(
            task_id=task["task_id"], kind="apply_code_fixes",
            runner="test", status="ok",
        )

    monkeypatch.setattr(scheduler, "_dispatch_one", edit)
    monkeypatch.setattr(scheduler._reports, "mirror_status", lambda *a, **k: None)
    outcomes = scheduler._run_batch(0, tasks, SchedulerResult(kind="apply_code_fixes"))

    assert all(outcome.ok for outcome in outcomes)
    for path in (env.root / "src/a.py", env.root / "src/alias.py"):
        assert path.read_text() == "a = 1\nfirst\nsecond\n"


def test_independent_files_with_the_same_content_still_run_together(env):
    (env.root / "src/b.py").write_bytes((env.root / "src/a.py").read_bytes())
    tasks = [
        {"task_id": path, "declared_files": [path], "can_parallelize": True}
        for path in ("src/a.py", "src/b.py")
    ]
    assert write_safety.admit_disjoint_groups(tasks, ceiling=2, root=str(env.root)) == [tasks]
