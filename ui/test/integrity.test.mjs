import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createServer } from 'vite'

// Load the actual TS and TSX modules, including the client's relative imports.
globalThis.document = { baseURI: 'http://127.0.0.1/' }
const vite = await createServer({
  configFile: false,
  server: { middlewareMode: true, hmr: false, ws: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
after(() => vite.close())
const { applyOps, diffApi, proposalSeed } = await vite.ssrLoadModule('/src/api/diff.ts')
const { confirmationFor } = await vite.ssrLoadModule('/src/components/EvidencePanel.tsx')
const { plan } = await vite.ssrLoadModule('/src/components/merge/decisions.ts')
const { fingerprintOf } = await vite.ssrLoadModule('/src/components/MergePane.tsx')

/** What Save would write for one file under these answers, through the pane's own plan(). */
const saved = (ops, answers) =>
  plan([{ path: 'main.tex', sha: 'disk', editable: true, ops }], { 'main.tex': answers }, {})
    .map((write) => write.text)

test('a lone uneditable file explains the refusal while a mixed review remains available', async (t) => {
  const files = [{ editable: false, read_only_reason: 'old.bib is read-only. It is not UTF-8.' }]
  t.mock.method(globalThis, 'fetch', async () => Response.json({ files }))
  await assert.rejects(diffApi.diff('other'), /read-only.*UTF-8/)
  files.push({ editable: true })
  assert.deepEqual((await diffApi.diff('other')).files, files)
})

test('accepting prose preserves unapproved reflow, indentation and line endings', () => {
  const ops = [
    { id: 0, type: 'equal', old: 'Same  words.\r\n', new: 'Same words.\n' },
    { id: 1, type: 'change', old: '    code()\r\n', new: '\tcode()\n' },
    { id: 2, type: 'change', old: 'Before.\n', new: 'After.\n' },
  ]
  assert.equal(applyOps(ops, new Set([2])), 'Same  words.\r\n    code()\r\nAfter.\n')
  assert.equal(applyOps(ops, new Set([1, 2]), { 2: 'Mine.' }), 'Same  words.\r\n\tcode()\nMine.')
  assert.equal(applyOps(ops, new Set([0, 1, 2])), ops.map(op => op.new).join(''))
})

test('the save plan preserves the newline after a comment and space before an inserted sentence', () => {
  const note = [
    { id: 0, type: 'equal', old: '% note', new: '% note\n' },
    { id: 1, type: 'change', old: '', new: 'New assertion.' },
  ]
  assert.deepEqual(saved(note, { 1: { kind: 'theirs' } }), ['% note\nNew assertion.'])
  const result = [
    { id: 0, type: 'equal', old: 'Result.', new: 'Result. ' },
    { id: 1, type: 'change', old: '', new: 'Next.' },
  ]
  assert.deepEqual(saved(result, { 1: { kind: 'theirs' } }), ['Result. Next.'])
})

test('Save keeps the proposal separator when editing an inserted sentence', () => {
  for (const [old, context, inserted, text, expected] of [
    ['% note', '% note\n', 'New assertion.', 'Edited assertion.', '% note\nEdited assertion.'],
    ['Result.', 'Result. ', 'Next.', 'Edited.', 'Result. Edited.'],
    ['First  line.\r\nResult. ', 'First line. Result.\r\n', 'Next.', 'Edited.', 'First  line.\r\nResult.\r\nEdited.'],
    ['Result.', 'Result.', '\n\nNext.', 'Edited.', 'Result.\n\nEdited.'],
    ['% note', '% note\r\n', '  Next.', 'Edited.', '% note\r\n  Edited.'],
    ['Result.\n', 'Result.', '\n\n', '\n\n', 'Result.\n\n'],
    ['% note', '% note\n', '\n', '\n', '% note\n\n'],
  ]) {
    const ops = [
      { id: 0, type: 'equal', old, new: context },
      { id: 1, type: 'change', old: '', new: inserted },
    ]
    const rewrite = (text) => saved(ops, { 1: { kind: 'rewrite', text } })
    assert.deepEqual(rewrite(text), [expected])
    assert.equal(applyOps(ops, new Set([1]), { 1: text }), expected)
    assert.deepEqual(rewrite(proposalSeed(ops[1])), saved(ops, { 1: { kind: 'theirs' } }))
  }
})

test('accepting an insertion preserves unrelated equal text and line endings', () => {
  const reflowed = [
    { id: 0, type: 'equal', old: 'One  two\nthree. \t', new: 'One two three.\n\n' },
    { id: 1, type: 'change', old: '', new: 'Four.\n' },
    { id: 2, type: 'equal', old: 'Tail  end.', new: 'Tail end.' },
  ]
  assert.deepEqual(saved(reflowed, { 1: { kind: 'theirs' } }), ['One  two\nthree.\n\nFour.\nTail  end.'])
  const crlf = [
    { id: 0, type: 'equal', old: 'First.\r\nSecond.', new: 'First.\nSecond.\r\n' },
    { id: 1, type: 'change', old: '', new: 'Added.\r\n' },
  ]
  assert.deepEqual(saved(crlf, { 1: { kind: 'theirs' } }), ['First.\r\nSecond.\r\nAdded.\r\n'])
})

test('rejecting, clearing or supplying an explicit separator keeps the original context', () => {
  const ops = [
    { id: 0, type: 'equal', old: 'A  b.', new: 'A b.\n' },
    { id: 1, type: 'change', old: '', new: 'C.' },
  ]
  assert.deepEqual(saved(ops, { 1: { kind: 'keep' } }), [])
  assert.deepEqual(saved(ops, {}), [])
  for (const text of [' Mine.', '\tMine.', '\nMine.', '\r\nMine.', '\n\n']) {
    assert.deepEqual(saved(ops, { 1: { kind: 'rewrite', text } }), ['A  b.' + text])
  }
  assert.deepEqual(saved(ops, { 1: { kind: 'rewrite', text: '' } }), [])
  assert.equal(applyOps(ops, new Set([1]), { 1: '' }), 'A  b.')
  assert.equal(applyOps(ops, new Set([1]), { 1: ' Mine.' }), 'A  b. Mine.')
  assert.equal(applyOps(ops, new Set([1]), { 0: 'A  b. ' }), 'A  b. C.')
})

test('the decision cache distinguishes proposal bytes and operation positions even with the same state', () => {
  const at = (ops) => fingerprintOf('state', [{ path: 'main.tex', sha: 'same-sha', editable: true, ops }])
  const ops = [
    { id: 0, type: 'equal', old: 'A.', new: 'A. ' },
    { id: 1, type: 'change', old: '', new: 'B.' },
  ]
  const changed = (i, patch) => ops.map((op, j) => (j === i ? { ...op, ...patch } : op))
  assert.equal(at(ops), at(structuredClone(ops)))
  assert.notEqual(at(ops), at(changed(1, { new: 'C.' })))
  assert.notEqual(at(ops), at(changed(1, { old: 'X.' })))
  assert.notEqual(at(ops), at(changed(1, { id: 2 })))
  assert.notEqual(at(ops), at(changed(0, { type: 'change' })))
  // A delimiter in a path or state must not introduce a second field.
  assert.notEqual(
    fingerprintOf('s|a:b', []),
    fingerprintOf('s', [{ path: 'a', sha: 'b', editable: true, ops: [] }]),
  )
})

test('the confirmation pins every displayed claim and source field', () => {
  const entry = {
    bib_key: 'author', registry: 'manual', resolved_id: 'library-1',
    version_label: 'v1', record_verified: true, record_fingerprint: 'sha256:record',
  }
  const claim = {
    claim_span_id: 'main.tex#L2', claim_text: 'A claim', claim_hash: 'original hash',
    passage_quote: 'A passage', page_or_section: 'p. 1', version_label: 'v1', passage_located: true,
  }
  const displayed = confirmationFor(entry, claim)
  claim.passage_quote = 'A changed passage'
  entry.record_fingerprint = 'sha256:changed'
  assert.deepEqual(displayed, {
    bib_key: 'author', registry: 'manual', resolved_id: 'library-1',
    claim_span_id: 'main.tex#L2', claim_hash: 'original hash',
    passage_quote: 'A passage', page_or_section: 'p. 1', version_label: 'v1',
    record_fingerprint: 'sha256:record',
  })
  assert.equal(confirmationFor({ ...entry, version_label: 'v2' }, claim), null)
  assert.equal(confirmationFor({ ...entry, record_fingerprint: null }, claim), null)
  assert.equal(confirmationFor(entry, { ...claim, passage_located: false }), null)
  assert.equal(confirmationFor(entry, { ...claim, claim_text: '' }), null)
})
