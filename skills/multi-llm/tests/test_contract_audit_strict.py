"""Negative examples execute in isolated pytest processes, with outer deadlines."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def probe(tmp_path, body, *extra):
    (tmp_path / 'test_probe.py').write_text(body, encoding='utf-8')
    env = {**os.environ, 'PYTHONPATH': str(ROOT)}
    return subprocess.run([sys.executable, '-m', 'pytest', '-p', 'tests.contract_audit',
                           '--strict-contract-audit', '-q', *extra],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=40)


@pytest.mark.parametrize('body', [
    'def test_bad():\n from tests.contract_audit import _audit\n _audit("result line", {"exit_code": "wrong"})\n',
    'def test_bad():\n from tests.contract_audit import _audit\n _audit("result line", {"bad": object()})\n',
    'def test_bad():\n from tests.contract_audit import _audit, _validators\n _validators.clear()\n _audit("result line", {})\n',
    'def test_empty():\n pass\n',
    'def test_unused(expect_contract_violation):\n expect_contract_violation("result line", "/x", "type")\n',
])
def test_bad_contract_or_instrumentation_fails(tmp_path, body):
    result = probe(tmp_path, body)
    assert result.returncode != 0, result.stdout + result.stderr
    assert 'contract' in result.stdout.lower(), result.stdout + result.stderr


def test_swallowed_errors_cannot_hide_violations(tmp_path):
    result = probe(tmp_path, 'def test_bad():\n from tests.contract_audit import _audit\n try:\n  _audit("result line", {"exit_code": "wrong"})\n except Exception:\n  pass\n')
    assert result.returncode == 1, result.stdout + result.stderr


def test_exact_expected_violation_is_consumed(tmp_path):
    result = probe(tmp_path, '''def test_expected(expect_contract_violation):
 from tests.contract_audit import _audit, _validators
 from jsonschema import Draft7Validator
 _validators['probe'] = Draft7Validator({'type': 'integer'})
 expect_contract_violation('probe', '/', 'type')
 _audit('probe', 'bad')
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_worker_evidence_is_aggregated(tmp_path):
    result = probe(tmp_path, 'def test_bad():\n from tests.contract_audit import _audit\n _audit("result line", {})\n', '-n', '2')
    assert result.returncode == 1, result.stdout + result.stderr


def test_explicit_capture_observes_real_child_payload(tmp_path):
    result = probe(tmp_path, '''def test_child():
 import json, subprocess, sys
 from tests.contract_audit import audit_subprocess_output
 child = subprocess.run([sys.executable, '-c', 'from utils.cli_common import ResultContext; ResultContext("status").emit(0)'], capture_output=True, text=True, timeout=10)
 assert child.returncode == 0, child.stderr
 audit_subprocess_output(child.stdout)
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'result line' in result.stdout


def test_joined_thread_keeps_originating_test_and_expected_scope(tmp_path):
    result = probe(tmp_path, '''def test_thread(expect_contract_violation):
 import threading
 from tests.contract_audit import _audit, _validators
 from jsonschema import Draft7Validator
 _validators['probe'] = Draft7Validator({'type': 'integer'})
 expect_contract_violation('probe', '/', 'type')
 thread = threading.Thread(target=lambda: _audit('probe', 'bad'))
 thread.start()
 thread.join(timeout=5)
 assert not thread.is_alive()
''')
    assert result.returncode == 0, result.stdout + result.stderr
