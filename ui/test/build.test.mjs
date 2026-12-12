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
    ssr: { noExternal: ['react-resizable-panels', 'pdfjs-dist'] },
    optimizeDeps: { noDiscovery: true },
    plugins: [{
      name: 'mock-workbench-controls',
      enforce: 'pre',
      resolveId(id) {
        if (id === 'react-resizable-panels') return '\0mock-panels'
        if (id === 'pdfjs-dist') return '\0mock-pdfjs'
        if (id.startsWith('pdfjs-dist/build/pdf.worker')) return '\0mock-worker'
      },
      load(id) {
        if (id === '\0mock-panels') return `
          import { forwardRef } from 'react'
          export const Panel = forwardRef(({ children }, ref) => children)
          export const PanelGroup = ({ children }) => children
          export const PanelResizeHandle = () => null
        `
        if (id === '\0mock-worker') return "export default 'mock-worker'"
        if (id === '\0mock-pdfjs') return `
          export const GlobalWorkerOptions = {}
          export const loader = {}
          export const getDocument = ({ url }) => ({ promise: loader.load(url), destroy() {} })
        `
        if (id.endsWith('/Editor.tsx')) return 'export default (props) => <mock-editor {...props} />'
        if (/\/(EvidencePanel|GitPanel|MergePane|Outline|PreviewPane)\.tsx$/.test(id))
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
  const { default: PdfViewer } = await vite.ssrLoadModule('/src/components/PdfViewer.tsx')
  const { loader } = await vite.ssrLoadModule('pdfjs-dist')
  const { api } = await vite.ssrLoadModule('/src/api/index.ts')
  return { ...pane, PdfViewer, loader, api, loadApp: () => vite.ssrLoadModule('/src/App.tsx') }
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
  const { default: PdfPane, PdfViewer, loader, api, loadApp } = await loadPane(t)
  const painted = []
  const pdf = (gen, failPage = 0) => ({
    numPages: 2,
    async getPage(number) {
      if (number === failPage) throw new Error('page unavailable')
      return {
        getViewport: () => ({ width: 100, height: 100 }),
        render() {
          painted.push([gen, number])
          return { promise: Promise.resolve(), cancel() {} }
        },
      }
    },
  })
  loader.load = async (url) => pdf(new URL(url, document.baseURI).searchParams.get('gen'))
  const options = { createNodeMock: ({ type }) => type === 'canvas' ? { getContext: () => ({}) } : null }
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
    delete globalThis.requestAnimationFrame
  })
  const App = withApp && (await loadApp()).default
  globalThis.window = { addEventListener() {}, removeEventListener() {}, setInterval() {}, clearInterval() {} }
  globalThis.requestAnimationFrame = (fn) => fn()
  if (withApp) {
    api.tree = async () => ({ root: '/paper', tree: [{ name: 'numbers.csv', path: 'numbers.csv', type: 'text' }] })
    api.config = async () => ({
      paper_repo: '/paper', where: 'local', opens: 'numbers.csv', usage: false,
      main_tex: 'main.tex', builds_pdf: true, latexdiff: true,
    })
    api.branches = async () => [{ branch: 'draft', files: 1 }]
    await act(async () => { tree = create(createElement(App), options) })
    await act(async () => {
      tree.root.findByProps({ id: 'dock' }).props.onExpand()
      tree.root.findAllByProps({ role: 'tab' }).find((node) => node.children[0] === 'review').props.onClick()
    })
    await act(async () => {
      tree.root.findByProps({ 'aria-label': 'Branch to review' }).props.onChange({ target: { value: 'draft' } })
    })
  } else {
    await act(async () => { tree = create(pane(0), options) })
  }
  return {
    api,
    root: tree.root, loader, pdf, painted,
    click: (name) => act(async () => {
      tree.root.findAllByProps({ role: 'radio' }).find((node) => node.children[0] === name).props.onClick()
    }),
    saveEditor: (path) => act(async () => { tree.root.findByType('mock-editor').props.onSaved(path) }),
    save: (n) => act(async () => { tree.update(pane(n)) }),
    viewer: () => tree.root.findByType(PdfViewer).props,
    badge: () => tree.root.findByProps({ className: 'rev-badge' }).props.title,
    stale: () => tree.root.findAllByProps({ className: 'stale-stamp' }).length > 0,
    notices: () => tree.root.findAllByProps({ className: 'notice stale-notice' }).length,
  }
}

test('a delayed review cannot leave the accepted canvases under the review badge', async (t) => {
  const pane = await mount(t)
  assert.deepEqual(pane.painted, [['gen-accepted', 1], ['gen-accepted', 2]])
  assert.equal(pane.root.findAllByType('canvas').length, 2)
  let finish
  pane.loader.load = () => new Promise((resolve) => { finish = resolve })
  await pane.click('marked up')
  assert.equal(pane.badge(), 'PDF built from marked; source at marked')
  assert.equal(pane.stale(), false)
  assert.equal(pane.root.findAllByType('canvas').length, 0)
  await act(async () => finish(pane.pdf('gen-marked')))
  assert.deepEqual(pane.painted.slice(-2), [['gen-marked', 1], ['gen-marked', 2]])
  assert.equal(pane.root.findAllByType('canvas').length, 2)
})

test('failure to load review page two clears the viewer and identifies the failed page', async (t) => {
  const pane = await mount(t)
  assert.equal(pane.root.findAllByType('canvas').length, 2)
  pane.loader.load = async () => pane.pdf('gen-marked', 2)
  await pane.click('marked up')
  assert.deepEqual(pane.painted.at(-1), ['gen-marked', 1])
  assert.equal(pane.root.findAllByType('canvas').length, 0)
  assert.match(pane.root.findByProps({ role: 'alert' }).children.join(''), /page 2.*page unavailable/i)
})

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
  let finish
  pane.loader.load = () => new Promise((resolve) => { finish = resolve })
  await pane.click('marked up')
  assert.equal(new URL(pane.viewer().src, document.baseURI).searchParams.get('gen'), 'gen-B')
  assert.equal(pane.stale(), false)
  assert.equal(pane.root.findAllByType('canvas').length, 0)
  await act(async () => finish(pane.pdf('gen-B')))
  assert.deepEqual(pane.painted.slice(-2), [['gen-B', 1], ['gen-B', 2]])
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

test('replacing a recorded CSV through Files refreshes the displayed marked review', async (t) => {
  const pane = await mount(t, true)
  await pane.click('marked up')
  assert.equal(pane.stale(), false)
  const checks = []
  const uploads = []
  const csv = { name: 'numbers.csv' }
  pane.api.uploadFile = async (...args) => { uploads.push(args) }
  pane.api.reviewStatus = async (branch) => {
    checks.push(branch)
    return built('marked', { stale: true, source_rev: 'changed-data' })
  }
  await act(async () => {
    pane.root.findByProps({ type: 'file' }).props.onChange({ target: { files: [csv] } })
  })
  assert.deepEqual(uploads, [])
  assert.deepEqual(checks, [])
  await act(async () => {
    pane.root.findAllByType('button').find((button) => button.children[0] === 'replace').props.onClick()
  })
  assert.deepEqual(uploads, [['', csv, true]])
  assert.deepEqual(checks, ['draft'])
  assert.equal(pane.badge(), 'PDF built from marked; source at changed-data')
  assert.equal(pane.stale(), true)
})

test('Files refreshes a review only after successful creates, moves and deletions', async (t) => {
  const pane = await mount(t, true)
  await pane.click('marked up')
  let checks = 0
  pane.api.reviewStatus = async () => { checks++; return built('marked') }
  const button = (label) => pane.root.findAllByType('button').find((b) => b.children[0] === label)
  const press = (label) => act(async () => { button(label).props.onClick() })
  const key = (key) => act(async () => {
    pane.root.findByProps({ role: 'tree' }).props.onKeyDown({ key, preventDefault() {} })
  })
  const type = (value) => act(async () => {
    pane.root.findByProps({ className: 'tree-ask' }).findByType('input').props.onChange({ target: { value } })
  })

  pane.api.createFolder = async () => { throw new Error('already exists') }
  await press('folder')
  await type('data')
  await press('create')
  assert.equal(checks, 0)
  pane.api.createFolder = async () => ({ path: 'data' })
  await press('folder')
  await type('data')
  await press('create')
  assert.equal(checks, 1)
  pane.api.renameFile = async (was, path) => ({ was, path })
  await key('ArrowDown')
  await key('F2')
  await type('data/renamed.csv')
  await press('rename')
  assert.equal(checks, 2)
  pane.api.deleteFile = async (path) => ({ path })
  await key('ArrowDown')
  await key('Delete')
  await press('delete')
  assert.equal(checks, 3)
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
