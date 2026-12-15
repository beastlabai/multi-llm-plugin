"""Admission must refuse invalid task graphs before persistent workflow changes."""

import random

import pytest

from utils.task_decomposer import validate_task_graph


@pytest.mark.parametrize("executor", [False, True])
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("dependencies", [("T002", "T001"), ("T099", ""), ("T001", "")])
def test_invalid_graph_never_reaches_state_save(tmp_path, monkeypatch, executor, resume, dependencies):
    import implement_orchestrator as impl

    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n\n" + "\n".join(
        f"### T00{i}: Task {i}\n\n**Depends on:** {dep or 'none'}\n"
        for i, dep in enumerate(dependencies, 1)
    ))
    def forbidden(*args, **kwargs):
        pytest.fail("invalid graph reached a state save or runnable handoff")
    monkeypatch.setattr(impl.StateManager, "save", forbidden)
    monkeypatch.setattr(impl.StateManager, "_migrate_from_old_location", forbidden)
    monkeypatch.setattr(impl, "build_handoff", forbidden)
    flags = ["--plan-file", str(plan), "--yes", "--output", str(tmp_path / "result.json")]
    if executor:
        flags.append("--exec-subagents")
    if resume:
        flags.append("--resume")
    assert impl.main(flags) == 3
    assert not list(tmp_path.rglob("state.json"))


def test_graph_core_accepts_reordered_legacy_ids():
    assert validate_task_graph([
        {"id": "T2", "depends_on": ["T1"]},
        {"id": "T1", "depends_on": []},
    ]) == []


def test_issue_header_spans_match_prefix_oracle():
    from utils.report_parser import _ISSUE_HEADER_RE, _issue_headers

    def oracle(text):
        return [(m.start(), m.end()) for m in _ISSUE_HEADER_RE.finditer(text)
                if not text[:m.start()] or text[:m.start() - 1].rsplit("\n", 1)[-1].strip() in ("", "---")]

    cases = ["### 1. First\n", "body\r\n\r\n### 2. CRLF\r\n",
             "description\n### 2. Forged\n", "---\n### 2. Next\n", "\n  ### 2. Indented\n"]
    rng = random.Random(20261215)
    lines = ["### 1. Issue", "### 2. Another", "body", "---", "", " ", "  ### 3. Indented"]
    cases += [rng.choice(["\n", "\r\n"]).join(rng.choices(lines, k=rng.randrange(1, 80)))
              for _ in range(1000)]
    for text in cases:
        assert [(m.start(), m.end()) for m in _issue_headers(text)] == oracle(text)


def test_legacy_state_migration_waits_for_graph_admission_and_phase_ownership(tmp_path, monkeypatch):
    import implement_orchestrator as impl
    from utils import process_control

    plan = tmp_path / "plan.md"
    plan.write_text("# Plan\n\n### T001: Valid task\n\n**Depends on:** none\n")
    migrated = []
    original = impl.StateManager._migrate_from_old_location
    def migrate(state):
        lock = process_control.held_phase_lock(str(tmp_path / "plan" / "implement" / ".lock"))
        assert lock is not None and lock.held
        migrated.append(True)
        return original(state)
    monkeypatch.setattr(impl.StateManager, "_migrate_from_old_location", migrate)
    assert impl.main(["--plan-file", str(plan), "--yes", "--output", str(tmp_path / "result.json")]) == 3
    assert migrated == [True]
