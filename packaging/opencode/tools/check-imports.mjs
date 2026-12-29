/** Runtime imports must resolve using Node builtins alone. */
import fs from 'node:fs'
import { builtinModules } from 'node:module'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const builtins = new Set(builtinModules.map(name => name.replace(/^node:/, '')))
export function violations(source, file = 'index.mjs') {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS)
  const errors = []
  const check = node => {
    const value = node && ts.isStringLiteralLike(node) ? node.text : null
    if (!value || !value.startsWith('node:') || !builtins.has(value.slice(5))) {
      const pos = tree.getLineAndCharacterOfPosition(node?.getStart(tree) || 0)
      errors.push(`${file}:${pos.line + 1}: runtime import must be a literal node: builtin`)
    }
  }
  const walk = node => {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node) && node.moduleSpecifier) check(node.moduleSpecifier)
    if (ts.isCallExpression(node) && node.expression.kind === ts.SyntaxKind.ImportKeyword) check(node.arguments[0])
    // No CommonJS loader is needed by this ESM runtime; forbid its construction,
    // including aliases and immediate createRequire(...)(...) calls.
    if (ts.isImportSpecifier(node) && (node.propertyName || node.name).text === 'createRequire' ||
        ts.isPropertyAccessExpression(node) && node.name.text === 'createRequire' ||
        ts.isIdentifier(node) && (node.text === 'require' || node.text === 'createRequire') ||
        ts.isElementAccessExpression(node) && ts.isStringLiteralLike(node.argumentExpression) && node.argumentExpression.text === 'createRequire') check(undefined)
    ts.forEachChild(node, walk)
  }
  walk(tree)
  return errors
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const files = process.argv.slice(2)
  if (!files.length) files.push('src/index.mjs')
  const errors = files.flatMap(file => violations(fs.readFileSync(file, 'utf8'), file))
  if (errors.length) { console.error(errors.join('\n')); process.exitCode = 1 }
}
