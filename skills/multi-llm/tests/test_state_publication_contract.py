"""Current publication rejection is separate from permissive historical reads."""
import copy
import json
import time

import pytest

from utils import state_file
from utils.state_contract import StateContractError, validate_publication
from utils.state_manager import StateManager
from tests.support.schema_contracts import errors


@pytest.fixture
def manager(tmp_path):
    plan = tmp_path / 'plan.md'
    plan.write_text('# Plan')
    manager = StateManager(plan)
    manager.save()
    return manager


def test_rejection_keeps_bytes_baseline_and_journal_for_retry(manager):
    before = manager.state_file.read_bytes()
    baseline = manager._baseline_text
    manager.update_task_status('T001', 7)
    journal = set(manager._touched)
    with pytest.raises(StateContractError, match='task_status.T001'):
        manager.save()
    assert manager.state_file.read_bytes() == before
    assert manager._baseline_text == baseline
    assert manager._touched == journal
    manager.update_task_status('T001', 'completed')
    manager.save()
    assert not errors('state_file.schema.json', state_file.read_document_strict(manager.state_file))


def test_unrelated_legacy_unit_survives_but_invalid_replacement_does_not(manager):
    doc = state_file.read_document_strict(manager.state_file)
    doc['task_status']['T099'] = 1
    manager.state_file.write_text(json.dumps(doc))  # historical fixture, no current writer
    manager.reload()
    manager.update_task_status('T001', 'completed')
    with pytest.warns(UserWarning, match='Preserved legacy'):
        manager.save()
    before = manager.state_file.read_bytes()
    manager.update_task_status('T099', 2)
    with pytest.raises(StateContractError, match='T099'):
        manager.save()
    assert manager.state_file.read_bytes() == before


def test_changed_other_field_of_same_invalid_task_is_replaced_unit(manager):
    doc = state_file.read_document_strict(manager.state_file)
    doc['task_status']['T099'] = 1
    manager.state_file.write_text(json.dumps(doc))
    with pytest.raises(StateContractError, match='T099'):
        with state_file.update(manager.state_file) as state:
            state['task_status_reasons'] = {'T099': 'new reason'}


def test_fresh_document_required_fields_and_partial_bookkeeping_contract(tmp_path):
    path = tmp_path / 'state.json'
    with pytest.raises(StateContractError, match='plan_path'):
        state_file.write_document(path, {'task_status': {}})
    state_file.write_document(path, {'metrics': {}}, partial=True)
    with pytest.warns(UserWarning):
        with state_file.update(path) as document:
            document['extension'] = {'future': True}
    with pytest.raises(StateContractError, match='task_status'):
        with state_file.update(path) as document:
            document['task_status'] = {'T001': True}


def test_fresh_disk_is_authority_for_legacy_exemption(manager):
    manager.update_task_status('T001', 'completed')
    doc = state_file.read_document_strict(manager.state_file)
    doc['task_status']['T099'] = False
    manager.state_file.write_text(json.dumps(doc))
    with pytest.warns(UserWarning):
        manager.save()
    assert state_file.read_document_strict(manager.state_file)['task_status']['T099'] is False


def test_schema_infrastructure_failure_is_never_success(manager, monkeypatch):
    from utils import state_contract
    before = manager.state_file.read_bytes()
    def broken(_):
        raise RuntimeError('schema unavailable')
    monkeypatch.setattr(state_contract, 'load_schema', broken)
    manager.update_task_status('T001', 'completed')
    with pytest.raises(OSError, match='schema unavailable'):
        manager.save()
    assert manager.state_file.read_bytes() == before


def test_unknown_extension_and_future_string_version_are_preserved(manager):
    doc = copy.deepcopy(manager.state)
    doc['schema_version'] = 'future-version'
    doc['future_field'] = {'data': [1, True]}
    validate_publication(doc, None)
    state_file.write_document(manager.state_file, doc)
    assert state_file.read_document_strict(manager.state_file)['future_field'] == doc['future_field']


def test_representative_validation_overhead_is_bounded(manager):
    doc = copy.deepcopy(manager.state)
    doc['task_status'] = {f'T{i:03d}': 'completed' for i in range(100)}
    started = time.monotonic()
    for _ in range(10):
        validate_publication(doc, None)
    assert time.monotonic() - started < 5


def test_after_edit_refusal_keeps_outcome_and_blocks_redispatch(manager, tmp_path, monkeypatch):
    from tests.scheduler_support import make_scheduler
    from utils.task_outcome import TaskOutcome
    from utils.write_batch_scheduler import SchedulerResult
    scheduler = make_scheduler(tmp_path, kind='implement', state=manager)
    result = SchedulerResult(kind='implement', phase='implement')
    edited = tmp_path / 'changed.txt'
    def completed_but_unpublished():
        edited.write_text('completed edit')
        result.outcomes.append(TaskOutcome(task_id='T001', kind='implement', runner='stub',
                                          status='ok', files_touched=['changed.txt']))
        scheduler._eta.run_result = result
        manager.update_task_status('T001', 'completed')
        manager.set('tracked_files', [{'path': 'changed.txt', 'action': 'typo', 'task_id': 'T001'}])
        manager.save()
        return result
    monkeypatch.setattr(scheduler, '_run', completed_but_unpublished)
    before = manager.state_file.read_bytes()
    actual = scheduler.run()
    assert actual.exit_code == 3
    assert not actual.finalized
    assert actual.outcomes[0].task_id == 'T001'
    assert edited.read_text() == 'completed edit'
    assert manager.state_file.read_bytes() == before
    recovery = json.loads(state_file.recovery_file(manager.state_file).read_text())
    assert recovery['outcomes'][0]['files_touched'] == ['changed.txt']
    assert recovery['candidate_state']['tracked_files'][0]['action'] == 'typo'
    monkeypatch.setattr(scheduler, '_run', lambda: pytest.fail('dispatched before reconciliation'))
    assert scheduler.run().exit_code == 3


@pytest.mark.parametrize('key,old_rows,new_row', [
    ('tracked_files', [{'path': 'legacy', 'action': 'old-invalid', 'task_id': 'T099'}], {'path': 'new', 'action': 'created', 'task_id': 'T001'}),
    ('metrics', [{'label': 17, 'timestamp': 'old'}], {'label': 'new', 'timestamp': 'now'}),
])
def test_unrelated_append_preserves_legacy_merge_unit(manager, key, old_rows, new_row):
    old = copy.deepcopy(manager.state)
    old[key] = {'implement': old_rows} if key == 'metrics' else old_rows
    candidate = copy.deepcopy(old)
    rows = candidate[key]['implement'] if key == 'metrics' else candidate[key]
    rows.append(new_row)
    with pytest.warns(UserWarning, match='Preserved legacy'):
        validate_publication(candidate, old)
    rows[0]['label' if key == 'metrics' else 'task_id'] = 'changed'
    # Keep the first row invalid while changing another field of its unit.
    if key == 'metrics':
        rows[0]['label'] = 18
    with pytest.raises(StateContractError):
        validate_publication(candidate, old)


def test_phase_and_decomposition_units_are_indivisible(manager):
    old = copy.deepcopy(manager.state)
    old['phases_completed'] = {'implement': 1}
    candidate = copy.deepcopy(old)
    candidate['phases_started'] = {'review-plan': 'now'}
    with pytest.warns(UserWarning):
        validate_publication(candidate, old)
    candidate['phases_started']['implement'] = 'now'
    with pytest.raises(StateContractError, match='phases_completed'):
        validate_publication(candidate, old)
    old = copy.deepcopy(manager.state)
    old['task_titles'] = {'T001': 1}
    candidate = copy.deepcopy(old)
    candidate['implement_task_ids'] = ['T001']
    with pytest.raises(StateContractError, match='task_titles'):
        validate_publication(candidate, old)


def test_parallel_refusals_append_accounting_and_keep_non_json_diagnostics(manager):
    path = state_file.retain_rejected_work(manager.state_file, {'task_id': 'T001', 'findings': ['first']})
    state_file.retain_rejected_work(manager.state_file, {'task_id': 'T002', 'invalid': float('nan')})
    stored = json.loads(path.read_text())
    assert stored['task_id'] == 'T001'
    assert stored['findings'] == ['first']
    assert stored['additional_refusals'][0]['task_id'] == 'T002'
    assert stored['additional_refusals'][0]['invalid']['non_json_type'] == 'float'


def test_refusal_facts_use_policy_hits_independently_of_wording(tmp_path):
    from tests.scheduler_support import make_scheduler
    from utils.task_outcome import TaskOutcome
    from utils.write_batch_scheduler import SchedulerResult
    from utils.write_safety import PolicyHit
    scheduler = make_scheduler(tmp_path, kind='implement')
    result = SchedulerResult(kind='implement', phase='implement')
    result.refusals.policy_hits['T001'] = [PolicyHit(path='../outside', outside=True)]
    scheduler._eta.run_result = result
    outcome = TaskOutcome(task_id='T001', kind='implement', runner='stub', status='rejected', reason='new editorial wording')
    facts = scheduler._batch_facts({'task_id': 'T001'}, outcome, 'failed', outcome.reason, dispatched=False, kept=False)
    assert facts.decision.code == 'refused-before-dispatch'
    assert facts.decision.outside_scope
