import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

test('a successful but stale branch or marked-up PDF shows its own revision and warning', async (t) => {
  globalThis.document = { baseURI: 'http://localhost/' }
  const vite = await createServer({
    configFile: false,
    server: { middlewareMode: true, hmr: false, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
    plugins: [{
      name: 'omit-pdf-canvas',
      load: (id) => id.endsWith('/PdfViewer.tsx') ? 'export default () => null' : null,
    }],
  })
  t.after(async () => {
    await vite.close()
    delete globalThis.document
  })
  const { pdfStamp, RevisionStamp } = await vite.ssrLoadModule('/src/components/PdfPane.tsx')
  const accepted = { kind: 'ok', status: { pdf_rev: 'accepted', stale: false } }
  const work = { state: 'done', ok: true, pdf_rev: 'draft', source_rev: 'new', stale: true }
  const show = (mode, result = work, building = false) =>
    renderToStaticMarkup(createElement(RevisionStamp, pdfStamp(mode, accepted, result, building)))
  for (const mode of ['branch', 'review']) {
    assert.match(show(mode), /stale pdf/)
    assert.match(show(mode), /pdf @ draft/)
    assert.doesNotMatch(show(mode, work, true), /stale pdf/)
    assert.doesNotMatch(show(mode, { ...work, stale: false }), /stale pdf/)
    assert.equal(show(mode, null), '')
  }
  assert.doesNotMatch(show('accepted'), /stale pdf/)
  assert.match(show('accepted'), /pdf @ accepted/)
})
