"""Frozen internal compatibility debts; new readers must import the owner."""
import ast
import json
from pathlib import Path

import pytest
from tests.source_cache import source_tree, SKILL_ROOT
from utils import subagent_executor, write_batch_scheduler

FACADES = {'subagent_executor': subagent_executor, 'write_batch_scheduler': write_batch_scheduler}


def reads(tree):
    aliases = {}
    found = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            module = (n.module or '').split('.')[-1]
            if module in FACADES:
                for a in n.names:
                    if a.name in FACADES[module]._MOVED_TO:
                        found.add((module, a.name))
            if n.module in ('utils', None):
                for a in n.names:
                    if a.name in FACADES:
                        aliases[a.asname or a.name] = a.name
        if isinstance(n, ast.Import):
            for a in n.names:
                module = a.name.split('.')[-1]
                if module in FACADES:
                    aliases[a.asname or a.name] = module
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            module = aliases.get(ast.unparse(n.value))
            if module and n.attr in FACADES[module]._MOVED_TO:
                found.add((module, n.attr))
    return found


def edges():
    return {f'{p.relative_to(SKILL_ROOT)}:{facade}:{name}'
            for p in SKILL_ROOT.rglob('*.py')
            if not {'tests', '.venv', '__pycache__'} & set(p.relative_to(SKILL_ROOT).parts)
            for facade, name in reads(source_tree(p))}


def test_no_new_or_stale_facade_consumers():
    baseline = json.loads(Path(__file__).with_name('facade_consumers.json').read_text())
    actual = edges()
    added = actual - baseline.keys()
    removed = baseline.keys() - actual
    suggestions = [f'{edge}: import utils.{FACADES[edge.split(":")[1]]._MOVED_TO[edge.split(":")[2]]} instead' for edge in sorted(added)]
    assert not added and not removed, '\n'.join(suggestions + [f'Remove stale debt: {x}' for x in sorted(removed)])
    assert all(baseline.values())


@pytest.mark.parametrize('source', [
    'from utils.subagent_executor import TaskOutcome as Result',
    'from utils import subagent_executor as ex\nx = ex.TaskOutcome',
    'import utils.subagent_executor\nx = utils.subagent_executor.TaskOutcome',
])
def test_planted_legacy_consumer_is_detected(source):
    assert reads(ast.parse(source)) == {('subagent_executor', 'TaskOutcome')}
