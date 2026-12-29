"""Check the selected modules, real review wiring, and negative fixtures."""
import ast
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SKILL = ROOT / 'skills/multi-llm'
CONFIG = SKILL / 'mypy.ini'


def run(*args):
    return subprocess.run([sys.executable, '-m', 'mypy', '--config-file', str(CONFIG), *map(str,args)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)


def wiring():
    """Check actual constructor bodies, without checking unrelated legacy bodies.

    Free names bind to the real owner imports; no handwritten surrogate signature.
    Changes to a callback keyword, callable or return type enter the gate directly.
    """
    parts = ['from __future__ import annotations']
    for module, owner, names in [
        ('utils.review_orchestrator_base', 'BaseReviewLane', {'base_slot_steps', 'fanout_steps'}),
        ('code_review_orchestrator', 'CodeLane', {'code_slot_steps', 'fanout_steps'}),
    ]:
        tree = ast.parse((SKILL / (module.replace('.', '/') + '.py')).read_text())
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        functions += [n for cls in tree.body if isinstance(cls, ast.ClassDef) and cls.name == owner
                      for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        for i, node in enumerate(functions):
            # This is a fresh AST, never a shared source_cache tree.
            globals_ = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            locals_ = {a.arg for a in node.args.args}
            locals_ |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            local_imports = {a.asname or a.name for n in ast.walk(node) if isinstance(n, ast.ImportFrom) for a in n.names}
            for n in ast.walk(node):
                if isinstance(n, ast.ImportFrom) and n.level:
                    n.module = 'utils.' + (n.module or '')
                    n.level = 0
            free = globals_ - locals_ - local_imports
            parts.append(f'from {module} import ' + ', '.join(sorted(free)))
            if node.args.args and node.args.args[0].arg == 'self':
                node.args.args[0].annotation = ast.Name(id=owner, ctx=ast.Load())
                parts.append(f'from {module} import {owner}')
            node.name = owner.lower() + '_' + node.name
            parts.append(ast.unparse(node))
    return '\n\n'.join(parts) + '\n'


def main():
    checks = [run(), run(SKILL / 'tests/typecheck/positive.py')]
    with tempfile.TemporaryDirectory(prefix='multi-llm-types-') as folder:
        path = Path(folder) / 'review_wiring.py'
        path.write_text(wiring())
        checks.append(run(path))
    for check in checks:
        print(check.stdout + check.stderr, end='')
        if check.returncode:
            return 1
    negative = run(SKILL / 'tests/typecheck/negative.py')
    if negative.returncode != 1 or not all(f'[{code}]' in negative.stdout for code in ('call-arg', 'assignment', 'arg-type')):
        print('Negative type fixtures did not fail as specified:', negative.stdout, negative.stderr)
        return 1
    print('Negative type fixtures rejected: call-arg, assignment, arg-type')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
