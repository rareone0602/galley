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
    ssr: { noExternal: ['react-resizable-panels'] },
    optimizeDeps: { noDiscovery: true },
    plugins: [{
      name: 'mock-workbench-controls',
      enforce: 'pre',
      resolveId: (id) => id === 'react-resizable-panels' ? '\0mock-panels' : null,
      load(id) {
        if (id === '\0mock-panels') return `
          import { forwardRef } from 'react'
          export const Panel = forwardRef(({ children }, ref) => children)
          export const PanelGroup = ({ children }) => children
          export const PanelResizeHandle = () => null
        `
        if (id.endsWith('/PdfViewer.tsx')) return 'export default (props) => <mock-viewer {...props} />'
        if (id.endsWith('/Editor.tsx')) return 'export default (props) => <mock-editor {...props} />'
        if (/\/(EvidencePanel|FileTree|GitPanel|MergePane|Outline|PreviewPane)\.tsx$/.test(id))
          return 'export default () => null'
        return null
      },
    }],
  })
  t.after(async () => {
    await vite.close()
    delete globalThis.document
  })
  const pane = await vite.ssrLoadModule('/src/components/PdfPane.tsx')
  const { api } = await vite.ssrLoadModule('/src/api/index.ts')
  return { ...pane, api, loadApp: () => vite.ssrLoadModule('/src/App.tsx') }
}

test('a successful but stale branch or marked-up PDF shows its own revision and warning', async (t) => {
  const { pdfStamp, RevisionStamp } = await loadPane(t)
  const work = built('draft', { source_rev: 'new', stale: true })
  const show = (mode, result = work, building = false) => {
    const shown = result && { mode, status: result, generation: result.generation, branch: mode === 'accepted' ? null : 'draft' }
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
    state: 'done', ok: true, pdf: rev + '.pdf', generation: 'gen-' + rev, source_rev: rev, pdf_rev: rev, stale: false,
    problems: [], error: null, log_tail: null, ...extra,
  }
}

async function mount(t, withApp = false) {
  const { default: PdfPane, api, loadApp } = await loadPane(t)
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
  t.after(() => {
    act(() => tree?.unmount())
    delete globalThis.window
  })
  if (withApp) {
    const { default: App } = await loadApp()
    globalThis.window = { addEventListener() {}, removeEventListener() {} }
    api.config = async () => ({
      paper_repo: '/paper', where: 'local', opens: 'numbers.csv', usage: false,
      main_tex: 'main.tex', builds_pdf: true, latexdiff: true,
    })
    api.branches = async () => [{ branch: 'draft', files: 1 }]
    await act(async () => { tree = create(createElement(App)) })
    await act(async () => {
      tree.root.findByProps({ id: 'dock' }).props.onExpand()
      tree.root.findAllByProps({ role: 'tab' }).find((node) => node.children[0] === 'review').props.onClick()
    })
    await act(async () => {
      tree.root.findByProps({ 'aria-label': 'Branch to review' }).props.onChange({ target: { value: 'draft' } })
    })
  } else {
    await act(async () => { tree = create(pane(0)) })
  }
  return {
    api,
    click: (name) => act(async () => {
      tree.root.findAllByProps({ role: 'radio' }).find((node) => node.children[0] === name).props.onClick()
    }),
    saveEditor: (path) => act(async () => { tree.root.findByType('mock-editor').props.onSaved(path) }),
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

test('the viewer stays pinned to the generation behind its badge across a newer publication', async (t) => {
  const pane = await mount(t)
  await pane.click('marked up')
  const viewer = new URL(pane.viewer().src, document.baseURI)
  assert.equal(viewer.pathname, '/api/build/pdf')
  assert.equal(viewer.searchParams.get('gen'), 'gen-marked')
  assert.equal(viewer.searchParams.get('branch'), 'draft')
  assert.equal(viewer.searchParams.get('review'), 'true')
  // A rebuild can have the same revision and different PDF bytes.
  pane.api.reviewStatus = async () => built('marked', { generation: 'gen-B' })
  await pane.save(1)
  assert.equal(new URL(pane.viewer().src, document.baseURI).href, viewer.href)
  assert.equal(pane.stale(), true)
  pane.api.review = pane.api.reviewStatus
  await pane.click('marked up')
  assert.equal(new URL(pane.viewer().src, document.baseURI).searchParams.get('gen'), 'gen-B')
  assert.equal(pane.stale(), false)
})

test('saving a recorded CSV in App refreshes the displayed marked review', async (t) => {
  const pane = await mount(t, true)
  await pane.click('marked up')
  const checks = []
  pane.api.reviewStatus = async (branch) => {
    checks.push(branch)
    return built('marked', { stale: true, source_rev: 'changed-data' })
  }
  await pane.saveEditor('numbers.csv')
  assert.deepEqual(checks, ['draft'])
  assert.equal(pane.badge(), 'PDF built from marked; source at changed-data')
  assert.equal(pane.stale(), true)
})

test('a delayed successful review cannot certify freshness after a save', async (t) => {
  const pane = await mount(t)
  await pane.click('marked up')
  let finish
  pane.api.review = () => new Promise((resolve) => { finish = resolve })
  pane.api.reviewStatus = async () => built('marked', { stale: true, source_rev: 'edited' })
  await pane.click('marked up')
  await pane.save(1)
  await act(async () => finish(built('predates-save')))
  assert.equal(pane.viewer().review, true)
  assert.equal(pane.stale(), true)
  assert.equal(pane.notices(), 1)
})
