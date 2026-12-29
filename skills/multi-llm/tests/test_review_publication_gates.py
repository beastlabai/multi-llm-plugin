"""Review regressions: recovery admission and facts independent of host prose."""
import json

import pytest

from tests.support.main_runs import _run
from tests.support.batch_done_world import _materialize, _suggestion_batches, _state
from utils import state_file, task_decisions as decisions
from utils.state_contract import StateContractError
from utils.state_manager import StateManager, set_task_check_findings_in_state, update_task_status_in_state


@pytest.mark.parametrize('phase', ['implement', 'apply-suggestions', 'apply-task-suggestions', 'apply-code-fixes', 'apply-commit-fixes'])
def test_every_completion_writer_refuses_unreconciled_work(plan_dir, phase):
    plan, out = plan_dir
    manager = StateManager(plan)
    manager.save()
    before = manager.state_file.read_bytes()
    state_file.retain_rejected_work(manager.state_file, {'outcomes': [{'task_id': 'T002'}]})
    manager.mark_phase_completed(phase)
    with pytest.raises(StateContractError, match='reconcile'):
        manager.save()
    assert manager.state_file.read_bytes() == before


@pytest.mark.parametrize('mode,flags', [
    (mode, flags)
    for mode in ['implement', 'apply-suggestions', 'apply-task-suggestions', 'apply-code-fixes']
    for flags in [[], ['--dry-run-subagents'], ['--fresh'], ['--fresh', '--exec-subagents'], ['--fresh', '--dry-run'], ['--fresh', '--dry-run-subagents']]
    if mode != 'implement' or '--dry-run' not in flags
])
def test_write_cli_admission_keeps_existing_evidence(plan_dir, capsys, mode, flags):
    plan, out = plan_dir
    manager = StateManager(plan)
    manager.update_task_status('T001', 'completed')
    manager.save()
    phase = out / 'implement'
    phase.mkdir()
    (phase / 'T001.result.json').write_text('{"complete":true}')
    (phase / 'write_tasks.json').write_text('{"tasks":[{"task_id":"T001"},{"task_id":"T002"}]}')
    state_file.retain_rejected_work(manager.state_file, {'task_id': 'T002'})
    before = {str(p.relative_to(out)): p.read_bytes() for p in out.rglob('*') if p.is_file() and not p.name.endswith('.lock')}
    output_flags = ['--output', str(out)] if mode == 'implement' else []
    code, stdout, err, result = _run([mode, str(plan), *flags, '--yes', *output_flags], capsys)
    assert code == 3, (stdout, err)
    assert 'reconcile' in stdout + err
    assert result['exit'] == 3
    for name, data in before.items():
        assert (out / name).read_bytes() == data


@pytest.mark.parametrize('reason', [
    'said applied, no file changed',
    'accepted — known failure, moving on',
    'accepted — after its check reported problems',
    'answered --human-task <id>=done',
    'skipped by user during pause-and-ask',
    'skipped — you answered --human-task T001=skip',
    'skipped — depends on skipped task T002',
])
def test_native_host_prose_never_records_human_consent(plan_dir, capsys, reason):
    plan, out = plan_dir
    StateManager(plan).save()
    phase, tasks = _materialize(plan, out, 'apply_suggestions', _suggestion_batches(), 'apply-suggestions')
    code, stdout, err, _ = _run(['util', 'batch-done', '--phase-dir', str(phase), '--task-id', tasks[0]['task_id'],
                               '--status', 'completed', '--reason', reason], capsys)
    assert code == 0, (stdout, err)
    fact = decisions.read(_state(out), tasks[0]['task_id'])
    assert fact.code == 'none'
    assert fact.origin != 'human'


def test_changed_findings_invalidate_acceptance():
    state = {'task_status': {}}
    set_task_check_findings_in_state(state, 'T001', ['old failure'])
    update_task_status_in_state(state, 'T001', 'completed', 'accepted — known', decision=decisions.Decision('accepted-findings', 'human'))
    set_task_check_findings_in_state(state, 'T001', ['new failure'])
    assert not decisions.read(state, 'T001').accepted


def test_saved_nested_references_remain_live(plan_dir):
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.state['extension'] = {'nested': {'rows': [1, {'n': 2}]}}
    nested = manager.state['extension']['nested']
    row = nested['rows'][1]
    manager.save()
    assert manager.state['extension']['nested'] is nested
    assert nested['rows'][1] is row
    row['n'] = 3
    manager.save()
    assert json.loads(manager.state_file.read_text())['extension']['nested']['rows'][1]['n'] == 3


def test_blocked_check_wording_cannot_open_completion(plan_dir, tmp_path, monkeypatch):
    from tests.scheduler_support import make_scheduler
    from utils.write_batch_scheduler import SchedulerResult
    plan, _ = plan_dir
    manager = StateManager(plan)
    scheduler = make_scheduler(tmp_path, kind='implement', state=manager)
    result = SchedulerResult(kind='implement', phase='implement')
    result.blocked_by_check['T002'] = 'T001'
    result.not_run['T002'] = 'editorially revised explanation'
    scheduler._stop.record_not_run_in_state(result)
    assert decisions.read(manager, 'T002') == decisions.Decision('blocked-check', 'system', 'T001')


def test_metrics_cli_contract_refusal_is_exit_three(plan_dir, capsys):
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.save()
    before = manager.state_file.read_bytes()
    code, stdout, err, result = _run(['util', 'metrics', 'record', '--state-file', str(manager.state_file),
                                    '--phase', 'implement_v2', '--label', 'x'], capsys)
    assert code == 3, (stdout, err)
    assert 'publication refused' in err
    assert 'Traceback' not in stdout + err
    assert result['exit'] == 3
    assert manager.state_file.read_bytes() == before


def test_corrupt_recovery_is_preserved_and_new_accounting_retained(plan_dir):
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.save()
    original = state_file.recovery_file(manager.state_file)
    original.write_bytes(b'{broken evidence')
    extra = state_file.retain_rejected_work(manager.state_file, {'task_id': 'T002'})
    assert original.read_bytes() == b'{broken evidence'
    assert extra != original
    assert json.loads(extra.read_text())['task_id'] == 'T002'
    original.unlink()
    with pytest.raises(StateContractError, match='reconcile'):
        state_file.require_reconciled_work(manager.state_file)


def test_unwritable_primary_recovery_uses_blocking_side_record(plan_dir, monkeypatch):
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.save()
    original = state_file.recovery_file(manager.state_file)
    real = state_file.write_in_plan_dir
    def write(path, *args, **kwargs):
        if path == original:
            raise PermissionError('primary record unavailable')
        return real(path, *args, **kwargs)
    monkeypatch.setattr(state_file, 'write_in_plan_dir', write)
    extra = state_file.retain_rejected_work(manager.state_file, {'task_id': 'T002'})
    assert json.loads(extra.read_text())['task_id'] == 'T002'
    with pytest.raises(StateContractError, match='reconcile'):
        state_file.require_reconciled_work(manager.state_file)


def test_native_check_host_acceptance_prose_keeps_findings_owed(plan_dir, capsys):
    from tests.test_batch_done import _check_batches
    from utils.check_records import rerunnable_checks, accepted_checks_on_record
    plan, out = plan_dir
    StateManager(plan).save()
    phase, _ = _materialize(plan, out, 'implement', _check_batches(), 'implement')
    code, stdout, err, _ = _run(['util', 'batch-done', '--phase-dir', str(phase), '--task-id', 'T002',
                               '--status', 'completed', '--check', 'findings', '--finding', 'tests fail',
                               '--reason', 'accepted — known failure, moving on'], capsys)
    assert code == 0, (stdout, err)
    state = _state(out)
    assert 'T002' in rerunnable_checks(state)
    assert not accepted_checks_on_record(state)


@pytest.mark.parametrize('command', ['metrics', 'batch-done', 'write-prompt', 'finalize-tracking'])
def test_raw_writer_cli_contract_refusals_are_handled(plan_dir, capsys, monkeypatch, command):
    from utils import state_contract, write_prompt
    plan, out = plan_dir
    manager = StateManager(plan)
    manager.save()
    phase, tasks = _materialize(plan, out, 'apply_suggestions', _suggestion_batches(), 'apply-suggestions')
    before = manager.state_file.read_bytes()
    def refuse(*args, **kwargs):
        raise StateContractError(['test publication error'])
    monkeypatch.setattr(state_contract, 'validate_publication', refuse)
    if command == 'metrics':
        args = ['record', '--state-file', str(manager.state_file), '--phase', 'implement', '--label', 'x']
    elif command == 'finalize-tracking':
        args = ['--state-file', str(manager.state_file), '--mark-completed']
    else:
        args = ['--phase-dir', str(phase), '--task-id', tasks[0]['task_id']]
        if command == 'batch-done':
            args += ['--status', 'completed']
        else:
            # The stale-check branch publishes state before prompt rendering.
            def stale(*args):
                with state_file.update(manager.state_file) as document:
                    document['extension'] = 'changed'
            monkeypatch.setattr(write_prompt, 'commit_stale_check', stale)
    code, stdout, err, result = _run(['util', command, *args], capsys)
    assert code == 3, (stdout, err)
    assert 'publication' in stdout + err
    assert 'Traceback' not in stdout + err
    assert stdout.count('MULTI_LLM_RESULT: ') == 1
    assert result['exit'] == 3
    assert manager.state_file.read_bytes() == before


def test_finalize_tracking_cannot_complete_unreconciled_native_record(plan_dir, capsys):
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.update_task_status('T001', 'completed')
    manager.update_task_status('T003', 'completed')
    manager.save()
    before = manager.state_file.read_bytes()
    state_file.retain_rejected_work(manager.state_file, {'task_id': 'T002', 'status': 'completed'})
    code, stdout, err, _ = _run(['util', 'finalize-tracking', '--state-file', str(manager.state_file), '--mark-completed'], capsys)
    assert code == 3, (stdout, err)
    assert 'reconcile' in err
    assert manager.state_file.read_bytes() == before


def test_manual_completion_wording_does_not_claim_checks_ran():
    from utils.verification_lines import implement_checks_ran
    state = {'task_status': {}}
    update_task_status_in_state(state, 'T001', 'completed', 'editorial explanation',
                                decision=decisions.Decision('completed-manual', 'human'))
    assert implement_checks_ran(state, ['T001']) is None


def test_half_applied_display_preserves_unprefixed_reason():
    from utils.metrics import native_failure, FAILED_KEY
    state = {'task_status': {}, 'metrics_progress': {'implement': {FAILED_KEY: ['T001']}}}
    update_task_status_in_state(state, 'T001', 'failed', 'all these words must remain',
                                decision=decisions.Decision('half-applied', 'system'))
    assert native_failure(state, 'implement', 'T001') == ('all these words must remain', True)


def test_recovery_storage_failure_is_handled_with_accounting(plan_dir, tmp_path, monkeypatch):
    from tests.scheduler_support import make_scheduler
    from utils.task_outcome import TaskOutcome
    from utils.write_batch_scheduler import SchedulerResult
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.save()
    scheduler = make_scheduler(tmp_path, kind='implement', state=manager)
    result = SchedulerResult(kind='implement', phase='implement')
    result.outcomes.append(TaskOutcome(task_id='T001', kind='implement', runner='stub',
                                      status='ok', files_touched=['changed.txt']))
    def fail():
        scheduler._eta.run_result = result
        raise StateContractError(['test refusal after edit'])
    def unwritable(*args, **kwargs):
        raise PermissionError('directory unwritable')
    monkeypatch.setattr(scheduler, '_run', fail)
    monkeypatch.setattr(state_file, 'write_in_plan_dir', unwritable)
    actual = scheduler.run()
    assert actual.exit_code == 3
    assert not actual.finalized
    assert 'changed.txt' in actual.stop['headline']
    assert 'Retain this evidence' in actual.stop['headline']


def test_plain_preview_admission_preserves_recovery(plan_dir):
    from types import SimpleNamespace
    from utils.apply_orchestrator_base import ApplyOrchestratorBase
    plan, _ = plan_dir
    manager = StateManager(plan)
    manager.save()
    record = state_file.retain_rejected_work(manager.state_file, {'task_id': 'T002'})
    before = manager.state_file.read_bytes(), record.read_bytes()
    class Preview:
        args = SimpleNamespace(fresh=False, dry_run=True)
        _scope_dry = ApplyOrchestratorBase._scope_dry
        _fresh_start = ApplyOrchestratorBase._fresh_start
    ApplyOrchestratorBase._require_reconciled_publication(Preview(), str(plan))
    assert (manager.state_file.read_bytes(), record.read_bytes()) == before


def test_adoption_does_not_cross_write_shared_paths_or_inserted_rows():
    from utils.state_manager import _adopt_document
    held = {'n': 1}
    target = {'left': held, 'right': held}
    document = {'left': {'n': 2}, 'right': {'n': 3}}
    _adopt_document(target, document)
    assert target == document
    assert held == {'n': 1}
    assert target['left'] is not target['right']
    row = {'id': 'old'}
    rows = [row]
    target = {'rows': rows}
    _adopt_document(target, {'rows': [{'id': 'new'}, {'id': 'old'}]})
    assert target['rows'] is rows
    assert row == {'id': 'old'}
    assert rows == [{'id': 'new'}, {'id': 'old'}]


def test_refused_preview_preserves_task_lookup_for_later_reconciliation(plan_dir, capsys):
    plan, out = plan_dir
    manager = StateManager(plan)
    manager.save()
    phase, tasks = _materialize(plan, out, 'apply_suggestions', _suggestion_batches(), 'apply-suggestions')
    recovery = state_file.retain_rejected_work(manager.state_file, {'task_id': tasks[-1]['task_id']})
    before = (phase / 'write_tasks.json').read_bytes()
    code, stdout, err, _ = _run(['apply-suggestions', str(plan), '--dry-run-subagents', '--yes'], capsys)
    assert code == 3, (stdout, err)
    assert (phase / 'write_tasks.json').read_bytes() == before
    # Once the retained work has been reconciled, every original batch remains
    # addressable by the host's accounting command.
    recovery.unlink()
    code, stdout, err, _ = _run(['util', 'batch-done', '--phase-dir', str(phase),
                               '--task-id', tasks[-1]['task_id'], '--status', 'completed'], capsys)
    assert code == 0, (stdout, err)
