import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createServer } from 'vite'

// Load the actual TS and TSX modules, including the client's relative imports.
globalThis.document = { baseURI: 'http://127.0.0.1/' }
const vite = await createServer({
  configFile: false,
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
after(() => vite.close())
const { applyOps, diffApi } = await vite.ssrLoadModule('/src/api/diff.ts')
const { confirmationFor } = await vite.ssrLoadModule('/src/components/EvidencePanel.tsx')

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

test('the confirmation pins every displayed claim and source field', () => {
  const entry = {
    bib_key: 'author', registry: 'manual', resolved_id: 'library-1',
    version_label: 'v1', record_verified: true,
  }
  const claim = {
    claim_span_id: 'main.tex#L2', claim_text: 'A claim', claim_hash: 'original hash',
    passage_quote: 'A passage', page_or_section: 'p. 1', version_label: 'v1', passage_located: true,
  }
  const displayed = confirmationFor(entry, claim)
  claim.passage_quote = 'A changed passage'
  assert.deepEqual(displayed, {
    bib_key: 'author', registry: 'manual', resolved_id: 'library-1',
    claim_span_id: 'main.tex#L2', claim_hash: 'original hash',
    passage_quote: 'A passage', page_or_section: 'p. 1', version_label: 'v1',
  })
  assert.equal(confirmationFor({ ...entry, version_label: 'v2' }, claim), null)
  assert.equal(confirmationFor(entry, { ...claim, passage_located: false }), null)
  assert.equal(confirmationFor(entry, { ...claim, claim_text: '' }), null)
})
