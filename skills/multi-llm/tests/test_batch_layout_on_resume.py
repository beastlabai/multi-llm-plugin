"""A stopped apply run resumed under another batch layout.

Six MEDIUM additions to one plan section: the default layout (four per batch)
makes two batches, `--no-batch` six. Resume evidence is keyed by the batch
(`ResumeEvidence.task_fingerprint`), so under another layout the finished
batch's items read as never done and are dispatched again. This is why
`--max-batch-size` is refused rather than honoured
(`apply_orchestrator_base.refuse_unsupported_batch_size`); `--no-batch` still
changes the layout, so changed-layout continuation must also be refused.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests.support.write_orchestrators import (  # noqa: E402
    _ApplyRig,
    _validation,
    orchestrator_repo,  # noqa: F401 - the repo fixture
)


def _one_section_groups(count):
    return [
        {"theme": f"theme {n}", "category": "c", "models": ["m"],
         "suggestions": [{
             "title": f"suggestion {n}", "desc": f"Do {n}.",
             "type": "addition", "reference": "## Step 1: Alpha",
             "importance": "MEDIUM", "source_model": "m",
         }]}
        for n in range(count)
    ]


class _LayoutRig(_ApplyRig):

    def _review(self, repo, prefix, statuses=("valid",) * 6):
        plan = super()._review(repo, prefix, statuses)
        review = repo.root / "plans" / "apply" / "review-plan"
        (review / "grouped.json").write_text(
            json.dumps(_one_section_groups(len(statuses))), encoding="utf-8")
        (review / "validation.json").write_text(
            json.dumps(_validation(list(statuses))), encoding="utf-8")
        return plan

    def _ids(self, plan, *flags):
        import apply_suggestions_orchestrator as orchestrator

        assert orchestrator.main(
            ["--plan-file", str(plan), "--yes", "--dry-run-subagents", *flags]) == 0
        tasks = json.loads((self._phase_dir(plan) / "write_tasks.json").read_text())
        return [task["expected_ids"] for task in tasks["batches"]]


class TestNoBatchOnResume(_LayoutRig):

    def test_default_layout_has_two_batches(self, repo):
        plan = self._review(repo, "x")
        assert [len(b) for b in self._ids(plan)] == [4, 2]

    @pytest.mark.parametrize("original,changed", [([], ["--no-batch"]), (["--no-batch"], [])])
    def test_changed_layout_is_refused_without_dispatch(self, repo, original, changed):
        plan = self._review(repo, "x")
        ids = self._ids(plan, *original)
        assert self._run(repo, plan, ids[0], *original, content="run1\n") == 3
        stopped = plan.read_bytes()
        phase = self._phase_dir(plan)
        before = (phase / "write_tasks.json").read_bytes()
        log = repo.tmp_path / "resume.jsonl"
        repo.monkeypatch.setenv("MOCK_LLM_CALL_LOG", str(log))
        assert self._run(repo, plan, sum(ids, []), "--resume", *changed, content="run2\n") == 3
        assert not log.exists()
        assert plan.read_bytes() == stopped
        assert (phase / "write_tasks.json").read_bytes() == before

    @pytest.mark.parametrize("flags", [[], ["--no-batch"]])
    def test_unchanged_layout_resumes(self, repo, flags):
        plan = self._review(repo, "x")
        ids = self._ids(plan, *flags)
        assert self._run(repo, plan, ids[0], *flags, content="run1\n") == 3
        assert self._run(repo, plan, sum(ids, []), "--resume", *flags, content="run2\n") == 0

    def test_legacy_layout_is_allowed_with_warning(self, repo, capsys):
        plan = self._review(repo, "x")
        ids = self._ids(plan)
        path = self._phase_dir(plan) / "write_tasks.json"
        document = json.loads(path.read_text())
        document.pop("batch_layout")
        path.write_text(json.dumps(document))
        assert self._run(repo, plan, sum(ids, []), "--resume", content="run1\n") == 0
        assert "no recorded batch layout" in capsys.readouterr().err


class TestMaxBatchSizeOnResume(_LayoutRig):

    def test_a_resume_with_another_max_batch_size_is_refused_before_anything_runs(self, repo):
        plan = self._review(repo, "x")
        ids = self._ids(plan)
        assert self._run(repo, plan, ids[0], content="run1\n") == 3
        stopped = plan.read_text(encoding="utf-8")
        log = repo.tmp_path / "resume.jsonl"
        repo.monkeypatch.setenv("MOCK_LLM_CALL_LOG", str(log))
        with pytest.raises(SystemExit) as exc:
            self._run(repo, plan, sum(ids, []), "--resume", "--max-batch-size", "1",
                      content="run2\n")
        assert exc.value.code == 2
        assert not log.exists()
        assert plan.read_text(encoding="utf-8") == stopped


def test_the_public_command_refuses_it_as_a_usage_error(tmp_path):
    """Through `multi_llm.py` a usage error is exit 3 (exit 2 means "nothing
    to do"), and nothing is written."""
    skill = Path(__file__).resolve().parent.parent
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans" / "p.md").write_text("# P\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if ".git" not in p.parts)
    result = subprocess.run(
        [sys.executable, str(skill / "multi_llm.py"), "apply-suggestions", "plans/p.md",
         "--max-batch-size", "2"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120,
        env={**os.environ, "MULTI_LLM_TEST_MODE": "1"},
    )
    assert result.returncode == 3, result.stderr
    assert "--max-batch-size 2 is refused" in result.stderr
    after = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if ".git" not in p.parts)
    assert after == before


def test_a_stored_retry_drops_the_cap_it_was_recorded_with():
    """A run recorded before the refusal may carry a cap that had no effect;
    replayed, it would turn the resume into a usage error."""
    from utils import cli_common

    stored = ["--yes", "--max-batch-size", "2", "--exec-subagents", "--max-batch-size=5",
              "--max-batch", "3", "--max-b=6", "--no-batch"]
    assert cli_common.current_replay_flags(stored, mode="apply-suggestions") == [
        "--yes", "--exec-subagents", "--no-batch"]


def test_the_commit_front_door_refuses_another_cap_before_it_writes(capsys):
    from utils import commit_front_door

    with pytest.raises(SystemExit) as exc:
        commit_front_door._parse_door(
            "apply-commit-fixes", ["--max-batch-size", "5"], door="--apply-commit-fixes")
    assert exc.value.code == 2
    assert "--max-batch-size 5 is refused" in capsys.readouterr().err
    typed = commit_front_door._parse_door(
        "apply-commit-fixes", ["--max-batch-size", "3"], door="--apply-commit-fixes")
    assert typed.namespace.max_batch_size == 3

class TestWriteOwnership(_LayoutRig):
    @pytest.mark.parametrize("flags", [["--fresh"], ["--mark-completed"], ["--resume"]])
    def test_outstanding_native_batch_blocks_phase_mutations(self, repo, flags):
        from utils import native_write_lease

        plan = self._review(repo, "x")
        ids = self._ids(plan)
        phase = self._phase_dir(plan)
        native_write_lease.claim(phase, "apply-batch-0")
        state_path = phase.parent / "state.json"
        before = state_path.read_bytes()
        stopped = plan.read_bytes()
        log = repo.tmp_path / "blocked.jsonl"
        repo.monkeypatch.setenv("MOCK_LLM_CALL_LOG", str(log))
        assert self._run(repo, plan, sum(ids, []), *flags, content="unsafe\n") == 3
        assert not log.exists()
        assert state_path.read_bytes() == before
        assert plan.read_bytes() == stopped

    def test_abandoned_native_batch_can_be_recorded_failed(self, repo):
        from utils import batch_done, native_write_lease

        plan = self._review(repo, "x")
        self._ids(plan)
        phase = self._phase_dir(plan)
        native_write_lease.claim(phase, "apply-batch-0")
        assert batch_done.main(["--phase-dir", str(phase), "--task-id", "apply-batch-0",
                                "--status", "failed", "--reason", "abandoned"]) == 0
        assert native_write_lease.pending(phase) == []

    def test_foreground_holder_blocks_a_second_apply(self, repo):
        plan = self._review(repo, "x")
        ids = self._ids(plan)
        phase = self._phase_dir(plan)
        script = '''
import sys
from utils.process_control import PhaseLock
lock = PhaseLock(sys.argv[1])
lock.acquire({"pid": __import__("os").getpid(), "mode": "apply-suggestions"})
print("ready", flush=True)
sys.stdin.read(1)
lock.release()
'''
        skill = str(Path(__file__).resolve().parent.parent)
        child = subprocess.Popen([sys.executable, "-c", script, str(phase / ".lock")],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                 env={**os.environ, "PYTHONPATH": skill})
        try:
            assert child.stdout.readline().strip() == "ready"
            with pytest.raises(SystemExit) as stopped:
                self._run(repo, plan, sum(ids, []), "--resume", content="unsafe\n")
            assert stopped.value.code == 3
        finally:
            child.communicate("x", timeout=10)
        assert child.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "phase-directory", "output-directory"])
def test_phase_ownership_never_writes_through_a_link(tmp_path, kind):
    from types import SimpleNamespace
    from utils import detach, held_folder, process_control

    root = tmp_path / "plan-parent"
    root.mkdir()
    held_folder.anchor_plan_dir(root)
    out = root / "p"
    out.mkdir()
    phase = out / "implement"
    victim_dir = tmp_path / "outside"
    victim_dir.mkdir()
    victim = victim_dir / ".lock"
    victim.write_text("keep me")
    if kind == "output-directory":
        out.rmdir()
        out.symlink_to(victim_dir, target_is_directory=True)
    elif kind == "phase-directory":
        phase.symlink_to(victim_dir, target_is_directory=True)
    else:
        phase.mkdir()
        if kind == "symlink":
            (phase / ".lock").symlink_to(victim)
        else:
            os.link(victim, phase / ".lock")
    with detach.PhaseRun() as ownership, pytest.raises(SystemExit) as refused:
        ownership.take(str(phase), mode="implement", plan_file=str(root / "p.md"), args=SimpleNamespace())
    assert refused.value.code == 3
    assert victim.read_text() == "keep me"
    assert sorted(p.name for p in victim_dir.iterdir()) == [".lock"]
    assert process_control.held_phase_lock(str(phase / ".lock")) is None
