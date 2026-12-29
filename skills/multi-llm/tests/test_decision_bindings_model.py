"""Decision model extension: task-unit merge, older writers and answer binding."""
import copy
import tempfile
from pathlib import Path

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from utils import state_file, state_manager, task_decisions
from utils.state_manager import StateManager


class DecisionTransitions(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.temp = tempfile.TemporaryDirectory()
        self.plan = Path(self.temp.name) / 'plan.md'
        self.plan.write_text('# Plan')
        manager = StateManager(self.plan)
        manager.record_task_titles({'T001': 'One', 'T002': 'Two'})
        manager.save()
        self.path = manager.state_file
        self.actors = [StateManager(self.plan), StateManager(self.plan)]
        self.expected = {}
        self.views = [{}, {}]
        self.dirty = [set(), set()]
        self.generation = 0
        self.loaded = [0, 0]

    @rule(actor=st.integers(0, 1))
    def load(self, actor):
        self.actors[actor] = StateManager(self.plan)
        self.views[actor] = copy.deepcopy(self.expected)
        self.dirty[actor].clear()
        self.loaded[actor] = self.generation

    @rule(actor=st.integers(0, 1), task=st.sampled_from(['T001', 'T002']),
          accepted=st.booleans())
    def decide(self, actor, task, accepted):
        status, code = ('completed', 'accepted-failed') if accepted else ('skipped', 'declined')
        # The wording deliberately cannot be decoded as legacy acceptance.
        self.actors[actor].record_human_task_answers({task: 'done' if accepted else 'skip'})
        self.actors[actor].update_task_status(task, status, 'wording is presentation',
            decision=task_decisions.Decision(code, 'human'))
        self.views[actor][task] = (status, code, 'done' if accepted else 'skip')
        self.dirty[actor].add(task)

    @rule(actor=st.integers(0, 1))
    def save(self, actor):
        self.actors[actor].save()
        if self.loaded[actor] == self.generation:
            for task in self.dirty[actor]:
                self.expected[task] = self.views[actor][task]
        self.views[actor] = copy.deepcopy(self.expected)
        self.loaded[actor] = self.generation
        self.dirty[actor].clear()

    @rule(task=st.sampled_from(['T001', 'T002']))
    def old_writer_replaces_stop(self, task):
        with state_file.update(self.path) as document:
            document.setdefault('task_status', {})[task] = 'failed'
            document.setdefault('task_status_reasons', {})[task] = 'new unknown stop'
            document.get('human_task_decisions', {}).pop(task, None)
        self.expected[task] = ('failed', 'none', None)

    @rule()
    def reset(self):
        manager = StateManager(self.plan)
        manager.reset()
        manager.save()
        self.expected.clear()
        self.generation += 1

    @invariant()
    def facts_and_answers_follow_the_same_record(self):
        doc = state_file.read_document_strict(self.path)
        for task in ('T001', 'T002'):
            status, code, answer = self.expected.get(task, (None, 'none', None))
            assert doc.get('task_status', {}).get(task) == status
            assert task_decisions.read(doc, task).code == code
            assert doc.get('human_task_decisions', {}).get(task) == answer

    def teardown(self):
        self.temp.cleanup()


TestDecisionTransitions = DecisionTransitions.TestCase
TestDecisionTransitions.settings = settings(max_examples=40, stateful_step_count=20, deadline=None)


def test_binding_copies_stop_evidence_and_unknown_text_never_accepts():
    doc = {'task_check_findings': {'T001': ['first finding']}}
    state_manager.update_task_status_in_state(doc, 'T001', 'completed', 'presentation',
        decision=task_decisions.Decision('accepted-findings', 'human'))
    doc['task_check_findings']['T001'].append('new finding')
    assert task_decisions.read(doc, 'T001').code == 'none'


def test_recorded_acceptance_is_not_reused_for_a_retry():
    doc = {'human_task_decisions': {'T001': 'done'}}
    state_manager.update_task_status_in_state(doc, 'T001', 'completed', 'new wording',
        decision=task_decisions.Decision('accepted-failed', 'human'))
    assert doc['human_task_decisions']['T001'] == 'done'
    state_manager.update_task_status_in_state(doc, 'T001', 'pending')
    assert 'human_task_decisions' not in doc
    assert 'task_decision_facts' not in doc


def test_inconsistent_explicit_decision_cannot_keep_an_old_answer():
    import pytest
    for status in ('pending', 'failed', 'skipped'):
        doc = {'task_status': {'T001': 'completed'}, 'human_task_decisions': {'T001': 'done'}}
        before = copy.deepcopy(doc)
        with pytest.raises(ValueError, match='contradicts'):
            state_manager.update_task_status_in_state(doc, 'T001', status, 'new stop',
                decision=task_decisions.Decision('accepted-failed', 'human'))
        assert doc == before
        assert not task_decisions.answer_produced('done', status, 'new stop',
            task_decisions.Decision('accepted-failed', 'human'))


def test_actual_human_writer_keeps_semantics_when_prose_changes(tmp_path):
    from utils.human_task_plan import resolve_human_task_plan, persist_human_task_plan
    from utils.task_ledger import classify
    plan_path = tmp_path / 'plan.md'
    plan_path.write_text('# Plan')
    manager = StateManager(plan_path)
    manager.record_task_titles({'T001': 'Failure accepted'})
    plan = resolve_human_task_plan([{'task_id': 'T001', 'executor_role': 'agent'}],
                                   strategy=None, decisions={'T001': 'done'})
    plan.accepted['T001'] = 'Editorial wording with no decision prefix'
    persist_human_task_plan(manager, plan)
    assert classify(manager).rows[0].bucket == 'accepted_failed'


def test_model_detects_omitted_task_fact_merge_map(monkeypatch):
    import pytest
    model = DecisionTransitions()
    try:
        monkeypatch.setattr(state_manager, '_TASK_RECORD_MAPS', tuple(
            key for key in state_manager._TASK_RECORD_MAPS if key != 'task_decision_facts'))
        model.decide(0, 'T001', True)
        model.save(0)
        model.decide(1, 'T002', True)
        model.save(1)
        with pytest.raises(AssertionError):
            model.facts_and_answers_follow_the_same_record()
    finally:
        model.teardown()


def test_model_detects_stale_fact_acceptance(monkeypatch):
    import pytest
    model = DecisionTransitions()
    try:
        model.decide(0, 'T001', True)
        model.save(0)
        model.old_writer_replaces_stop('T001')
        original = task_decisions.read
        def stale_reader(document, task):
            stored = document.get('task_decision_facts', {}).get(task)
            return task_decisions.Decision(stored['code'], stored['origin']) if stored else original(document, task)
        monkeypatch.setattr(task_decisions, 'read', stale_reader)
        with pytest.raises(AssertionError):
            model.facts_and_answers_follow_the_same_record()
    finally:
        model.teardown()


def test_old_writer_cannot_reuse_acceptance_sentence_after_evidence_or_key_reset():
    reason = 'accepted — after its check reported problems'
    original = {'task_check_findings': {'T001': ['old finding']}}
    state_manager.update_task_status_in_state(original, 'T001', 'completed', reason,
        decision=task_decisions.Decision('accepted-findings', 'human'))
    assert task_decisions.read(original, 'T001').accepted
    for field, value in [('task_check_findings', {'T001': ['new finding']}),
                         ('state_resets', {'task_check_findings': 'new reset'})]:
        changed = copy.deepcopy(original)
        changed[field] = value
        assert not task_decisions.read(changed, 'T001').accepted
        # A new explicit writer can bind consent to precisely these facts.
        state_manager.update_task_status_in_state(changed, 'T001', 'completed', reason,
            decision=task_decisions.Decision('accepted-findings', 'human'))
        assert task_decisions.read(changed, 'T001').accepted
