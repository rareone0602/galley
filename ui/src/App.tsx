import { Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react'
import { type ImperativePanelHandle, Panel, PanelGroup, PanelResizeHandle } from 'react-resizable-panels'
import {
  AGENT_NAMES,
  api,
  type Agent,
  type Branch,
  type Config,
  type Selection,
  type Session,
  type SourceLocation,
} from './api'
import Dialog from './components/Dialog'
import Editor from './components/Editor'
import FileTree from './components/FileTree'
import GitPanel from './components/GitPanel'

// Loaded when first opened: the terminal emulator is a third of a megabyte
// that a session spent writing never needs.
const TerminalPane = lazy(() => import('./components/TerminalPane'))
import LogPane from './components/LogPane'
import MergePane from './components/MergePane'
import PdfPane from './components/PdfPane'
import PreviewPane from './components/PreviewPane'
import NewChat from './components/chat/NewChat'
import { previewKind } from './components/preview/kinds'
import ContextMenu from './components/tree/ContextMenu'
import { configure, record } from './usage'

/** What the middle of the screen shows. It is whatever you last picked on
 *  the left — a file, a chat, Git — so there are no tabs to keep in step
 *  with the rail, and no tab that is there but cannot be used. */
type View =
  | { kind: 'file' }
  | { kind: 'chat'; branch: string; part: 'conversation' | 'changes' }
  | { kind: 'new' }
  | { kind: 'git' }
  | { kind: 'terminal' }

/** Whether writing this file could change the printed page. A note, a script
 *  or a data file cannot, and rebuilding the paper because you edited a README
 *  would be latexmk for nothing. */
const BUILT_FROM = /\.(tex|sty|cls|bib|bst|ltx|def|clo|cfg)$/i

/**
 * Files on the left, the thing you picked in the middle, the paper on the right.
 *
 * The left lists the two kinds of thing there are: your files, and your chats.
 * A chat is one conversation with an agent and one copy of the paper the agent
 * works in — its own git branch — so nothing it does reaches your files until
 * you have read its changes and accepted them. Pick a file and the middle is
 * the editor; pick a chat and it is the conversation, with its changes one
 * click away.
 *
 * What you type is saved as you type, so the PDF and any chat you start see
 * the text on your screen.
 */
export default function App() {
  const [config, setConfig] = useState<Config | null>(null)
  const [sessions, setSessions] = useState<Session[]>([])
  /** Every branch with work on it. A chat is a branch with a conversation. */
  const [branches, setBranches] = useState<Branch[]>([])
  const [view, setView] = useState<View>({ kind: 'file' })
  const [terminalOpened, setTerminalOpened] = useState(false)
  /** Which agent a new chat runs. Remembered on this machine. */
  const [agent, setAgentState] = useState<Agent | null>(() => {
    try {
      const kept = localStorage.getItem('galley.agent')
      return kept === 'claude' || kept === 'codex' ? kept : null
    } catch {
      return null
    }
  })
  const setAgent = (next: Agent) => {
    setAgentState(next)
    try {
      localStorage.setItem('galley.agent', next)
    } catch {
      // A browser that refuses storage just forgets the choice on reload.
    }
  }
  /** The agent in use: the picked one if it can run here, else the default if
   *  it can, else any that can. */
  const runnable = (name: Agent | null): name is Agent =>
    name !== null && config !== null && config.providers[name] === null
  const fallback: Agent = config?.default_provider ?? 'claude'
  const chosen: Agent = runnable(agent)
    ? agent
    : runnable(fallback)
      ? fallback
      : ((Object.keys(AGENT_NAMES) as Agent[]).find(runnable) ?? fallback)
  const agentName = AGENT_NAMES[chosen]

  const [error, setErrorText] = useState<string | null>(null)
  /* Every error the UI puts in front of you, counted by where it came from. */
  const setError = useCallback((message: string | null, where = 'shell') => {
    setErrorText(message)
    if (message) record('error.shown', { where })
  }, [])
  const [resizing, setResizing] = useState(false)
  const [pdfOpen, setPdfOpen] = useState(true)
  const [starting, setStarting] = useState(false)
  const [showOthers, setShowOthers] = useState(false)
  const [menu, setMenu] = useState<{ x: number; y: number; branch: Branch } | null>(null)
  /* What the delete dialog is about: a chat, or a branch whose chat is gone. */
  const [deleting, setDeleting] = useState<{ branch: Branch; session: Session | null } | null>(null)

  const [openPath, setOpenPath] = useState<string | null>(null)
  /* What is in the editor this moment, for the preview pane. The path travels
   * with it because the editor sends its text a beat after you stop typing,
   * which can be a beat after you have opened something else. */
  const [liveText, setLiveText] = useState<{ path: string; text: string } | null>(null)
  /* Which file you have told the preview to get out of the way for. */
  const [previewOffFor, setPreviewOffFor] = useState<string | null>(null)
  /** Files whose text could not be written. */
  const [stuck, setStuck] = useState<Set<string>>(new Set())
  /* Ctrl-S pressed outside the editor's own text. */
  const [saveNow, setSaveNow] = useState(0)
  /* When a file the paper is built from was last written. The PDF pane
   * watches it and rebuilds. */
  const [savedAt, setSavedAt] = useState(0)
  const [treeKey, setTreeKey] = useState(0)
  const [fileKey, setFileKey] = useState(0)
  const [jumpTo, setJumpTo] = useState<{ path: string; line: number; nonce: number } | null>(
    null,
  )
  const [showInPdf, setShowInPdf] = useState<{
    path: string
    line: number
    nonce: number
  } | null>(null)

  const pdfPanel = useRef<ImperativePanelHandle>(null)

  /** Which reload is the newest, so an older answer arriving last cannot put
   *  a stale list back. */
  const reloads = useRef(0)
  const reload = useCallback(async () => {
    const mine = ++reloads.current
    try {
      const [rows, work] = await Promise.all([api.sessions(), api.branches()])
      if (mine !== reloads.current) return
      setSessions(rows)
      setBranches(work)
    } catch (e) {
      setError(String(e))
    }
  }, [setError])

  useEffect(() => {
    api
      .config()
      .then((c) => {
        setConfig(c)
        setOpenPath((p) => p ?? c.main_tex)
        configure(c.usage)
        record('app.open')
      })
      .catch((e) => setError(String(e)))
    void reload()
  }, [reload, setError])

  /* The list is polled, faster while an agent is working, so a chat's
   * "working" and its count of changed files follow it closely. */
  const anyRunning = sessions.some((s) => s.running)
  useEffect(() => {
    const timer = setInterval(reload, anyRunning ? 2000 : 5000)
    return () => clearInterval(timer)
  }, [reload, anyRunning])

  const live = sessions.filter((s) => s.status !== 'removed')
  const sessionOf = (b: Branch) => (b.session_id ? (live.find((s) => s.id === b.session_id) ?? null) : null)
  const chats = branches.filter((b) => sessionOf(b) !== null)
  const others = branches.filter((b) => sessionOf(b) === null)

  const picked = view.kind === 'chat' ? (branches.find((b) => b.branch === view.branch) ?? null) : null
  const session = picked ? sessionOf(picked) : null
  /* Who wrote the other side of a comparison: the agent of a chat, or for a
   * branch Galley did not make, the branch's own name. */
  const theirs = picked
    ? session
      ? AGENT_NAMES[session.provider ?? 'claude']
      : picked.branch
    : ''

  /* A chat that is gone — deleted here, or its branch deleted by hand — takes
   * the middle back to the editor rather than leaving an empty frame. */
  useEffect(() => {
    if (view.kind === 'chat' && branches.length && !picked) setView({ kind: 'file' })
  }, [view, branches, picked])

  /* What the right-hand column draws. A `.tex` is drawn by LaTeX and belongs
   * to the PDF pane; a note, a config or a table the browser can draw itself. */
  const preview =
    view.kind === 'file' && previewOffFor !== openPath ? previewKind(openPath) : null

  const markStuck = useCallback((path: string, isStuck: boolean) => {
    setStuck((prev) => {
      if (prev.has(path) === isStuck) return prev
      const next = new Set(prev)
      isStuck ? next.add(path) : next.delete(path)
      return next
    })
  }, [])

  /** After a review writes to the paper, the rail and the open file are stale. */
  const refreshFiles = useCallback(() => {
    setTreeKey((k) => k + 1)
    setFileKey((k) => k + 1)
    setLiveText(null)
    setSavedAt(Date.now())
  }, [])

  const takeEditorText = useCallback((path: string, text: string) => {
    setLiveText({ path, text })
  }, [])

  /* Ctrl-S is the workbench's, wherever you are standing: it writes the open
   * file now. Elsewhere it used to fall through to the browser, which offered
   * to download the page. The review keeps the chord for itself. */
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.altKey || !(event.ctrlKey || event.metaKey)) return
      if (event.key.toLowerCase() !== 's') return
      if (event.defaultPrevented) return
      if (view.kind === 'chat' && view.part === 'changes') return
      event.preventDefault()
      if (view.kind === 'file' && openPath) setSaveNow(Date.now())
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [view, openPath])

  /* A good build rewrites the PDF beside the paper's source, so a copy of it
   * open in the middle is read again rather than left a build behind. */
  const builtPdf = config ? config.main_tex.replace(/\.[^./]*$/, '') + '.pdf' : null
  const noteBuilt = useCallback(() => {
    if (openPath === builtPdf) setFileKey((k) => k + 1)
  }, [openPath, builtPdf])

  const noteSaved = useCallback((path: string) => {
    setTreeKey((k) => k + 1)
    if (BUILT_FROM.test(path)) setSavedAt(Date.now())
  }, [])

  const openFile = useCallback((path: string) => {
    setOpenPath(path)
    setView({ kind: 'file' })
  }, [])

  const openChat = useCallback((branch: string, part: 'conversation' | 'changes' = 'conversation') => {
    setView({ kind: 'chat', branch, part })
    record('tab.show', { tab: part === 'changes' ? 'review' : 'chat' })
  }, [])

  /** Double-clicking the PDF, or an error under it: open that file at the line. */
  const jumpToSource = useCallback((where: SourceLocation) => {
    setOpenPath(where.path)
    setView({ kind: 'file' })
    setJumpTo({ path: where.path, line: where.line, nonce: Date.now() })
  }, [])

  const showLineInPdf = useCallback((path: string, line: number) => {
    setShowInPdf({ path, line, nonce: Date.now() })
  }, [])

  /** Start a chat and show it. */
  const startChat = useCallback(
    async (prompt: string, selection?: Selection) => {
      setStarting(true)
      try {
        const s = await api.createSession(prompt, selection, chosen)
        setError(null)
        await reload()
        openChat(s.branch)
      } catch (e) {
        setError(String(e))
        throw e
      } finally {
        setStarting(false)
      }
    },
    [reload, chosen, openChat, setError],
  )

  const askAboutSelection = useCallback(
    (selection: Selection, instruction: string) => startChat(instruction, selection),
    [startChat],
  )

  /* A build that failed, handed to an agent. A failure on a chat's own copy
   * belongs to that chat: a new one would start from your files, which do not
   * have the change that broke. A failure in your paper starts a new chat. */
  const askToFix = useCallback(
    async (fixPrompt: string, onBranch: boolean) => {
      if (onBranch && session) {
        try {
          await api.message(session.id, fixPrompt)
          openChat(session.branch)
          await reload()
        } catch (e) {
          setError(String(e), 'pdf')
          throw e
        }
        return
      }
      await startChat(fixPrompt)
    },
    [session, reload, setError, startChat, openChat],
  )

  async function confirmDelete() {
    if (!deleting) return
    const { branch: doomed, session: chat } = deleting
    setDeleting(null)
    try {
      if (chat) {
        await api.removeSession(chat.id)
        record('session.remove', { kept_branch: false })
      } else {
        await api.removeBranch(doomed.branch)
      }
      if (view.kind === 'chat' && view.branch === doomed.branch) setView({ kind: 'file' })
      await reload()
    } catch (e) {
      setError(String(e))
    }
  }

  /* A branch Galley did not make has nothing to offer here that a click does
   * not already do, so it keeps the browser's own menu. */
  function chatMenu(event: React.MouseEvent, b: Branch) {
    if (!sessionOf(b) && !b.made_here) return
    event.preventDefault()
    setMenu({ x: event.clientX, y: event.clientY, branch: b })
  }

  function togglePdf() {
    const panel = pdfPanel.current
    if (!panel) return
    panel.isCollapsed() ? panel.expand() : panel.collapse()
  }

  const row = (b: Branch) => {
    const s = sessionOf(b)
    const on = view.kind === 'chat' && view.branch === b.branch
    const state = s?.running ? 'working…' : s?.status === 'error' ? 'stopped with an error' : null
    return (
      <div
        key={b.branch}
        className={`session${on ? ' on' : ''}`}
        onClick={() => openChat(b.branch, s ? 'conversation' : 'changes')}
        onContextMenu={(e) => chatMenu(e, b)}
        title={
          s
            ? 'Right-click to stop or delete'
            : b.made_here
              ? `${b.branch} — its chat was deleted. Right-click to delete the branch too.`
              : `${b.branch} — not made by Galley, so it is yours to delete, with git`
        }
      >
        <div className="title">{b.label.slice(0, 90)}</div>
        <div className="meta">
          {s?.running && <span className="dot running" />}
          {s?.status === 'error' && !s.running && <span className="dot error" />}
          <span>{s ? AGENT_NAMES[s.provider ?? 'claude'] : b.branch}</span>
          {state && <span>{state}</span>}
          {b.files > 0 && (
            <span title={`${b.added} lines added, ${b.removed} removed`}>
              {b.files} file{b.files === 1 ? '' : 's'} changed
            </span>
          )}
          {b.uncommitted > 0 && (
            <span title="edited in its checkout and not committed — Galley reads it as it stands">
              uncommitted
            </span>
          )}
          <span className="ago" title={new Date(b.updated_at * 1000).toLocaleString()}>
            {ago(b.updated_at)}
          </span>
        </div>
      </div>
    )
  }

  return (
    <div className="ide">
      <header className="toolbar">
        {config?.hub ? (
          <a className="brand" href={config.hub} title="every repository on this machine">
            galley
          </a>
        ) : (
          <span className="brand">galley</span>
        )}
        <span className="project" title={config?.paper_repo}>
          {config ? config.paper_repo.split('/').slice(-1)[0] : '…'}
        </span>
        <span className="spacer" />
        {!pdfOpen && (
          <button className="tiny" onClick={togglePdf}>
            {preview ? 'show preview' : 'show PDF'}
          </button>
        )}
      </header>

      <PanelGroup
        autoSaveId="galley-outer"
        direction="horizontal"
        className={`ide-body${resizing ? ' resizing' : ''}`}
      >
        {/* -- left: your files, then your chats ------------------------- */}
        <Panel id="rail" order={1} defaultSize={19} minSize={12} maxSize={34}>
          <PanelGroup autoSaveId="galley-rail" direction="vertical" className="rail">
            <Panel id="files" order={1} defaultSize={58} minSize={20}>
              <aside className="rail-section">
                <div className="rail-head">files</div>
                <FileTree
                  open={view.kind === 'file' ? openPath : null}
                  onOpen={openFile}
                  reloadKey={treeKey}
                  dirty={stuck}
                  // A file that moved takes the editor with it; a folder that
                  // moved takes the file open inside it.
                  onRenamed={(from, to) => {
                    if (openPath === from) setOpenPath(to)
                    else if (openPath?.startsWith(from + '/'))
                      setOpenPath(to + openPath.slice(from.length))
                  }}
                  onDeleted={(path) => {
                    if (openPath === path || openPath?.startsWith(path + '/'))
                      setOpenPath(config?.main_tex ?? null)
                  }}
                />
              </aside>
            </Panel>

            <PanelResizeHandle className="handle horizontal" onDragging={setResizing} />

            <Panel id="chats" order={2} defaultSize={42} minSize={14}>
              <aside className="rail-section">
                <div className="rail-head row">
                  <span>chats</span>
                  <span className="grow" />
                  <button
                    className={`tiny${view.kind === 'new' ? ' on' : ''}`}
                    onClick={() => setView({ kind: 'new' })}
                    title="Start a conversation with an agent, on its own copy of the paper"
                  >
                    + new chat
                  </button>
                </div>
                <div className="scroll">
                  {chats.length === 0 && (
                    <div className="empty small">
                      No chats yet. Start one, or select a passage in the editor and ask about it.
                    </div>
                  )}
                  {chats.map(row)}
                  {others.length > 0 && (
                    <>
                      <button className="tiny others" onClick={() => setShowOthers((o) => !o)}>
                        {showOthers ? '▾' : '▸'} other branches ({others.length})
                      </button>
                      {showOthers && others.map(row)}
                    </>
                  )}
                </div>
                <button
                  className={`rail-link${view.kind === 'git' ? ' on' : ''}`}
                  onClick={() => {
                    setView({ kind: 'git' })
                    record('tab.show', { tab: 'git' })
                  }}
                  title={config ? `Commit your files, and publish to ${config.publish}` : undefined}
                >
                  git — commit &amp; publish
                </button>
                <button
                  className={`rail-link${view.kind === 'terminal' ? ' on' : ''}`}
                  onClick={() => {
                    setTerminalOpened(true)
                    setView({ kind: 'terminal' })
                    record('tab.show', { tab: 'terminal' })
                  }}
                  title="A shell in this repository, on the machine Galley runs on"
                >
                  terminal
                </button>
              </aside>
            </Panel>
          </PanelGroup>
        </Panel>

        <PanelResizeHandle className="handle" onDragging={setResizing} aria-label="Resize the left rail" />

        {/* -- middle: what you picked ----------------------------------- */}
        <Panel id="work" order={2} minSize={25}>
          <section className="pane-column">
            {view.kind === 'chat' && picked && (
              <nav className="tabs">
                <span className="view-title" title={picked.label}>
                  {picked.label}
                </span>
                <span className="spacer" />
                {session && (
                  <button
                    className={view.part === 'conversation' ? 'on' : ''}
                    onClick={() => openChat(picked.branch, 'conversation')}
                  >
                    conversation
                  </button>
                )}
                <button
                  className={view.part === 'changes' || !session ? 'on' : ''}
                  onClick={() => openChat(picked.branch, 'changes')}
                >
                  changes{picked.files > 0 && <span className="count">{picked.files}</span>}
                </button>
              </nav>
            )}
            {view.kind === 'new' && (
              <nav className="tabs">
                <span className="view-title">new chat</span>
              </nav>
            )}
            {view.kind === 'git' && (
              <nav className="tabs">
                <span className="view-title">git</span>
              </nav>
            )}
            {view.kind === 'terminal' && (
              <nav className="tabs">
                <span className="view-title">terminal</span>
              </nav>
            )}

            <div className={`pane${view.kind === 'git' ? '' : ' flush'}`}>
              {error && (
                <div className="notice bad row">
                  <span className="grow">{error}</span>
                  <button className="tiny" onClick={() => setErrorText(null)}>
                    dismiss
                  </button>
                </div>
              )}
              {view.kind === 'file' && (
                <Editor
                  path={openPath}
                  reloadKey={fileKey}
                  onDirtyChange={markStuck}
                  onSaved={noteSaved}
                  onAsk={askAboutSelection}
                  agentName={agentName}
                  busy={starting}
                  jumpTo={jumpTo}
                  onShowInPdf={config?.builds_pdf ? showLineInPdf : undefined}
                  onText={takeEditorText}
                  saveNow={saveNow}
                />
              )}
              {view.kind === 'chat' && picked && (view.part === 'changes' || !session) && (
                <MergePane
                  key={picked.branch}
                  branch={picked.branch}
                  theirs={theirs}
                  liveState={picked.state}
                  onSaved={refreshFiles}
                />
              )}
              {view.kind === 'chat' && session && view.part === 'conversation' && (
                <LogPane
                  key={session.id}
                  session={session}
                  onChanged={reload}
                  onShowChanges={() => openChat(session.branch, 'changes')}
                />
              )}
              {view.kind === 'new' && config && (
                <NewChat config={config} agent={chosen} onAgent={setAgent} onStart={(p) => startChat(p)} />
              )}
              {view.kind === 'git' && <GitPanel onOpenFile={openFile} />}
              {/* Kept once opened, and hidden rather than removed: see TerminalPane. */}
              {terminalOpened && (
                <Suspense fallback={null}>
                  <TerminalPane hidden={view.kind !== 'terminal'} />
                </Suspense>
              )}
            </div>
          </section>
        </Panel>

        <PanelResizeHandle className="handle" onDragging={setResizing} aria-label="Resize the PDF" />

        {/* -- right: the paper ------------------------------------------ */}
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
          {/* The preview covers the PDF rather than replacing it, so the
              built paper is still there when you go back to a .tex file. */}
          <div className="right-column">
            <PdfPane
              branch={picked?.branch ?? null}
              theirs={theirs}
              latexdiffAvailable={config?.latexdiff ?? false}
              onCollapse={togglePdf}
              onJump={jumpToSource}
              onFix={askToFix}
              agentName={session ? AGENT_NAMES[session.provider ?? 'claude'] : agentName}
              sessionBusy={session?.running ?? false}
              showInPdf={showInPdf}
              buildsPdf={config?.builds_pdf ?? true}
              savedAt={savedAt}
              onBuilt={noteBuilt}
            />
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

      {menu && (
        <ContextMenu
          x={menu.x}
          y={menu.y}
          onClose={() => setMenu(null)}
          items={(() => {
            const s = sessionOf(menu.branch)
            return [
              ...(s ? [{ label: 'open', run: () => openChat(menu.branch.branch) }] : []),
              ...(menu.branch.files > 0
                ? [{ label: 'review changes', run: () => openChat(menu.branch.branch, 'changes') }]
                : []),
              ...(s?.running
                ? [{ label: 'stop', run: () => void api.stopSession(s.id).then(reload, (e) => setError(String(e))) }]
                : []),
              { label: 'delete…', danger: true, run: () => setDeleting({ branch: menu.branch, session: s }) },
            ]
          })()}
        />
      )}

      {deleting && (
        <Dialog
          title={deleting.session ? 'Delete this chat?' : 'Delete this branch?'}
          confirm="delete"
          danger
          onCancel={() => setDeleting(null)}
          onConfirm={() => void confirmDelete()}
        >
          <p className="quoted">{deleting.branch.label.slice(0, 200)}</p>
          <p>
            {deleting.session
              ? `Its conversation and its copy of the paper (${deleting.branch.branch}) are deleted${deleting.session.running ? ', and it is stopped first' : ''}.`
              : `Its chat was deleted earlier; this deletes what was left, the branch ${deleting.branch.branch}.`}
          </p>
          <p>
            {deleting.branch.files > 0
              ? `It changed ${deleting.branch.files} file${deleting.branch.files === 1 ? '' : 's'}. Whatever you accepted is already in your paper and stays; the rest is gone.`
              : 'It changed no files.'}
          </p>
        </Dialog>
      )}
    </div>
  )
}

/** How long ago, in the fewest words that are still true. */
function ago(when: number): string {
  const seconds = Math.max(0, Date.now() / 1000 - when)
  if (seconds < 90) return 'just now'
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  return `${Math.round(hours / 24)}d ago`
}
