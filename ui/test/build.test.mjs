import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { act, create } from 'react-test-renderer'
import { createServer } from 'vite'

async function loadPane(t) {
  globalThis.document = { baseURI: 'http://localhost/' }
  const vite = await createServer({
    configFile: false,
    server: { middlewareMode: true, hmr: false, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
    plugins: [{
      name: 'omit-pdf-canvas',
      load: (id) => id.endsWith('/PdfViewer.tsx') ? 'export default (props) => <mock-viewer {...props} />' : null,
    }],
  })
  t.after(async () => {
    await vite.close()
    delete globalThis.document
  })
  const pane = await vite.ssrLoadModule('/src/components/PdfPane.tsx')
  const { api } = await vite.ssrLoadModule('/src/api/index.ts')
  return { ...pane, api }
}

test('a successful but stale branch or marked-up PDF shows its own revision and warning', async (t) => {
  const { pdfStamp, RevisionStamp } = await loadPane(t)
  const work = built('draft', { source_rev: 'new', stale: true })
  const show = (mode, result = work, building = false) => {
    const shown = result && { mode, status: result, stamp: 1, branch: mode === 'accepted' ? null : 'draft' }
    return renderToStaticMarkup(createElement(RevisionStamp, pdfStamp(shown, { kind: 'loading' }, building)))
  }
  for (const mode of ['branch', 'review']) {
    assert.match(show(mode), /stale pdf/)
    assert.match(show(mode), /pdf @ draft/)
    assert.doesNotMatch(show(mode, work, true), /stale pdf/)
    assert.doesNotMatch(show(mode, { ...work, stale: false }), /stale pdf/)
    assert.equal(show(mode, null), '')
  }
  assert.doesNotMatch(show('accepted', built('accepted')), /stale pdf/)
  assert.match(show('accepted', built('accepted')), /pdf @ accepted/)
})

function built(rev, extra = {}) {
  return {
    state: 'done', ok: true, pdf: rev + '.pdf', source_rev: rev, pdf_rev: rev, stale: false,
    problems: [], error: null, log_tail: null, ...extra,
  }
}

async function mount(t) {
  const { default: PdfPane, api } = await loadPane(t)
  const accepted = built('accepted')
  api.buildStatus = async () => accepted
  api.compile = async (branch) => branch
    ? built('retained-draft', { ok: false, source_rev: 'broken-draft', stale: true })
    : accepted
  api.review = async () => built('marked')
  const pane = (savedAt) => createElement(PdfPane, {
    branch: 'draft', mainTex: 'main.tex', buildsPdf: true, latexdiffAvailable: true, savedAt,
    onStatus: () => {}, onJump: () => {}, onCollapse: () => {}, onOpenEvidence: () => {},
  })
  let tree
  await act(async () => { tree = create(pane(0)) })
  t.after(() => act(() => tree.unmount()))
  return {
    api,
    click: (name) => act(async () => {
      await tree.root.findAllByProps({ role: 'radio' }).find((node) => node.children[0] === name).props.onClick()
    }),
    save: (n) => act(async () => { tree.update(pane(n)) }),
    viewer: () => tree.root.findByType('mock-viewer').props,
    badge: () => tree.root.findByProps({ className: 'rev-badge' }).props.title,
    stale: () => tree.root.findAllByProps({ className: 'stale-stamp' }).length > 0,
    notices: () => tree.root.findAllByProps({ className: 'notice stale-notice' }).length,
  }
}

test('a failed draft retaining a PDF leaves the accepted viewer and revision together', async (t) => {
  const pane = await mount(t)
  const accepted = pane.viewer().src
  assert.equal(pane.viewer().branch, null)
  await pane.click('draft')
  assert.equal(pane.viewer().src, accepted)
  assert.equal(pane.badge(), 'PDF built from accepted; source at accepted')
  assert.equal(pane.stale(), false)
  assert.equal(pane.notices(), 0)
})

test('an accepted save refreshes the displayed marked review without replacing the PDF', async (t) => {
  const pane = await mount(t)
  await pane.click('marked up')
  const marked = pane.viewer().src
  assert.equal(pane.viewer().review, true)
  assert.equal(pane.stale(), false)
  const checks = []
  pane.api.reviewStatus = async (branch) => {
    checks.push(branch)
    return built('marked', { stale: true, source_rev: 'edited' })
  }
  await pane.save(1)
  assert.deepEqual(checks, ['draft'])
  assert.equal(pane.viewer().src, marked)
  assert.equal(pane.badge(), 'PDF built from marked; source at edited')
  assert.equal(pane.stale(), true)
  assert.equal(pane.notices(), 1)
})

test('a later build in the same slot cannot relabel the open review', async (t) => {
  const pane = await mount(t)
  await pane.click('marked up')
  const marked = pane.viewer().src
  await pane.click('draft')
  pane.api.reviewStatus = async () => built('another-review')
  await pane.save(1)
  assert.equal(pane.viewer().src, marked)
  assert.equal(pane.badge(), 'PDF built from marked; source at another-review')
  assert.equal(pane.stale(), true)
})

test('a slow status response cannot clear the stale warning from a later save', async (t) => {
  const pane = await mount(t)
  await pane.click('marked up')
  let finish
  pane.api.reviewStatus = () => new Promise((resolve) => { finish = resolve })
  await pane.save(1)
  assert.equal(pane.stale(), true)
  pane.api.reviewStatus = async () => built('marked', { stale: true, source_rev: 'latest' })
  await pane.save(2)
  await act(async () => finish(built('marked')))
  assert.equal(pane.badge(), 'PDF built from marked; source at latest')
  assert.equal(pane.stale(), true)
})
