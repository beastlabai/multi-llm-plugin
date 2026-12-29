"""Narrow, non-evaluating guard against assertions that cannot fail."""
import ast
from pathlib import Path

import pytest
from tests.source_cache import source_tree


def truth(node):
    if isinstance(node, (ast.GeneratorExp, ast.Lambda)):
        return True
    if isinstance(node, ast.JoinedStr) and any(
        isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value for part in node.values
    ):
        return True
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        if not any(isinstance(x, ast.Starred) for x in node.elts):
            return bool(node.elts)
    if isinstance(node, ast.Dict) and all(k is not None for k in node.keys):
        return bool(node.keys)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = truth(node.operand)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        values = [truth(x) for x in node.values]
        if isinstance(node.op, ast.Or):
            return True if True in values else (False if all(x is False for x in values) else None)
        return False if False in values else (True if all(x is True for x in values) else None)
    return None


def violations(tree):
    return [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Assert) and truth(n.test) is True]


@pytest.mark.parametrize('text', ['assert x or True', 'assert not False',
    'assert (x for x in xs)', 'assert lambda: False', 'assert f"prefix {value}"',
    'assert [x]', 'assert (x,)', 'assert {"x": y}', 'assert True and (x or 1)'])
def test_rejects_truthy_assertions(text):
    assert violations(ast.parse(text)) == [1]


@pytest.mark.parametrize('text', ['assert x', 'assert x and True', 'assert []',
    'assert [*items]', 'assert {**items}', 's = "assert x or True"',
    'assert x == True', 'assert False'])
def test_keeps_meaningful_assertions_and_fixture_strings(text):
    assert violations(ast.parse(text)) == []


def test_repository_assertions_can_fail():
    root = Path(__file__).parent
    failures = [f'{p}:{line}: assertion is statically truthy'
                for p in root.rglob('*.py')
                if not {'.venv', '__pycache__', 'node_modules'} & set(p.parts)
                for line in violations(source_tree(p))]
    assert not failures, '\n'.join(failures)
