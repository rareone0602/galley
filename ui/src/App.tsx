import { Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react'
import { type ImperativePanelHandle, Panel, PanelGroup, PanelResizeHandle } from 'react-resizable-panels'
import { Unreachable, api, connection, type Branch, type BuildStatus, type Config, type SourceLocation } from './api'
import { RepoContext } from './components/discord'
import Editor from './components/Editor'
import EvidencePanel from './components/EvidencePanel'
import FileTree from './components/FileTree'
import GitPanel from './components/GitPanel'
import MergePane from './components/MergePane'
import Outline from './components/Outline'
import PdfPane from './components/PdfPane'
import PreviewPane from './components/PreviewPane'
import { previewKind } from './components/preview/kinds'
import { configure, record } from './usage'

// Loaded when first opened: the terminal emulator is a third of a megabyte
// that an afternoon spent writing never needs.
const TerminalDock = lazy(() => import('./components/TerminalDock'))

/** What the left drawer shows. */
type Drawer = 'outline' | 'files' | 'evidence'

/** What the bottom dock shows: your shells, a branch under review, or git. */
type DockTab = 'terminal' | 'review' | 'git'

/** Whether writing this file could change the printed page. */
const BUILT_FROM = /\.(tex|sty|cls|bib|bst|ltx|def|clo|cfg)$/i

function stored<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try {
    const kept = localStorage.getItem(key)
    return allowed.find((a) => a === kept) ?? fallback
  } catch {
    return fallback
  }
}

function keep(key: string, value: string) {
  try {
    localStorage.setItem(key, value)
  } catch {
    /* a private window; the choice is not remembered */
  }
}

/**
 * The paper workbench: the source in the middle with its margin, the printed
 * page on the right, the paper's outline, files and citation evidence on the
 * left, and the repository's tools (shells, branch review, git) in a dock
 * underneath.
 *
 * There is no conversation here. Discussion of the paper happens in Discord;
 * every finding, proposal and build problem can be taken there as a
 * revision-pinned link.
 *
 * What you type is saved as you type, so the PDF and every quick action see
 * the text on your screen.
 */
export default function App() {
  const [config, setConfig] = useState<Config | null>(null)
  const [branches, setBranches] = useState<Branch[]>([])
  const [drawer, setDrawerState] = useState<Drawer>(() =>
    stored('galley.drawer', ['outline', 'files', 'evidence'] as const, 'files'),
  )
  const setDrawer = useCallback((next: Drawer) => {
    setDrawerState(next)
    keep('galley.drawer', next)
    record('tab.show', { tab: next })
  }, [])
  const [drawerOpen, setDrawerOpen] = useState(true)
  const drawerPanel = useRef<ImperativePanelHandle>(null)

  const [dockTab, setDockTab] = useState<DockTab>('terminal')
  const [dockOpen, setDockOpen] = useState(false)
  /* The terminals are mounted when first shown, and after that only put
   * away, so a shell keeps its scrollback. */
  const [shellsMounted, setShellsMounted] = useState(false)
  const dockPanel = useRef<ImperativePanelHandle>(null)
  const [reviewBranch, setReviewBranch] = useState<string | null>(null)

  const [reachable, setReachable] = useState(connection.reachable)
  useEffect(() => connection.subscribe(setReachable), [])

  const [error, setErrorText] = useState<string | null>(null)
  const setError = useCallback((message: string | null, where = 'shell') => {
    setErrorText(message)
    if (message) record('error.shown', { where })
  }, [])
  const [resizing, setResizing] = useState(false)
  const [pdfOpen, setPdfOpen] = useState(true)
  const [buildStatus, setBuildStatus] = useState<BuildStatus | null>(null)

  const [openPath, setOpenPath] = useState<string | null>(null)
  /* What is in the editor this moment, for the preview pane and the outline.
   * The path travels with it, because the text arrives a beat after typing
   * stops, which can be after another file has been opened. */
  const [liveText, setLiveText] = useState<{ path: string; text: string } | null>(null)
  const [previewOffFor, setPreviewOffFor] = useState<string | null>(null)
  /** Files whose text could not be written. */
  const [stuck, setStuck] = useState<Set<string>>(new Set())
  const [saveNow, setSaveNow] = useState(0)
  /* When a file the paper is built from was last written. */
  const [savedAt, setSavedAt] = useState(0)
  const [treeKey, setTreeKey] = useState(0)
  const [fileKey, setFileKey] = useState(0)
  const [jumpTo, setJumpTo] = useState<{ path: string; line: number; nonce: number } | null>(null)
  const [showInPdf, setShowInPdf] = useState<{ path: string; line: number; nonce: number } | null>(null)
  const pdfPanel = useRef<ImperativePanelHandle>(null)

  useEffect(() => {
    api
      .config()
      .then((c) => {
        setConfig(c)
        setOpenPath((p) => p ?? c.opens)
        document.title = `${c.paper_repo.split('/').slice(-1)[0] ?? 'paper'} · ${c.where.split('@').slice(-1)[0] ?? ''}`
        configure(c.usage)
        record('app.open')
      })
      .catch((e) => setError(String(e)))
  }, [setError])

  /* Branches are read only while the review is open: nothing else needs them. */
  const reviewing = dockOpen && dockTab === 'review'
  const reloads = useRef(0)
  const reloadBranches = useCallback(async () => {
    const mine = ++reloads.current
    try {
      const rows = await api.branches()
      if (mine === reloads.current) setBranches(rows)
    } catch (e) {
      if (!(e instanceof Unreachable)) setError(String(e))
    }
  }, [setError])
  useEffect(() => {
    if (!reviewing) return
    void reloadBranches()
    const timer = setInterval(reloadBranches, reachable ? 5000 : 2000)
    return () => clearInterval(timer)
  }, [reviewing, reachable, reloadBranches])
  const picked = reviewBranch ? (branches.find((b) => b.branch === reviewBranch) ?? null) : null

  const preview = previewOffFor !== openPath ? previewKind(openPath) : null
  const noPaper = config !== null && !config.builds_pdf
  useEffect(() => {
    if (!noPaper) return
    const panel = pdfPanel.current
    if (!panel) return
    if (preview) panel.expand()
    else panel.collapse()
  }, [noPaper, preview])

  const showDock = useCallback((tab?: DockTab, show?: boolean) => {
    const panel = dockPanel.current
    if (!panel) return
    if (tab) setDockTab(tab)
    const open = show ?? (tab ? true : panel.isCollapsed())
    if (open) {
      if (tab === 'terminal' || (!tab && panel.isCollapsed())) setShellsMounted(true)
      panel.expand()
      // Never opened before, it has no size to come back to.
      if (panel.getSize() < 20) panel.resize(40)
    } else panel.collapse()
  }, [])

  const toggleDrawer = useCallback(() => {
    const panel = drawerPanel.current
    if (!panel) return
    if (panel.isCollapsed()) panel.expand()
    else panel.collapse()
  }, [])

  const openDrawer = useCallback(
    (tab: Drawer) => {
      setDrawer(tab)
      drawerPanel.current?.expand()
    },
    [setDrawer],
  )

  /* Ctrl+` opens and hides the dock; Ctrl+\ the left drawer. Caught on the
   * way down, before the editor or the terminal has the key. */
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey) return
      if (event.key === '`') {
        event.preventDefault()
        event.stopPropagation()
        showDock()
      } else if (event.key === '\\') {
        event.preventDefault()
        event.stopPropagation()
        toggleDrawer()
      }
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [showDock, toggleDrawer])

  const markStuck = useCallback((path: string, isStuck: boolean) => {
    setStuck((prev) => {
      if (prev.has(path) === isStuck) return prev
      const next = new Set(prev)
      if (isStuck) next.add(path)
      else next.delete(path)
      return next
    })
  }, [])

  /** After a review writes to the paper, the tree and the open file are stale. */
  const refreshFiles = useCallback(() => {
    setTreeKey((k) => k + 1)
    setFileKey((k) => k + 1)
    setLiveText(null)
    setSavedAt(Date.now())
  }, [])

  const takeEditorText = useCallback((path: string, text: string) => {
    setLiveText({ path, text })
  }, [])

  /* Ctrl-S writes the open file now, wherever you are standing, except in
   * the review, which keeps the chord for its own save. */
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.altKey || !(event.ctrlKey || event.metaKey)) return
      if (event.key.toLowerCase() !== 's' || event.defaultPrevented) return
      if (event.target instanceof Element && event.target.closest('.dock-review')) return
      event.preventDefault()
      if (openPath) setSaveNow(Date.now())
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [openPath])

  const builtPdf = config ? config.main_tex.replace(/\.[^./]*$/, '') + '.pdf' : null
  const noteBuilt = useCallback(() => {
    if (openPath === builtPdf) setFileKey((k) => k + 1)
  }, [openPath, builtPdf])

  const noteSaved = useCallback((path: string) => {
    setTreeKey((k) => k + 1)
    if (BUILT_FROM.test(path)) setSavedAt(Date.now())
  }, [])

  const openFile = useCallback((path: string) => setOpenPath(path), [])

  const jumpToSource = useCallback((where: SourceLocation) => {
    setOpenPath(where.path)
    setJumpTo({ path: where.path, line: where.line, nonce: Date.now() })
  }, [])

  const showLineInPdf = useCallback((path: string, line: number) => {
    setShowInPdf({ path, line, nonce: Date.now() })
  }, [])

  function togglePdf() {
    const panel = pdfPanel.current
    if (!panel) return
    if (panel.isCollapsed()) panel.expand()
    else panel.collapse()
  }

  /* What the evidence drawer re-reads on: any new build status. The source
   * revision and the outcome are in it as well as the PDF's revision, because
   * a failed build leaves `pdf_rev` where it was and can still change the
   * ledger; so can a change in which citations are draft-blocking. */
  const evidenceStamp = buildStatus
    ? `${buildStatus.source_rev}|${buildStatus.pdf_rev ?? ''}|${String(buildStatus.ok)}|${String(buildStatus.stale)}|${(buildStatus.problems ?? [])
        .filter((p) => p.kind === 'unverified_ai_bib')
        .map((p) => p.key ?? '')
        .join(',')}`
    : ''

  const repo = config ? (config.paper_repo.split('/').filter(Boolean).slice(-1)[0] ?? 'paper') : 'paper'
  const drawerTabs: { id: Drawer; label: string; title: string }[] = [
    { id: 'outline', label: 'outline', title: 'The open file’s sections' },
    { id: 'files', label: 'files', title: 'Every file in the paper' },
    { id: 'evidence', label: 'evidence', title: 'Citations: record, passage, applicability' },
  ]
  const dockTabs: { id: DockTab; label: string; title: string }[] = [
    { id: 'terminal', label: 'terminal', title: 'Your shells in this repository. Ctrl+`' },
    { id: 'review', label: 'review', title: 'Compare a branch or worktree with your paper' },
    { id: 'git', label: 'git', title: config ? `Commit, and publish to ${config.publish}` : 'Commit and publish' },
  ]

  return (
    <RepoContext.Provider value={repo}>
      <div className="ide">
        <header className="toolbar">
          {config?.hub ? (
            <a className="brand" href={config.hub} title="Every repository on this machine">
              galley
            </a>
          ) : (
            <span className="brand">galley</span>
          )}
          <span className="project" title={config?.paper_repo}>
            {config ? repo : '…'}
          </span>
          {config && (
            <span className="meta machine" title={`This Galley, its files and its terminals are on ${config.where}`}>
              on {config.where.split('@').slice(-1)[0]}
            </span>
          )}
          <span className="spacer" />
          {!reachable && (
            <span className="offline" role="status">
              connection lost. retrying…
            </span>
          )}
          {!drawerOpen && (
            <button className="tiny" onClick={toggleDrawer} title="Ctrl+\">
              show drawer
            </button>
          )}
          {!dockOpen && (
            <button className="tiny" onClick={() => showDock(dockTab, true)} title="Ctrl+`">
              show dock
            </button>
          )}
          {!pdfOpen && (preview || !noPaper) && (
            <button className="tiny" onClick={togglePdf}>
              {preview ? 'show preview' : 'show pdf'}
            </button>
          )}
        </header>

        <PanelGroup
          autoSaveId="galley-paper-outer"
          direction="horizontal"
          className={`ide-body${resizing ? ' resizing' : ''}`}
        >
          {/* -- left: outline, files, evidence ----------------------------- */}
          <Panel
            id="drawer"
            order={1}
            ref={drawerPanel}
            defaultSize={19}
            minSize={12}
            maxSize={38}
            collapsible
            collapsedSize={0}
            onCollapse={() => setDrawerOpen(false)}
            onExpand={() => setDrawerOpen(true)}
          >
            <aside className="rail drawer">
              <nav className="drawer-tabs" role="tablist" aria-label="Left drawer">
                {drawerTabs.map((tab) => (
                  <button
                    key={tab.id}
                    role="tab"
                    aria-selected={drawer === tab.id}
                    className={drawer === tab.id ? 'on' : ''}
                    onClick={() => setDrawer(tab.id)}
                    title={tab.title}
                  >
                    {tab.label}
                    {tab.id === 'evidence' && (buildStatus?.problems ?? []).some((p) => p.kind === 'unverified_ai_bib') && (
                      <span className="tab-flag" aria-label="draft-blocking citations">
                        !
                      </span>
                    )}
                  </button>
                ))}
                <span className="grow" />
                <button className="tiny hide-drawer" onClick={toggleDrawer} title="Hide the drawer (Ctrl+\)" aria-label="Hide the drawer">
                  ‹
                </button>
              </nav>
              <div className="drawer-body" hidden={drawer !== 'outline'}>
                <div className="scroll">
                  <Outline
                    path={openPath}
                    text={liveText?.path === openPath ? liveText.text : null}
                    onJump={(path, line) => jumpToSource({ path, line, in_project: true })}
                  />
                </div>
              </div>
              <div className="drawer-body" hidden={drawer !== 'files'}>
                <FileTree
                  open={openPath}
                  onOpen={openFile}
                  reloadKey={treeKey}
                  dirty={stuck}
                  onRenamed={(from, to) => {
                    if (openPath === from) setOpenPath(to)
                    else if (openPath?.startsWith(from + '/')) setOpenPath(to + openPath.slice(from.length))
                  }}
                  onDeleted={(path) => {
                    if (openPath === path || openPath?.startsWith(path + '/')) setOpenPath(config?.main_tex ?? null)
                  }}
                />
              </div>
              <div className="drawer-body" hidden={drawer !== 'evidence'}>
                <div className="scroll">
                  <EvidencePanel
                    shown={drawerOpen && drawer === 'evidence'}
                    stamp={evidenceStamp}
                    onJump={jumpToSource}
                  />
                </div>
              </div>
            </aside>
          </Panel>

          <PanelResizeHandle className="handle" onDragging={setResizing} aria-label="Resize the left drawer" />

          {/* -- middle: the source, its margin, and the dock under it ------- */}
          <Panel id="work" order={2} minSize={28}>
            <PanelGroup autoSaveId="galley-paper-work" direction="vertical">
              <Panel id="main" order={1} minSize={15}>
                <section className="pane-column">
                  <div className="pane flush">
                    {error && (
                      <div className="notice bad row">
                        <span className="grow">{error}</span>
                        <button className="tiny" onClick={() => setErrorText(null)}>
                          dismiss
                        </button>
                      </div>
                    )}
                    <Editor
                      path={openPath}
                      reloadKey={fileKey}
                      onDirtyChange={markStuck}
                      onSaved={noteSaved}
                      quickWhy={config ? config.quick : 'Loading the configuration.'}
                      jumpTo={jumpTo}
                      onShowInPdf={config?.builds_pdf ? showLineInPdf : undefined}
                      onText={takeEditorText}
                      saveNow={saveNow}
                    />
                  </div>
                </section>
              </Panel>

              <PanelResizeHandle
                className={`handle horizontal${dockOpen ? '' : ' off'}`}
                onDragging={setResizing}
                aria-label="Resize the dock"
              />

              <Panel
                id="dock"
                order={2}
                ref={dockPanel}
                defaultSize={0}
                minSize={14}
                collapsible
                collapsedSize={0}
                onCollapse={() => setDockOpen(false)}
                onExpand={() => setDockOpen(true)}
              >
                <section className="dock">
                  <nav className="tabs dock-tabs" role="tablist" aria-label="Dock">
                    {dockTabs.map((tab) => (
                      <button
                        key={tab.id}
                        role="tab"
                        aria-selected={dockTab === tab.id}
                        className={dockTab === tab.id ? 'on' : ''}
                        onClick={() => {
                          setDockTab(tab.id)
                          if (tab.id === 'terminal') setShellsMounted(true)
                          record('tab.show', { tab: tab.id })
                        }}
                        title={tab.title}
                      >
                        {tab.label}
                      </button>
                    ))}
                    {dockTab === 'review' && (
                      <select
                        className="review-pick"
                        value={reviewBranch ?? ''}
                        onChange={(e) => setReviewBranch(e.target.value || null)}
                        aria-label="Branch to review"
                      >
                        <option value="">pick a branch…</option>
                        {branches.map((b) => (
                          <option key={b.branch} value={b.branch}>
                            {b.branch}
                            {b.files > 0 ? ` · ${b.files} file${b.files === 1 ? '' : 's'}` : ''}
                          </option>
                        ))}
                      </select>
                    )}
                    <span className="spacer" />
                    <button onClick={() => showDock(undefined, false)} title="Hide the dock. Shells keep running. Ctrl+`">
                      hide
                    </button>
                  </nav>
                  <div className="dock-panel" hidden={dockTab !== 'terminal'}>
                    {shellsMounted && (
                      <Suspense fallback={null}>
                        <TerminalDock
                          shown={dockOpen && dockTab === 'terminal'}
                          onEmpty={() => showDock(undefined, false)}
                        />
                      </Suspense>
                    )}
                  </div>
                  <div className="dock-panel dock-review" hidden={dockTab !== 'review'}>
                    {picked ? (
                      <MergePane
                        key={picked.branch}
                        branch={picked.branch}
                        theirs={picked.branch}
                        liveState={picked.state}
                        onSaved={refreshFiles}
                      />
                    ) : (
                      <p className="empty small">
                        {branches.length === 0
                          ? 'no other branches or worktrees to review.'
                          : 'pick a branch above to compare it with your paper.'}
                      </p>
                    )}
                  </div>
                  <div className="dock-panel dock-git" hidden={dockTab !== 'git'}>
                    {dockTab === 'git' && <GitPanel onOpenFile={openFile} />}
                  </div>
                </section>
              </Panel>
            </PanelGroup>
          </Panel>

          <PanelResizeHandle className="handle" onDragging={setResizing} aria-label="Resize the PDF" />

          {/* -- right: the paper ------------------------------------------- */}
          <Panel
            id="pdf"
            order={3}
            ref={pdfPanel}
            defaultSize={38}
            minSize={20}
            collapsible
            collapsedSize={0}
            onCollapse={() => setPdfOpen(false)}
            onExpand={() => setPdfOpen(true)}
          >
            <div className="right-column">
              {config && (
                <PdfPane
                  branch={reviewing ? (picked?.branch ?? null) : null}
                  mainTex={config.main_tex}
                  latexdiffAvailable={config.latexdiff}
                  onCollapse={togglePdf}
                  onJump={jumpToSource}
                  showInPdf={showInPdf}
                  buildsPdf={config.builds_pdf}
                  savedAt={savedAt}
                  onBuilt={noteBuilt}
                  onStatus={setBuildStatus}
                  onOpenEvidence={() => openDrawer('evidence')}
                />
              )}
              {preview && openPath && (
                <PreviewPane
                  path={openPath}
                  kind={preview}
                  text={liveText?.path === openPath ? liveText.text : undefined}
                  reloadKey={fileKey}
                  onOpenFile={openFile}
                  onShowPdf={() => {
                    setPreviewOffFor(openPath)
                    record('preview.dismiss', { kind: preview })
                  }}
                />
              )}
            </div>
          </Panel>
        </PanelGroup>
      </div>
    </RepoContext.Provider>
  )
}
