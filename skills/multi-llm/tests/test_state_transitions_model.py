"""Independent bounded schedules, separate from real lock/concurrency tests."""
import copy
import json
import tempfile
from pathlib import Path

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from utils import state_file, state_manager
from utils.state_manager import StateManager
from utils.task_ledger import classify

TASKS = st.sampled_from(['T001', 'T002'])
ACTORS = st.integers(0, 1)
STATUSES = st.sampled_from(['pending', 'failed', 'completed', 'skipped'])


class StateTransitions(RuleBasedStateMachine):
    """The model is last explicit task-record write wins, unless reset since load.

    Its records contain only the independently modeled fields. It never calls the
    production merger or classifier to construct an expected value.
    """
    def __init__(self):
        super().__init__()
        self.temp = tempfile.TemporaryDirectory()
        self.plan = Path(self.temp.name) / 'plan.md'
        self.plan.write_text('# Plan\n')
        initial = StateManager(self.plan)
        initial.record_task_titles({"T001": "First", "T002": "Second"})
        initial.save()
        self.actors = [StateManager(self.plan), StateManager(self.plan)]
        self.disk = {}
        self.views = [{}, {}]
        self.answers = {}
        self.answer_views = [{}, {}]
        self.progress = None
        self.progress_views = [None, None]
        self.progress_dirty = [False, False]
        self.progress_generation = 0
        self.progress_loaded = [0, 0]
        self.dirty = [set(), set()]
        self.generations = {t: 0 for t in ('T001', 'T002')}
        self.loaded = [dict(self.generations), dict(self.generations)]

    @rule(actor=ACTORS)
    def load(self, actor):
        self.actors[actor] = StateManager(self.plan)
        self.views[actor] = copy.deepcopy(self.disk)
        self.answer_views[actor] = dict(self.answers)
        self.progress_views[actor] = copy.deepcopy(self.progress)
        self.progress_dirty[actor] = False
        self.progress_loaded[actor] = self.progress_generation
        self.dirty[actor].clear()
        self.loaded[actor] = dict(self.generations)

    @rule(actor=ACTORS, task=TASKS, status=STATUSES)
    def change(self, actor, task, status):
        self.actors[actor].update_task_status(task, status, reason='model reason')
        previous = self.views[actor].get(task, (None, None))[0]
        action = self.answer_views[actor].get(task)
        if not (status == "pending" and previous in (None, "pending")) and not (status == "skipped" and action == "skip"):
            self.answer_views[actor].pop(task, None)
        self.views[actor][task] = (status, 'model reason')
        self.dirty[actor].add(task)

    @rule(actor=ACTORS)
    def save(self, actor):
        self.actors[actor].save()
        for task in self.dirty[actor]:
            if self.loaded[actor][task] == self.generations[task]:
                if task in self.views[actor]:
                    self.disk[task] = self.views[actor][task]
                else:
                    self.disk.pop(task, None)
                if task in self.answer_views[actor]:
                    self.answers[task] = self.answer_views[actor][task]
                else:
                    self.answers.pop(task, None)
        if self.progress_dirty[actor] and self.progress_loaded[actor] == self.progress_generation:
            self.progress = self.progress_views[actor]
        self.progress_views[actor] = self.progress
        self.progress_dirty[actor] = False
        self.progress_loaded[actor] = self.progress_generation
        self.views[actor] = copy.deepcopy(self.disk)
        self.answer_views[actor] = dict(self.answers)
        self.dirty[actor].clear()
        self.loaded[actor] = dict(self.generations)

    @rule(task=TASKS, status=STATUSES)
    def raw_write(self, task, status):
        with state_file.update(self.actors[0].state_file) as document:
            state_manager.update_task_status_in_state(document, task, status, 'raw reason')
        previous = self.disk.get(task, (None, None))[0]
        action = self.answers.get(task)
        if not (status == "pending" and previous in (None, "pending")) and not (status == "skipped" and action == "skip"):
            self.answers.pop(task, None)
        self.disk[task] = (status, 'raw reason')

    @rule(task=TASKS)
    def reset_task(self, task):
        with state_file.update(self.actors[0].state_file) as document:
            state_manager.clear_task_verdict(document, task)
            document.get("task_status", {}).pop(task, None)
            document.get("task_status_reasons", {}).pop(task, None)
            document.get("human_task_decisions", {}).pop(task, None)
            state_manager.mark_tasks_reset_in_state(document, [task])
        self.disk.pop(task, None)
        self.answers.pop(task, None)
        self.generations[task] += 1

    @rule(actor=ACTORS, task=TASKS, action=st.sampled_from(['done', 'skip']))
    def answer(self, actor, task, action):
        self.actors[actor].record_human_task_answers({task: action})
        self.answer_views[actor][task] = action
        self.dirty[actor].add(task)

    @rule(actor=ACTORS, value=st.integers(0, 3))
    def progress_change(self, actor, value):
        self.actors[actor].set('progress_model', {'total_items': value})
        self.progress_views[actor] = {'total_items': value}
        self.progress_dirty[actor] = True

    @rule()
    def key_reset(self):
        resetter = StateManager(self.plan)
        resetter.clear_key('progress_model')
        resetter.save()
        self.progress = None
        self.progress_generation += 1

    @rule()
    def document_reset(self):
        resetter = StateManager(self.plan)
        resetter.reset()
        resetter.record_task_titles({'T001': 'First', 'T002': 'Second'})
        resetter.save()
        self.disk.clear()
        self.answers.clear()
        for task in self.generations:
            self.generations[task] += 1
        self.progress = None
        self.progress_generation += 1

    @rule()
    def completion_with_owed_check(self):
        from utils import scoped_checks
        from utils.state_manager import ScopedCheckOwedError
        import pytest
        completer = StateManager(self.plan)
        # Begin from a settled check; this operation tests a newer obligation.
        with state_file.update(completer.state_file) as document:
            document.pop('apply_fix_scoped_check', None)
        completer = StateManager(self.plan)
        writer = StateManager(self.plan)
        scoped_checks.record_owed(writer, 'pytest -q', 'apply-fix-batch-0')
        writer.save()
        completer.mark_phase_completed('apply-code-fixes')
        completer.set('model_completion_attempt', True)
        with pytest.raises(ScopedCheckOwedError):
            completer.save()
        document = state_file.read_document_strict(completer.state_file)
        assert 'apply-code-fixes' not in document.get('phases_completed', {})
        assert document['model_completion_attempt'] is True
        assert document['apply_fix_scoped_check']

    @invariant()
    def whole_records_and_exclusive_categories(self):
        document = state_file.read_document_strict(self.actors[0].state_file)
        actual = {task: (status, document.get('task_status_reasons', {}).get(task))
                  for task, status in document['task_status'].items()}
        assert actual == self.disk
        assert document.get("human_task_decisions", {}) == self.answers
        assert document.get("progress_model") == self.progress
        rows = classify(StateManager(self.plan)).rows
        assert len(rows) == 2
        for row in rows:
            status = self.disk.get(row.task_id, ("pending", ""))[0]
            expected = {"completed": "completed", "failed": "failed",
                        "pending": "not_run", "skipped": "deferred"}[status]
            assert row.bucket == expected
        assert len({row.task_id for row in rows}) == len(rows)

    def teardown(self):
        self.temp.cleanup()


TestStateTransitions = StateTransitions.TestCase
TestStateTransitions.settings = settings(max_examples=35, stateful_step_count=20, deadline=None)


def test_model_detects_reusing_an_old_answer(monkeypatch):
    import pytest
    model = StateTransitions()
    try:
        model.change(0, 'T001', 'completed')
        model.answer(0, 'T001', 'done')
        model.save(0)
        monkeypatch.setattr(state_manager, '_consume_answer', lambda *args: None)
        model.change(0, 'T001', 'failed')
        model.save(0)
        with pytest.raises(AssertionError):
            model.whole_records_and_exclusive_categories()
    finally:
        model.teardown()


def test_model_detects_task_reset_resurrection(monkeypatch):
    import pytest
    model = StateTransitions()
    try:
        model.change(0, 'T001', 'completed')
        model.save(0)
        model.load(1)
        model.change(1, 'T001', 'failed')
        original = state_manager._merge_records
        def no_reset(base, mine, theirs, maps, lists=(), reset_map=None, touched=()):
            return original(base, mine, theirs, maps, lists, reset_map=None, touched=touched)
        monkeypatch.setattr(state_manager, '_merge_records', no_reset)
        model.reset_task('T001')
        model.save(1)
        with pytest.raises(AssertionError):
            model.whole_records_and_exclusive_categories()
    finally:
        model.teardown()
