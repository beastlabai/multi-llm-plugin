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
                    if a.name == "*":
                        found.update((module, name) for name in FACADES[module]._MOVED_TO)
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
    dynamic = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in ("import_module", "__import__") and n.args:
            arg = n.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.split(".")[-1] in FACADES:
                dynamic[id(n)] = arg.value.split(".")[-1]
        if isinstance(n, ast.Assign) and id(n.value) in dynamic:
            for target in n.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = dynamic[id(n.value)]
    # ast.walk visits assignments before their values; resolve them in a second pass.
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and id(n.value) in dynamic:
            for target in n.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = dynamic[id(n.value)]
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr" and len(n.args) >= 2:
            module = aliases.get(ast.unparse(n.args[0])) or dynamic.get(id(n.args[0]))
            attr = n.args[1]
            if module and isinstance(attr, ast.Constant) and attr.value in FACADES[module]._MOVED_TO:
                found.add((module, attr.value))
        if isinstance(n, ast.Attribute):
            module = aliases.get(ast.unparse(n.value)) or dynamic.get(id(n.value))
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


@pytest.mark.parametrize('source', [
    'from utils.subagent_executor import *',
    'import importlib\nx = importlib.import_module("utils.subagent_executor").TaskOutcome',
    'from importlib import import_module\nex = import_module("utils.subagent_executor")\nx = ex.TaskOutcome',
    'from utils import subagent_executor as ex\nx = getattr(ex, "TaskOutcome")',
])
def test_review_facade_bypasses_are_detected(source):
    assert ('subagent_executor', 'TaskOutcome') in reads(ast.parse(source))
