"""Opt-in output auditing. --strict-contract-audit fails after teardown.

Exploratory runs may set MULTI_LLM_CONTRACT_AUDIT to a JSONL evidence path.
Each process writes its own file; xdist aggregates records through workeroutput.
Subprocesses require explicit capture through audit_subprocess_output.
"""
from __future__ import annotations

import collections
import contextvars
import functools
import json
import os
import threading
from pathlib import Path

import pytest
from tests.support.schema_contracts import validator

ENV = 'MULTI_LLM_CONTRACT_AUDIT'
_context = contextvars.ContextVar('contract_audit_context', default=('session', 'session'))
_lock = threading.Lock()
_records = []
_observed = collections.Counter()
_restore = []
_validators = {}
_expected = collections.Counter()
_strict = False
_enabled = False


def _record(kind, path, error, context):
    record = {'test': context[0], 'phase': context[1], 'kind': kind,
              'path': path, 'error': error}
    with _lock:
        key = (context[0], kind, path, error)
        if _expected[key]:
            _expected[key] -= 1
            return
        _records.append(record)
        if os.environ.get(ENV):
            target = Path(os.environ[ENV] + f'.{os.getpid()}.jsonl')
            try:
                with target.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps(record) + '\n')
            except Exception as exc:
                _records.append({**record, 'kind': 'auditor', 'error': repr(exc)})


def _audit(kind, document, context=None):
    if not _enabled:
        return
    context = context or _context.get()
    try:
        with _lock:
            _observed[kind] += 1
        document = json.loads(json.dumps(document, allow_nan=False))
        for error in _validators[kind].iter_errors(document):
            _record(kind, '/' + '/'.join(map(str, error.absolute_path)),
                    error.validator, context)
    except Exception as exc:
        _record('auditor', '/', f'{type(exc).__name__}: {exc}', context)


def audit_subprocess_output(output):
    """Audit captured child result lines; fail on missing instrumentation/output."""
    count = 0
    for line in output.splitlines():
        if line.startswith('MULTI_LLM_RESULT:'):
            count += 1
            try:
                _audit('result line', json.loads(line.partition(':')[2].strip()))
            except Exception as exc:
                _record('auditor', '/', str(exc), _context.get())
    if not count:
        _record('auditor', '/', 'no subprocess result line', _context.get())


def _wrap(owner, name, kind, extract):
    original = getattr(owner, name)
    @functools.wraps(original)
    def wrapped(*args, **kwargs):
        context = _context.get()  # Captured at entry, before application callbacks.
        result = original(*args, **kwargs)
        try:
            _audit(kind, extract(result, *args, **kwargs), context)
        except Exception as exc:
            _record('auditor', '/', repr(exc), context)
        return result
    setattr(owner, name, wrapped)
    _restore.append((owner, name, original))


def pytest_addoption(parser):
    parser.addoption('--strict-contract-audit', action='store_true')
    parser.addoption('--audit-state', action='store_true')
    parser.addoption('--audit-require', action='append', default=[])


def pytest_configure(config):
    global _strict, _enabled
    _strict = config.getoption('--strict-contract-audit')
    _enabled = _strict or bool(os.environ.get(ENV))
    _records.clear()
    _observed.clear()
    _expected.clear()
    if not _enabled:
        return
    from utils import cli_common, detach, status_file
    original_start = threading.Thread.start
    def start_in_context(thread, *args, **kwargs):
        context = contextvars.copy_context()
        run = thread.run
        thread.run = lambda: context.run(run)
        return original_start(thread, *args, **kwargs)
    threading.Thread.start = start_in_context
    _restore.append((threading.Thread, 'start', original_start))
    try:
        _validators.update({
            'result line': validator('result_line.schema.json'),
            '.status.json': validator('status_file.schema.json'),
            'run view': validator('status_json.schema.json', '#/definitions/run_view'),
        })
        if config.getoption('--audit-state'):
            from utils import state_file
            _validators['state.json'] = validator('state_file.schema.json')
            _wrap(state_file, 'write_document', 'state.json', lambda result, path, document, **k: document)
        _wrap(cli_common.ResultContext, 'payload', 'result line', lambda result, *a, **k: result)
        _wrap(status_file, 'write_status', '.status.json',
              lambda result, phase_dir, *a, **k: status_file.read_status(phase_dir))
        _wrap(detach, 'classify_run', 'run view', lambda result, *a, **k: result)
    except Exception as exc:
        _record('auditor', '/', repr(exc), ('session', 'configure'))


@pytest.fixture
def expect_contract_violation(request):
    """Declare one exact artifact/path/constraint violation; unused is a failure."""
    def expect(kind, path, error):
        _expected[(request.node.nodeid, kind, path, error)] += 1
    yield expect
    unused = {key: n for key, n in _expected.items() if key[0] == request.node.nodeid and n}
    if unused:
        pytest.fail(f'Unused contract expectations: {unused}')


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item):
    token = _context.set((item.nodeid, 'setup'))
    yield
    _context.reset(token)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    token = _context.set((item.nodeid, 'call'))
    yield
    _context.reset(token)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item):
    token = _context.set((item.nodeid, 'teardown'))
    yield
    _context.reset(token)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if _strict and report.when == 'teardown':
        failures = [r for r in _records if r['test'] == item.nodeid]
        if failures:
            report.outcome = 'failed'
            report.longrepr = 'Output contract violations: ' + json.dumps(failures)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    if not _enabled:
        return
    evidence = node.workeroutput.get('contract_audit')
    if error or not isinstance(evidence, dict):
        _record('auditor', '/', 'worker failed or omitted audit evidence', ('session', 'worker'))
    else:
        _records.extend(evidence['records'])
        _observed.update(evidence['observed'])


def pytest_sessionfinish(session, exitstatus):
    if not _enabled:
        return
    if hasattr(session.config, 'workerinput'):
        session.config.workeroutput['contract_audit'] = {'records': _records, 'observed': dict(_observed)}
    elif _strict:
        if not session.testscollected or not _observed:
            _record('auditor', '/', 'empty selection or no producers observed', ('session', 'finish'))
        for kind in session.config.getoption("--audit-require"):
            if not _observed[kind]:
                _record("auditor", "/", f"required producer {kind} was not observed", ("session", "finish"))
        if _records:
            session.exitstatus = 1


def pytest_unconfigure(config):
    global _enabled
    for owner, name, original in reversed(_restore):
        setattr(owner, name, original)
    _restore.clear()
    _enabled = False


def pytest_terminal_summary(terminalreporter):
    if not _enabled:
        return
    terminalreporter.section('contract audit' + (' (strict)' if _strict else ' (warning only)'))
    terminalreporter.write_line(f'Observed: {dict(_observed)}; violations: {len(_records)}')
    for record in _records[:20]:
        terminalreporter.write_line(json.dumps(record))
