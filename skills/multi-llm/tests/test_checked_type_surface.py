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
    def visit(node, scope='<module>'):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = scope + '.' + node.name
        if isinstance(node, ast.Name) and node.id == 'Any':
            counts[scope + ':Any'] += 1
        if isinstance(node, ast.Subscript) and ast.unparse(node.value).endswith('Callable'):
            if any(isinstance(n, ast.Constant) and n.value is Ellipsis for n in ast.walk(node)):
                counts[scope + ':unchecked callback'] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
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
    assert holes(ast.parse('def callback(value: Any):\n pass')) == {'<module>.callback:Any': 1}
