"""Concurrent batches must not treat hard-link names as independent files."""

# ruff: noqa: F811 - the imported pytest fixture is injected by name

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

import implement_orchestrator
from tests.test_write_executor import env  # noqa: F401
from tests.support.write_orchestrators import (  # noqa: F401
    _seed_generate_tasks,
    orchestrator_repo,
)
from utils import write_safety
from utils.task_decomposer import Task, TaskDecomposer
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


def _plan_tasks(*files):
    decomposer = TaskDecomposer()
    decomposer.tasks = {
        f"T{number:03d}": Task(id=f"T{number:03d}", title="t", description="d",
                               files_to_modify=[path])
        for number, path in enumerate(files, 1)
    }
    return decomposer


def _ids(batches):
    return [[task.id for task in batch] for batch in batches]


@pytest.mark.parametrize("spelling", ["src/alias.py", "./src/a.py", "{root}/src/a.py"])
def test_native_batches_keep_names_of_one_file_apart(env, monkeypatch, spelling):
    """The native host may run a whole batch at once, so the batch itself is
    its only admission. The names resolve against the root it is given,
    never against the process's own directory."""
    if spelling == "src/alias.py":
        _linked_tasks(env)
    monkeypatch.chdir(env.root.parent)
    decomposer = _plan_tasks("src/a.py", spelling.format(root=env.root))
    assert _ids(decomposer.get_parallel_batches(root=str(env.root))) == [["T001"], ["T002"]]


def test_native_batches_keep_independent_files_together(env):
    (env.root / "src/b.py").write_bytes((env.root / "src/a.py").read_bytes())
    decomposer = _plan_tasks("src/a.py", "src/b.py", "src/new\0name.py")
    assert _ids(decomposer.get_parallel_batches(root=str(env.root))) == [
        ["T001", "T002", "T003"]]


def test_the_native_handoff_resolves_its_batches_at_the_repository(repo, monkeypatch):
    """Through ``implement`` itself: the plan sits in a subdirectory, the
    process runs elsewhere, and the names are the repository's."""
    _seed_generate_tasks(repo)
    root = Path(write_safety.resolve_repo_root(str(repo.plan)))
    try:
        os.link(root / "src/main.py", root / "src/alias.py")
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    repo.plan.write_text("""# Plan

## Tasks

### T001: First
Edit the module.
- Depends on: none
- Files to modify: src/main.py

### T002: Second
Edit it again.
- Depends on: none
- Files to modify: src/alias.py
""", encoding="utf-8")
    elsewhere = repo.tmp_path / "elsewhere"
    elsewhere.mkdir()
    output = repo.tmp_path / "handoff.json"
    monkeypatch.chdir(elsewhere)

    assert implement_orchestrator.main([
        "--plan-file", str(repo.plan), "--yes", "--output", str(output)]) == 0

    batches = json.loads(output.read_text(encoding="utf-8"))["batches"]
    assert [[task["id"] for task in batch["tasks"]] for batch in batches] == [
        ["T001"], ["T002"]]
    assert not any(batch["can_parallelize"] for batch in batches)


def test_the_scheduler_says_two_names_are_one_file(env, monkeypatch):
    tasks = _linked_tasks(env)
    env.use("codex:gpt-5.5", max_concurrent_write_subagents=2)
    scheduler = env.scheduler(tasks, kind="apply_code_fixes")
    lines = []
    scheduler.log = lines.append
    monkeypatch.setattr(scheduler, "_dispatch_one", lambda task, *_: TaskOutcome(
        task_id=task["task_id"], kind="apply_code_fixes", runner="test", status="ok"))
    monkeypatch.setattr(scheduler._reports, "mirror_status", lambda *a, **k: None)
    scheduler._run_batch(0, tasks, SchedulerResult(kind="apply_code_fixes"))
    said = [line for line in lines if "refusing to co-schedule" in line]
    assert len(said) == 1
    assert "both declare" not in said[0]  # each declares only its own name
    assert "same file" in said[0] and "src/a.py, src/alias.py" in said[0]
