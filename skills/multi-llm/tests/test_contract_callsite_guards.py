"""Freeze legacy validator callers and the one byte-preserving state bypass."""
import ast
import collections
import json
from pathlib import Path

import pytest

from tests.source_cache import SKILL_ROOT, python_files, source_tree

BASELINE = Path(__file__).with_name('legacy_validation_callers.json')
LEGACY = {'validate_against_schema', 'validate_json_output', 'validate_state_file'}


def calls(tree, wanted):
    """Resolve imported function/module aliases before identifying call sites."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = (node.module or '') + '.' + alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
    found = collections.Counter()
    def walk(node, scope='<module>'):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node.name
        if isinstance(node, ast.Call):
            spelling = ast.unparse(node.func)
            head, *tail = spelling.split('.')
            resolved = '.'.join([aliases.get(head, head), *tail])
            name = resolved.rsplit('.', 1)[-1]
            if name in wanted:
                found[f'{scope}:{name}'] += 1
        for child in ast.iter_child_nodes(node):
            walk(child, scope)
    walk(tree)
    return found


def runtime_files():
    return [p for p in python_files() if not any(x in p.relative_to(SKILL_ROOT).parts for x in ('tests', '.venv', '__pycache__'))]


def legacy_callers():
    return {str(path.relative_to(SKILL_ROOT)): dict(found)
            for path in runtime_files() if (found := calls(source_tree(path), LEGACY))}


def test_no_new_permissive_validation_callers():
    old = json.loads(BASELINE.read_text())
    for path, sites in legacy_callers().items():
        for site, count in sites.items():
            assert count <= old.get(path, {}).get(site, 0), f'{path}:{site}: use validate_document or state_contract.validate_publication; legacy validation deliberately omits assertions'


def state_byte_calls(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = ((node.module or '') + '.' + alias.name).lstrip('.')
        elif isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            head, *tail = ast.unparse(node.value).split(".")
            resolved = ".".join([aliases.get(head, head), *tail])
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = resolved
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            head, *tail = ast.unparse(node.func).split('.')
            resolved = '.'.join([aliases.get(head, head), *tail])
            if resolved.endswith('state_file.write_bytes'):
                found.append(node.lineno)
    return found


@pytest.mark.parametrize('source', [
    'from utils.state_file import write_bytes as raw; raw(p, b)',
    'from utils import state_file as sf; sf.write_bytes(p, b)',
    'from . import state_file as sf; sf.write_bytes(p, b)',
    'import utils.state_file as sf; sf.write_bytes(p, b)',
])
def test_state_byte_aliases_cannot_bypass_publication(source):
    assert state_byte_calls(ast.parse(source))


def test_only_migration_and_checked_publication_write_state_bytes():
    allowed = {'utils/state_file.py': {'write_document:write_bytes': 1},
               'utils/state_manager.py': {'_migrate_from_old_location:write_bytes': 1}}
    actual = {}
    for path in runtime_files():
        # Byte writers on other kinds of artifacts are unrelated to state.
        if path.name not in ('state_file.py', 'state_manager.py'):
            assert not state_byte_calls(source_tree(path)), f'{path}: state byte writes bypass the publication contract'
            continue
        found = calls(source_tree(path), {'write_bytes'})
        if found:
            actual[str(path.relative_to(SKILL_ROOT))] = dict(found)
    assert actual == allowed, 'Only the exact-byte migration may bypass state_contract; route new writers through state_file.write_document/update'


def test_aliases_cannot_hide_a_new_legacy_caller():
    tree = ast.parse('from utils.schema_validator import validate_state_file as old\ndef writer():\n old({})\n')
    assert calls(tree, LEGACY) == {'writer:validate_state_file': 1}


PROSE_MARKS = {'ACCEPTED_REASON_PREFIX', 'ACCEPTED_WITH_FINDINGS_MARK', 'ANSWERED_SKIP_PREFIX',
               'USER_DECLINED_REASON', 'BLOCKED_BY_CHECK_PREFIX', 'NATIVE_REFUSED_PREFIX',
               'HALF_APPLIED_PREFIX', 'UNLANDED_REASON', 'OUTSIDE_REFUSAL_WORDS',
               'COMPLETED_MANUAL_REASON', 'MANUAL_DECLINED_TAIL', 'REFUSED_BEFORE_DISPATCH_REASON'}
PROSE_WORDS = ('accepted —', 'refused before dispatch', 'half-applied:', 'said applied, no file changed', 'not run — upstream check', 'skipped by user during pause-and-ask',
               'skipped — you answered --human-task', 'skipped — depends on skipped task',
               'answered --human-task <id>=done')


def prose_parsers(tree):
    marks = set(PROSE_MARKS)
    def marked(node):
        return any(isinstance(n, ast.Name) and n.id.lstrip('_') in marks or
                   isinstance(n, ast.Attribute) and n.attr in PROSE_MARKS or
                   isinstance(n, ast.Constant) and isinstance(n.value, str) and any(word in n.value for word in PROSE_WORDS)
                   for n in ast.walk(node))
    # Local aliases must not hide a known decision prefix from the predicate.
    for _ in range(len(list(ast.walk(tree)))):
        old = set(marks)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, (ast.Name, ast.Attribute, ast.Constant)) and marked(node.value):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                marks.update(target.id.lstrip('_') for target in targets if isinstance(target, ast.Name))
        if marks == old:
            break
    return [node.lineno for node in ast.walk(tree)
            if (isinstance(node, ast.Compare) or isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ('startswith', 'endswith', 'match', 'search', 'find', 'split'))
            and marked(node)]


def test_legacy_decoding_callers_are_only_bounded_compatibility_adapters():
    allowed = {
        'utils/state_manager.py': {'update_task_status_in_state:legacy': 2},
        'utils/task_ledger.py': {'is_declined_reason:legacy': 1},
    }
    for path in runtime_files():
        if path.name == 'task_decisions.py':
            continue
        for site, count in calls(source_tree(path), {'legacy'}).items():
            assert count <= allowed.get(str(path.relative_to(SKILL_ROOT)), {}).get(site, 0), (path, site)


def test_decision_prose_is_only_decoded_by_its_owner():
    problems = {str(p.relative_to(SKILL_ROOT)): lines for p in runtime_files()
                if p.name != 'task_decisions.py' and (lines := prose_parsers(source_tree(p)))}
    assert not problems, f'{problems}: use task_decisions.read/from_plan, never interpret task-reason prose here'


def test_prose_guard_detects_planted_parsers():
    assert prose_parsers(ast.parse('accepted = reason.startswith(ACCEPTED_REASON_PREFIX)'))
    assert prose_parsers(ast.parse('accepted = "accepted —" in reason'))


@pytest.mark.parametrize('source', [
    'reason.startswith(_decisions.ACCEPTED_REASON_PREFIX)',
    'prefix = ACCEPTED_REASON_PREFIX\nreason.startswith(prefix)',
    'reason.find(ACCEPTED_REASON_PREFIX)',
    'reason.split(ACCEPTED_REASON_PREFIX)',
    'reason.endswith(MANUAL_DECLINED_TAIL)',
    'reason == COMPLETED_MANUAL_REASON',
    'reason.startswith(REFUSED_BEFORE_DISPATCH_REASON)',
    'reason == "skipped by user during pause-and-ask"',
    'reason.startswith("skipped — you answered --human-task ")',
])
def test_review_prose_bypasses_are_detected(source):
    assert prose_parsers(ast.parse(source))


def test_assigned_raw_writer_is_detected():
    assert state_byte_calls(ast.parse('from utils import state_file as sf\nraw = sf.write_bytes\nraw(p,b)')) == [3]
