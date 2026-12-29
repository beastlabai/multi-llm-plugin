"""Check the selected modules, real review wiring, and negative fixtures."""
import ast
import subprocess
import re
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


def scheduler_wiring(source=None):
    tree = ast.parse(source if source is not None else (SKILL / 'utils/write_batch_scheduler.py').read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func) in ('_write_reports.WriteReports', '_write_verify.VerifyStep')]
    if len(calls) != 2:
        raise ValueError('Expected the two scheduler collaborator constructors')
    return """from utils.write_batch_scheduler import WriteBatchScheduler, _write_reports, _write_verify, _late_callback

def wire(self: WriteBatchScheduler) -> None:
""" + ''.join('    ' + ast.unparse(call) + '\n' for call in calls)


def dispatch_wiring(source=None):
    """Type-check the exact production to_thread call and callback expressions."""
    tree = ast.parse(source if source is not None else (SKILL / 'utils/task_batch.py').read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args
             and ast.unparse(n.args[0]) == '_task_dispatch_contract.dispatch_record']
    if len(calls) != 1:
        raise ValueError('Expected one production dispatch_record call')
    body = ast.unparse(calls[0])
    return """import asyncio
from typing import Optional
from utils import task_dispatch_contract as _task_dispatch_contract, task_types as _task_types
from utils.task_batch import _ProviderBackpressure, _judge_audit_before_attempt, _narrow_on_rate_limited_attempt
from utils.task_outcome import TaskOutcome
async def production_dispatch(task: dict[str, object], phase_dir: str, runner: str,
        anchor: Optional[str], cwd: Optional[str], is_judge: bool, provider_name: str,
        backpressure: _ProviderBackpressure, index: int, narrowing: dict[str, bool]) -> TaskOutcome:
    return await """ + body + '\n'


def main():
    checks = [run(), run(SKILL / 'tests/typecheck/positive.py')]
    with tempfile.TemporaryDirectory(prefix='multi-llm-types-') as folder:
        path = Path(folder) / 'review_wiring.py'
        path.write_text(wiring())
        checks.append(run(path))
        path = Path(folder) / 'dispatch_wiring.py'
        path.write_text(dispatch_wiring())
        checks.append(run(path))
        path = Path(folder) / 'scheduler_wiring.py'
        path.write_text(scheduler_wiring())
        checks.append(run(path))
    for check in checks:
        print(check.stdout + check.stderr, end='')
        if check.returncode:
            return 1
    negative = run(SKILL / 'tests/typecheck/negative.py')
    expected = {(10, 'call-arg'), (11, 'call-arg'), (12, 'assignment'), (13, 'assignment'),
                (16, 'arg-type'), (18, 'call-arg'), (20, 'call-arg'), (21, 'call-arg')}
    actual = {(int(line), code) for line, code in re.findall(r'negative.py:(\d+): error: .*?\[([\w-]+)\]', negative.stdout)}
    if negative.returncode != 1 or actual != expected:
        print('Negative type fixtures differ:', actual, negative.stdout, negative.stderr)
        return 1
    print('Negative type fixtures rejected at each expected line and diagnostic code')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
