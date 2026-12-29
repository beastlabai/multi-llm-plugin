"""Scoped typing must not accumulate new escape hatches as consumers evolve."""
import ast
import collections
import configparser
import json
from pathlib import Path
import re

from tests.source_cache import source_tree

ROOT = Path(__file__).resolve().parents[3]
BASELINE = Path(__file__).with_name('typed_hole_baseline.json')


def checked_files():
    config = configparser.ConfigParser()
    config.read(ROOT / 'skills/multi-llm/mypy.ini')
    return [ROOT / name for name in config['mypy']['files'].split(',')]


def holes(tree):
    counts = collections.Counter()
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                aliases[name.asname or name.name] = name.name
        elif isinstance(node, ast.ImportFrom):
            for name in node.names:
                aliases[name.asname or name.name] = (node.module or '') + '.' + name.name
    def resolved(node):
        head, *tail = ast.unparse(node).split('.')
        return '.'.join([aliases.get(head, head), *tail])
    def visit(node, scope='<module>', parent=None, type_context=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = scope + '.' + node.name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            args += [arg for arg in (node.args.vararg, node.args.kwarg) if arg]
            if node.returns is None or any(arg.annotation is None and arg.arg not in ('self', 'cls') for arg in args):
                counts[scope + ':untyped definition'] += 1
        if isinstance(node, (ast.Name, ast.Attribute)):
            name = resolved(node)
            if name in ('typing.Any', 'Any'):
                counts[scope + ':Any'] += 1
            if name in ('typing.Callable', 'collections.abc.Callable', 'Callable'):
                parameterized = isinstance(parent, ast.Subscript) and parent.value is node
                if not parameterized:
                    counts[scope + ':unchecked callback'] += 1
        if isinstance(node, ast.Subscript) and resolved(node.value) in ('typing.Callable', 'collections.abc.Callable', 'Callable'):
            if any(isinstance(n, ast.Constant) and n.value is Ellipsis for n in ast.walk(node)):
                counts[scope + ':unchecked callback'] += 1
        # Forward references may occur inside containers, not just at the root.
        type_context = type_context or (
            isinstance(parent, ast.arg) and parent.annotation is node
            or isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.returns is node
            or isinstance(parent, ast.AnnAssign) and parent.annotation is node
            or isinstance(parent, ast.Call) and resolved(parent.func) in ('typing.cast', 'cast') and parent.args[0] is node
        )
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and type_context:
            try:
                visit(ast.parse(node.value, mode='eval').body, scope)
            except SyntaxError:
                pass
        for child in ast.iter_child_nodes(node):
            visit(child, scope, node, type_context)
    visit(tree)
    return dict(counts)


def test_checked_surface_cannot_add_any_or_unchecked_callbacks():
    allowed = json.loads(BASELINE.read_text())
    for path in checked_files():
        rel = str(path.relative_to(ROOT))
        for site, count in holes(source_tree(path)).items():
            assert count <= allowed.get(rel, {}).get(site, 0), f'{rel}:{site}: add a concrete type/protocol, not a new Any or Callable[..., ...]'
        assert not re.search(r'#\s*type:\s*ignore(?!\[)', path.read_text()), f'{rel}: broad type ignore hides wiring errors'


def test_negative_example_is_a_new_hole():
    assert holes(ast.parse('def callback(value: Any):\n pass')) == {'<module>.callback:Any': 1, '<module>.callback:untyped definition': 1}


import pytest

@pytest.mark.parametrize('source', [
    'import typing as t\nx: t.Any', 'from typing import Any as A\nx: A',
    'x: "Any"', 'x: list["Any"]', 'x: dict[str, list["Any"]]', 'cast("Any", value)', 'from typing import Callable as C\nx: C',
    'import typing as t\nx: t.Callable[..., int]', 'def f(x): pass',
])
def test_alias_string_and_untyped_holes_are_detected(source):
    assert holes(ast.parse(source))
