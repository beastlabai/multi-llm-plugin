import ts from 'typescript'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { violations } from './check-imports.mjs'

for (const source of ["import x from 'external'", "export * from 'external'", "import('external')", 'import(name)', "createRequire(import.meta.url)('pkg')", "import { createRequire as cr } from 'node:module'; cr(import.meta.url)('pkg')", "import * as m from 'node:module'; m.createRequire(import.meta.url)('pkg')", "import('node:' + name)"]) {
  assert.ok(violations(source).length, `import guard accepted ${source}`)
}
assert.deepEqual(violations("import fs from 'node:fs'; import('node:path')"), [])
const root = path.dirname(fileURLToPath(import.meta.url))
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'opencode-check-'))
try {
  const file = path.join(temp, 'negative.ts')
  fs.writeFileSync(file, `import type { Outcome, CliSurface, SessionContext, Args } from '${path.join(root, 'contracts.js')}';
const badResult: Outcome = { state: 'mistyped', ok: true };
const badArgs: Args = { mode: 'status', plan: '', question: '', extra_flags: 3 };
declare const surface: CliSurface;
surface.dispatcher.route_env.name = 5;
declare const ctx: SessionContext;
ctx.session.get({ sessionId: 'wrong keyword' });
`)
  const program = ts.createProgram([file], { noEmit: true, strict: false, strictNullChecks: true, target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.NodeNext, moduleResolution: ts.ModuleResolutionKind.NodeNext, types: [] })
  const errors = ts.getPreEmitDiagnostics(program).filter(d => d.file?.fileName === file)
  assert.equal(errors.length, 4, ts.formatDiagnosticsWithColorAndContext(errors, { getCurrentDirectory:()=>root, getCanonicalFileName:x=>x, getNewLine:()=> '\n' }))
  assert.deepEqual(errors.map(e => [e.file.getLineAndCharacterOfPosition(e.start).line + 1, e.code]),
    [[2, 2322], [3, 2322], [5, 2322], [7, 2561]])
  console.log('Negative contracts rejected: result, arguments, generated surface, pinned SDK calls; import AST negatives passed')
} finally { fs.rmSync(temp, { recursive: true, force: true }) }
