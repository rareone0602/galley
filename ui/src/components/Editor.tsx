import { useCallback, useEffect, useRef, useState } from 'react'
import { pickedCompletion } from '@codemirror/autocomplete'
import { defaultKeymap, history, historyKeymap, indentWithTab } from '@codemirror/commands'
import {
  HighlightStyle,
  bracketMatching,
  indentOnInput,
  syntaxHighlighting,
} from '@codemirror/language'
import { highlightSelectionMatches, search, searchKeymap } from '@codemirror/search'
import {
  Annotation,
  Compartment,
  EditorState,
  StateEffect,
  StateField,
  Transaction,
} from '@codemirror/state'
import {
  Decoration,
  type DecorationSet,
  EditorView,
  drawSelection,
  highlightActiveLine,
  highlightActiveLineGutter,
  keymap,
  lineNumbers,
  rectangularSelection,
} from '@codemirror/view'
import { tags as t } from '@lezer/highlight'
import { api, type FileBody, type Selection } from '../api'
import { completionKind, latexCompletion } from '../editor/completion'
import { languageFor } from '../editor/languages'
import { record } from '../usage'
import AskPopover from './editor/AskPopover'
import { attach, flush, schedule } from './editor/autosave'
import {
  CLEAN,
  type SaveStatus,
  type ScrollSnapshot,
  bufferFor,
  keepBuffer,
  unsavedPaths,
  updateBuffer,
} from './editor/buffers'

/* CodeMirror uses the house inks while keeping source text in system monospace.
 * The same semantic palette serves every language so a comment or keyword
 * remains recognizable when switching between LaTeX, scripts, and configs. */
const syntaxColours = HighlightStyle.define([
  { tag: t.tagName, color: 'var(--green-60)' },        // \command, and <div>
  { tag: t.bracket, color: 'var(--neutral-60)' },
  { tag: t.atom, color: 'var(--blue-50)' },            // $ maths $, and true
  { tag: t.string, color: 'var(--blue-50)' },
  { tag: t.comment, color: 'var(--neutral-50)' },
  { tag: t.keyword, color: 'var(--green-60)', fontWeight: '600' },
  { tag: t.variableName, color: 'var(--content-primary)' },
  { tag: t.className, color: 'var(--yellow-50)' },
  { tag: t.number, color: 'var(--blue-50)' },
  { tag: t.propertyName, color: 'var(--yellow-50)' },  // a key in JSON or BibTeX
  { tag: t.attributeName, color: 'var(--yellow-50)' },
  { tag: t.operator, color: 'var(--neutral-70)' },
  { tag: t.meta, color: 'var(--neutral-60)' },         // a shebang, a decorator
])

/** The one thing Ctrl +/- changes. Overleaf calls it the editor font size. */
const SIZE_KEY = 'galley:editor-font-size'
const MIN_SIZE = 8
const MAX_SIZE = 32
const DEFAULT_SIZE = 14

function storedSize(): number {
  try {
    const raw = Number(localStorage.getItem(SIZE_KEY))
    return raw >= MIN_SIZE && raw <= MAX_SIZE ? raw : DEFAULT_SIZE
  } catch {
    return DEFAULT_SIZE
  }
}

const sizeTheme = (px: number) =>
  EditorView.theme({ '&': { fontSize: `${px}px` }, '.cm-gutters': { fontSize: `${px}px` } })

const galleyTheme = EditorView.theme({
  '&': { height: '100%', backgroundColor: 'var(--bg-primary)' },
  '.cm-scroller': { fontFamily: 'var(--mono)', lineHeight: '1.6' },
  '.cm-content': { padding: '10px 0', caretColor: 'var(--content-primary)' },
  '.cm-gutters': {
    backgroundColor: 'var(--bg-primary)',
    color: 'var(--content-disabled)',
    border: 'none',
    paddingRight: '4px',
  },
  '.cm-activeLineGutter': { backgroundColor: 'var(--bg-secondary)', color: 'var(--content-secondary)' },
  '.cm-activeLine': { backgroundColor: 'var(--active-line)' },
  '.cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection': {
    backgroundColor: 'var(--selection) !important',
  },
  '.cm-selectionMatch': { backgroundColor: 'var(--yellow-10)' },
  '&.cm-focused': { outline: 'none' },
})

/* Arriving from a double-click on the PDF, the line is flashed rather than
 * selected: a selection here would raise the "Ask Claude" bubble over the
 * text you came to read, and you have not asked for anything yet. */
const flashLine = StateEffect.define<number>()
const clearFlash = StateEffect.define<null>()
const flash = Decoration.line({ class: 'cm-jump-flash' })

const flashField = StateField.define<DecorationSet>({
  create: () => Decoration.none,
  update(marks, tr) {
    marks = marks.map(tr.changes)
    for (const effect of tr.effects) {
      if (effect.is(flashLine)) marks = Decoration.set([flash.range(effect.value)])
      if (effect.is(clearFlash)) marks = Decoration.none
    }
    return marks
  },
  provide: (field) => EditorView.decorations.from(field),
})

/** How wide the ask panel is. The number lives here rather than in the
 *  stylesheet because the placement arithmetic needs it, and one owner is
 *  better than two that can drift; the panel is given it as an inline style. */
const PANEL_WIDTH = 420
/* Roughly how much room each panel needs, used only to choose a side. The real
 * height is whatever the content comes to, and is never measured. */
const BUBBLE_ROOM = 34
const POPOVER_ROOM = 290

/** Where the "Ask Claude" panel may sit, in editor-relative pixels. */
type Bubble = {
  /** Under the end of the selection, and above its start: the two places a
   *  panel can go without landing on the passage it is about. */
  below: number
  above: number
  left: number
  boxHeight: number
  /** How much is selected, in the units you would say it in. */
  size: string
  selection: Selection
}

/** Put the panel where it does not cover the passage. `above` is applied as a
 *  class that shifts the panel up by its own height, so the height itself
 *  never has to be measured. */
function place(bubble: Bubble, room: number): { top: number; above: boolean } {
  if (bubble.below + room <= bubble.boxHeight) return { top: bubble.below, above: false }
  if (bubble.above - room >= 0) return { top: bubble.above, above: true }
  return { top: Math.max(6, bubble.boxHeight - room), above: false }
}

function describeSelection(text: string, lines: number): string {
  const trimmed = text.trim()
  const words = trimmed ? trimmed.split(/\s+/).length : 0
  const counted = `${words} word${words === 1 ? '' : 's'}`
  return lines > 1 ? `${lines} lines · ${counted}` : counted
}

/** A wall-clock time, which is what "when did I save this" wants; a relative
 *  time would have to tick to stay true. */
function clock(at: number): string {
  return new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

/** Which file the editor was last showing, for the usage log. Outside the
 *  component because leaving the Editor tab takes the component with it, and
 *  coming back to the same file is a return rather than another opening. */
let lastOpened: string | null = null

/** Which of the four lists an accepted completion came from, read off the
 *  option's own `type`. `../editor/completion` sets it, and once an option is
 *  in hand it is the only thing that tells a citation from a label. A type it
 *  does not set leaves the kind off rather than guessing — the accept itself
 *  still counts, which is the part that answers "is this ever used". */
/** A whole-document replacement Galley made itself: the file was re-read from
 *  disk, or you asked for the copy on disk.
 *
 *  Not something you typed, and the difference matters. The dirty tracker
 *  belongs to the file the editor is on, and a reload can carry another
 *  file's text — a stale editor instance whose view is still being written
 *  to sees the new file's contents under the old file's name, and marks the
 *  file you just saved and left as having unsaved work in it. The rail then
 *  shows a dot on it, the browser asks "leave site?" on every close, and
 *  renaming or deleting it is refused until you "save" it again. Naming the
 *  transaction is the fix: whoever is listening, a reload is not an edit. */
const RELOADING = Annotation.define<boolean>()

/** The last jump from the PDF that has landed. Module-level, because the
 *  editor is unmounted with its tab and the gesture must not land again when it
 *  comes back. */
let landedJump: number | null = null

export default function Editor({
  path,
  reloadKey,
  onDirtyChange,
  onSaved,
  onAsk,
  agentName = 'Claude',
  quickWhy = null,
  busy,
  jumpTo,
  onShowInPdf,
  onText,
  saveNow,
}: {
  path: string | null
  reloadKey: number
  /** Whether this file has text that could not be written — a failed write,
   *  or a file that changed on disk underneath it. Text merely on its way to
   *  disk is not worth a mark: it lands within the second. */
  onDirtyChange: (path: string, stuck: boolean) => void
  onSaved: (path: string) => void
  onAsk: (selection: Selection, instruction: string) => Promise<void>
  /** The agent a new session runs, as it is named on screen. */
  agentName?: string
  /** Why a suggestion cannot be answered in place here, or null when it can. */
  quickWhy?: string | null
  busy: boolean
  /** A line to put the cursor on, from double-clicking the PDF. */
  jumpTo?: { path: string; line: number; nonce: number } | null
  /** The same arrow the other way: show the line you are on in the PDF. */
  onShowInPdf?: (path: string, line: number) => void
  /** What is in the editor right now, for the preview pane beside it. Sent as
   *  you type rather than on save, because the pane is there to be watched
   *  while you write. */
  onText?: (path: string, text: string) => void
  /** Ctrl-S pressed somewhere else in the workbench: write now rather than
   *  in a moment. A changing number, so two presses are two writes. */
  saveNow?: number
}) {
  const [host, setHost] = useState<HTMLDivElement | null>(null)
  const view = useRef<EditorView | null>(null)
  const editable = useRef(new Compartment())
  const sizing = useRef(new Compartment())
  /* The language is a compartment for the same reason the other two are: one
   * editor shows every file, and `Makefile` is not LaTeX. */
  const language = useRef(new Compartment())

  const [file, setFile] = useState<FileBody | null>(null)
  const [status, setStatus] = useState<SaveStatus>(CLEAN)
  const [error, setError] = useState<string | null>(null)
  const [bubble, setBubble] = useState<Bubble | null>(null)
  const [asking, setAsking] = useState(false)
  const [fontSize, setFontSize] = useState(storedSize)

  /* The editor is built once and re-used for every file, so anything a
   * keystroke reaches for has to be read at the moment of the keystroke rather
   * than captured when the keymap was built. The parent hands us a fresh
   * `onSaved` on each of its renders, and rebuilding the editor for that would
   * throw away the undo history. */
  const pathRef = useRef<string | null>(null)
  const fontSizeRef = useRef(fontSize)
  const bubbleRef = useRef<Bubble | null>(null)
  const reportDirty = useRef(onDirtyChange)
  const reportSaved = useRef(onSaved)
  const showInPdf = useRef(onShowInPdf)
  const reportText = useRef(onText)
  pathRef.current = path
  fontSizeRef.current = fontSize
  bubbleRef.current = bubble
  reportDirty.current = onDirtyChange
  reportSaved.current = onSaved
  showInPdf.current = onShowInPdf
  reportText.current = onText

  /* Every keystroke redraws the preview, and a paragraph of Markdown is a
   * hundred of them. A short wait collapses a burst of typing into one draw,
   * which is the difference between a pane that keeps up and one that stutters
   * a whole word behind. The path travels with the text: a push scheduled just
   * before you switched files must not land as the new file's contents. */
  const textTimer = useRef<number | null>(null)
  const PUSH_DELAY = 150
  const pushText = useCallback((rel: string, text: string, delay = 0) => {
    if (textTimer.current) window.clearTimeout(textTimer.current)
    if (delay === 0) {
      reportText.current?.(rel, text)
      return
    }
    textTimer.current = window.setTimeout(() => reportText.current?.(rel, text), delay)
  }, [])
  useEffect(() => () => window.clearTimeout(textTimer.current ?? undefined), [])

  /* Where the autosave reads the text and reports back. Set on every render,
   * so it always reaches the editor on screen; see `./editor/autosave`. */
  attach({
    text: (rel) =>
      view.current && pathRef.current === rel
        ? view.current.state.doc.toString()
        : bufferFor(rel)?.state.doc.toString(),
    status: (rel, next) => {
      if (pathRef.current === rel) setStatus(next)
      reportDirty.current(rel, next.failed !== null || next.changedOnDisk)
    },
    saved: (rel) => reportSaved.current(rel),
  })

  /** Write the file on screen now. */
  const save = useCallback(() => {
    const rel = pathRef.current
    if (rel) void flush(rel)
  }, [])

  /* Ctrl-S from anywhere else in the workbench. Nothing needs it — typing is
   * saving — but the hand reaches for it anyway, and it should do the obvious
   * thing rather than offer to download the page. */
  const lastSaveNow = useRef(saveNow)
  useEffect(() => {
    if (saveNow === undefined || saveNow === lastSaveNow.current) return
    lastSaveNow.current = saveNow
    save()
  }, [saveNow, save])

  /** Overleaf's arrow: put the line the cursor is on up on the printed page.
   *  Read at the moment of the gesture, never captured — the editor outlives
   *  every file it shows. */
  const showCursorInPdf = useCallback(() => {
    const v = view.current
    const rel = pathRef.current
    if (!v || !rel || !showInPdf.current) return false
    showInPdf.current(rel, v.state.doc.lineAt(v.state.selection.main.head).number)
    record('editor.show_in_pdf')
    return true
  }, [])

  /** Step the font size, or reset it when `direction` is 0. */
  const bumpSize = useCallback((direction: number) => {
    setFontSize((current) => {
      const next = direction === 0 ? DEFAULT_SIZE : current + direction
      return Math.min(MAX_SIZE, Math.max(MIN_SIZE, next))
    })
    return true
  }, [])

  /** Show the bubble only for a real block of prose, not a stray caret. */
  const refreshBubble = useCallback((v: EditorView) => {
    const { from, to } = v.state.selection.main
    const rel = pathRef.current
    if (!rel || to - from < 3) {
      setBubble(null)
      setAsking(false)
      return
    }
    // Either end of the selection can be scrolled out of the rendered range.
    // One end is enough to place the panel; if neither is drawn, the passage
    // is not on screen and neither should the panel be.
    const start = v.coordsAtPos(from) ?? v.coordsAtPos(to)
    const end = v.coordsAtPos(to) ?? start
    const box = v.dom.parentElement?.getBoundingClientRect()
    if (!start || !end || !box) {
      setBubble(null)
      return
    }
    const lines = v.state.doc.lineAt(to).number - v.state.doc.lineAt(from).number + 1
    const text = v.state.sliceDoc(from, to)
    setBubble({
      below: end.bottom - box.top + 6,
      above: start.top - box.top - 6,
      left: Math.max(8, Math.min(start.left - box.left, box.width - PANEL_WIDTH - 8)),
      boxHeight: box.height,
      size: describeSelection(text, lines),
      selection: { path: rel, start: from, end: to, text },
    })
  }, [])

  /** Escape puts the bubble away. It declines the key when there is nothing to
   *  dismiss, so the search panel keeps its own Escape. */
  const dismissBubble = useCallback(() => {
    if (!bubbleRef.current) return false
    setBubble(null)
    setAsking(false)
    return true
  }, [])

  const makeState = useCallback(
    (doc: string, canEdit: boolean) =>
      EditorState.create({
        doc,
        extensions: [
          lineNumbers(),
          highlightActiveLine(),
          highlightActiveLineGutter(),
          history(),
          drawSelection(),
          rectangularSelection(),
          indentOnInput(),
          bracketMatching(),
          search(),
          highlightSelectionMatches(),
          // The file decides the language. Read from the ref rather than taken
          // as an argument for the same reason the font size is: a state is
          // kept and restored later, so what it was built with is only ever a
          // starting value — `showState` sets both again on the way in.
          language.current.of(languageFor(pathRef.current) ?? []),
          syntaxHighlighting(syntaxColours),
          galleyTheme,
          EditorView.lineWrapping,
          // \cite{, \ref{ and the macros this paper defines for itself,
          // read from the project rather than from a fixed word list.
          latexCompletion(),
          keymap.of([
            { key: 'Escape', run: dismissBubble },
            // Ctrl/Cmd +, - and 0, the way every editor does it. The
            // browser would otherwise zoom the whole page, which moves the
            // PDF and the file tree too; preventDefault keeps it here.
            { key: 'Mod-=', preventDefault: true, run: () => bumpSize(+1) },
            { key: 'Mod-Shift-=', preventDefault: true, run: () => bumpSize(+1) },
            { key: 'Mod--', preventDefault: true, run: () => bumpSize(-1) },
            { key: 'Mod-0', preventDefault: true, run: () => bumpSize(0) },
            { key: 'Mod-Alt-j', preventDefault: true, run: () => showCursorInPdf() },
            {
              key: 'Mod-s',
              preventDefault: true,
              run: () => {
                save()
                return true
              },
            },
            ...defaultKeymap,
            ...historyKeymap,
            ...searchKeymap,
            indentWithTab,
          ]),
          editable.current.of(EditorView.editable.of(canEdit)),
          sizing.current.of(sizeTheme(fontSizeRef.current)),
          flashField,
          EditorView.updateListener.of((update) => {
            const reloaded = update.transactions.some((tr) => tr.annotation(RELOADING))
            if (update.docChanged && !reloaded) {
              const rel = pathRef.current
              if (rel) pushText(rel, update.state.doc.toString(), PUSH_DELAY)
              const buffer = rel ? bufferFor(rel) : undefined
              if (rel && buffer) {
                const dirty = update.state.doc.toString() !== buffer.saved
                if (dirty !== buffer.status.dirty) {
                  const next = { ...buffer.status, dirty }
                  updateBuffer(rel, { status: next })
                  setStatus(next)
                }
                if (dirty) schedule(rel)
              }
              // Accepting a completion is a decision worth recording. The
              // keystrokes that led to it are nobody's business.
              for (const tr of update.transactions) {
                const picked = tr.annotation(pickedCompletion)
                if (picked) record('editor.complete', { kind: completionKind(picked) })
              }
            }
            if (update.selectionSet || update.docChanged) refreshBubble(update.view)
          }),
        ],
      }),
    [bumpSize, dismissBubble, pushText, refreshBubble, save],
  )

  /** Put a state on screen. The font size and the language both live in the
   *  state's own compartments, so a state built at another size, or for
   *  another file, would drag that size and that language back with it — and a
   *  stale language is silent, because the file looks right and only the
   *  colours are lying. Both are set from the here and now; the scroll
   *  position is restored the same way. */
  const showState = useCallback(
    (v: EditorView, state: EditorState, scroll: ScrollSnapshot | null) => {
      v.setState(state)
      const settings = [
        sizing.current.reconfigure(sizeTheme(fontSizeRef.current)),
        language.current.reconfigure(languageFor(pathRef.current) ?? []),
      ]
      v.dispatch({ effects: scroll ? [...settings, scroll] : settings })
    },
    [],
  )

  /** The size this editor was last drawn at. The stored preference arrives
   *  with the component, so only a move away from it is a zoom. */
  const lastSize = useRef(fontSize)

  // Applying it is separate from choosing it, so the number shown in the
  // bar, the stored preference and the editor never disagree.
  useEffect(() => {
    view.current?.dispatch({
      effects: sizing.current.reconfigure(sizeTheme(fontSize)),
    })
    if (fontSize !== lastSize.current) {
      lastSize.current = fontSize
      record('editor.zoom', { size: fontSize })
    }
    try {
      localStorage.setItem(SIZE_KEY, String(fontSize))
    } catch {
      /* a private window; the size just will not be remembered */
    }
  }, [fontSize])

  /* The rail's marks are the parent's state; the buffers are ours. Leaving
   * the editor unmounts this component, so on the way back it says again which
   * files are stuck. */
  useEffect(() => {
    for (const rel of unsavedPaths()) {
      const status = bufferFor(rel)?.status
      if (status?.failed || status?.changedOnDisk) reportDirty.current(rel, true)
    }
  }, [])

  // -- build the editor once the host element exists --------------------
  useEffect(() => {
    if (!host) return
    const v = new EditorView({ parent: host, state: makeState('', false) })
    view.current = v
    return () => {
      // The buffer is only worth keeping if it is current, and this is the
      // last moment the view exists: leaving the Editor tab lands here.
      const rel = pathRef.current
      if (rel && bufferFor(rel)) {
        updateBuffer(rel, { state: v.state, scroll: v.scrollSnapshot() })
        void flush(rel)
      }
      v.destroy()
      view.current = null
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [host])

  /** Bring the buffer and the file on disk back into agreement.
   *
   * Claude's merges are written into the paper while you are editing it, so
   * the two can genuinely differ. Nothing typed is thrown away here: a clean
   * buffer takes the newer text, an unsaved one keeps yours and the bar says
   * the file moved underneath it. */
  const reconcile = useCallback(
    (v: EditorView, rel: string, body: FileBody) => {
      // The file is open once it is on screen with its contents, which is here
      // — and not again each time a save or a merge re-reads the same file.
      if (lastOpened !== rel) {
        lastOpened = rel
        record('file.open', { path: rel, type: body.type })
      }
      const disk = body.content ?? ''
      const remembered = bufferFor(rel)
      if (!remembered) {
        const state = makeState(disk, body.editable)
        keepBuffer(rel, {
          state,
          saved: disk,
          diskText: null,
          scroll: null,
          status: CLEAN,
          meta: body,
          touched: Date.now(),
        })
        showState(v, state, null)
        setFile(body)
        setStatus(CLEAN)
        reportDirty.current(rel, false)
        return
      }
      setFile(body)
      if (disk === remembered.saved) {
        updateBuffer(rel, { meta: body })
        setStatus(remembered.status)
        return
      }
      if (!remembered.status.dirty) {
        // The baseline moves before the text does, so the update listener sees
        // a file that agrees with disk rather than a moment of false dirt.
        const status = { ...remembered.status, dirty: false, changedOnDisk: false }
        updateBuffer(rel, { saved: disk, diskText: null, status, meta: body })
        // Replacing the whole document would otherwise leave the cursor at the
        // end of it; the same offset is the best guess at where you were.
        const head = Math.min(v.state.selection.main.head, disk.length)
        v.dispatch({
          changes: { from: 0, to: v.state.doc.length, insert: disk },
          selection: { anchor: head },
          effects: editable.current.reconfigure(EditorView.editable.of(body.editable)),
          annotations: [
            // Undo should not reach back into a version of the file that is
            // gone, and there is nothing of yours in it to reach back for.
            Transaction.addToHistory.of(false),
            RELOADING.of(true),
          ],
        })
        updateBuffer(rel, { state: v.state })
        setStatus(status)
        reportDirty.current(rel, false)
        return
      }
      // Text of yours is still on its way to disk, so the two differ for now.
      // Its write is guarded: if the file really did move underneath it, the
      // server refuses and the bar asks which version to keep.
      updateBuffer(rel, { meta: body })
      setStatus(remembered.status)
      void flush(rel)
    },
    [makeState, showState],
  )

  // -- load whatever file is open --------------------------------------
  useEffect(() => {
    const v = view.current
    if (!host || !v) return
    setBubble(null)
    setAsking(false)
    setError(null)
    if (!path) {
      setFile(null)
      setStatus(CLEAN)
      return
    }
    const remembered = bufferFor(path)
    if (remembered) {
      // Exactly what you left here: text, cursor, undo history, scroll. When
      // only the reload key bumped, the view already holds this very state and
      // rebuilding it would be a flicker for nothing.
      if (v.state !== remembered.state) {
        showState(v, remembered.state, remembered.scroll)
        if (remembered.status.dirty) record('editor.buffer_restored', { path })
      }
      setFile(remembered.meta)
      setStatus(remembered.status)
    } else {
      // Nothing to show yet, and nowhere for a keystroke to go: an empty
      // read-only state means the file you just left cannot be typed into.
      showState(v, makeState('', false), null)
      setFile(null)
      setStatus(CLEAN)
    }
    let stale = false
    api
      .file(path)
      .then((body) => {
        if (!stale && view.current === v) reconcile(v, path, body)
      })
      .catch((e) => {
        if (stale) return
        record('error.shown', { where: 'editor', reason: 'load' })
        setError(String(e))
      })
    return () => {
      stale = true
      // On the way out, the buffer takes over from the view, and whatever
      // was waiting to be written is written now.
      if (view.current === v && bufferFor(path)) {
        updateBuffer(path, { state: v.state, scroll: v.scrollSnapshot() })
        void flush(path)
      }
    }
  }, [path, reloadKey, host, makeState, reconcile, showState])

  /* And the preview beside it starts from what is on screen. `file` changes on
   * every path through the load — a fresh read, a restored buffer, a merge
   * landing underneath one — so this is the one place that has to say it. */
  useEffect(() => {
    const v = view.current
    if (v && path && file) pushText(path, v.state.doc.toString())
  }, [path, file, pushText])

  // The file is opened by the parent; this puts the cursor on the line and
  // holds it in the middle of the view, the way a jump should land. Once per
  // gesture: `file` changes on every re-read — a save, a merge, coming back to
  // the tab — and each one used to pull the cursor back to the last line the
  // PDF was double-clicked on, so the next keystroke landed there.
  useEffect(() => {
    const v = view.current
    if (!v || !jumpTo || jumpTo.path !== path || !file) return
    if (jumpTo.nonce === landedJump) return
    landedJump = jumpTo.nonce
    const total = v.state.doc.lines
    const line = v.state.doc.line(Math.min(Math.max(jumpTo.line, 1), total))
    v.dispatch({
      selection: { anchor: line.from },
      effects: [
        EditorView.scrollIntoView(line.from, { y: 'center' }),
        flashLine.of(line.from),
      ],
    })
    v.focus()
    const fade = window.setTimeout(
      () => view.current?.dispatch({ effects: clearFlash.of(null) }),
      1600,
    )
    return () => window.clearTimeout(fade)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jumpTo?.nonce, path, file])

  /** Take the file on disk over your text. Undoable rather than confirmed:
   *  the replacement goes into the history, so Ctrl+Z brings yours back. */
  function takeDisk() {
    const v = view.current
    const rel = pathRef.current
    const buffer = rel ? bufferFor(rel) : undefined
    if (!v || !rel || !buffer || buffer.diskText === null) return
    record('file.reload_from_disk', { path: rel })
    const next = { ...buffer.status, dirty: false, changedOnDisk: false, failed: null }
    updateBuffer(rel, { saved: buffer.diskText, diskText: null, status: next })
    v.dispatch({
      changes: { from: 0, to: v.state.doc.length, insert: buffer.diskText },
      annotations: RELOADING.of(true),
    })
    updateBuffer(rel, { state: v.state })
    setStatus(next)
    reportDirty.current(rel, false)
  }

  /** The other answer to "changed on disk": yours wins, and is written over
   *  it. The disk's version becomes the one the write is guarded against. */
  function keepMine() {
    const rel = pathRef.current
    const buffer = rel ? bufferFor(rel) : undefined
    if (!rel || !buffer || buffer.diskText === null) return
    const next = { ...buffer.status, dirty: true, changedOnDisk: false }
    updateBuffer(rel, { saved: buffer.diskText, diskText: null, status: next })
    setStatus(next)
    reportDirty.current(rel, false)
    void flush(rel)
  }

  /** A chat about the passage: the bigger of the two asks. */
  async function ask(instruction: string) {
    if (!bubble) return
    try {
      await onAsk(bubble.selection, instruction)
      setAsking(false)
      setBubble(null)
    } catch (e) {
      record('error.shown', { where: 'editor', reason: 'ask' })
      throw e
    }
  }

  /** The text on either side of the passage, for a suggestion to fit into. */
  function around(): { before: string; after: string } {
    const v = view.current
    const picked = bubbleRef.current?.selection
    if (!v || !picked) return { before: '', after: '' }
    const doc = v.state.doc
    return {
      before: doc.sliceString(Math.max(0, picked.start - 2400), picked.start),
      after: doc.sliceString(picked.end, Math.min(doc.length, picked.end + 2400)),
    }
  }

  /** Put a suggestion where the passage is. An ordinary edit: it is saved as
   *  typing is, and Ctrl+Z brings the passage back. */
  function takeSuggestion(text: string): boolean {
    const v = view.current
    const picked = bubbleRef.current?.selection
    if (!v || !picked) return false
    let from = picked.start
    if (v.state.sliceDoc(from, picked.end) !== picked.text) {
      // You typed above it while the answer was being written.
      from = v.state.doc.toString().indexOf(picked.text)
      if (from < 0) return false
    }
    v.dispatch({
      changes: { from, to: from + picked.text.length, insert: text },
      selection: { anchor: from + text.length },
      scrollIntoView: true,
      userEvent: 'input.suggestion',
    })
    v.focus()
    return true
  }

  /** Back to the editor, where Escape reaches the bubble again. */
  function stopAsking() {
    setAsking(false)
    view.current?.focus()
  }

  const binary = file !== null && file.content === null
  /* Three ways a file is read-only, and each of them is a way of losing work
   * without noticing: the bytes are not text, they are not UTF-8 so writing
   * them back would put U+FFFD over the real ones, or the file is too big to
   * have been read whole and saving would truncate it on disk. */
  const readOnly = file !== null && !file.editable
  const whyReadOnly =
    file === null || file.editable
      ? null
      : file.content === null
        ? file.type === 'image'
          ? 'image'
          : 'not text'
        : file.truncated
          ? 'first part only'
          : 'not UTF-8'
  /* A file with no mode is shown as it is rather than coloured as something it
   * is not, and the bar says so — otherwise the only difference between "plain
   * text" and "highlighted" is that nothing happened to be highlighted. */
  const plainText = file !== null && !binary && languageFor(path) === null
  const bubbleAt = bubble && place(bubble, BUBBLE_ROOM)
  const popoverAt = bubble && place(bubble, POPOVER_ROOM)

  return (
    <div className="editor-wrap">
      <div className="editor-bar">
        <span className="path mono" title={path ?? undefined}>
          {path ?? 'no file open'}
        </span>
        {/* One word for where your text is. Typing is saving, so the only
            states worth a word are "on its way", "there", and the two in
            which it is not there and you have to do something. */}
        {status.changedOnDisk ? (
          <>
            <span className="save-state bad">changed on disk</span>
            <button
              className="tiny"
              title="Something else wrote this file. Show its version instead of yours; Ctrl+Z brings yours back."
              onClick={takeDisk}
            >
              use the disk version
            </button>
            <button
              className="tiny"
              title="Write your text over the version on disk"
              onClick={keepMine}
            >
              keep mine
            </button>
          </>
        ) : status.failed ? (
          <>
            <span className="save-state bad" title={status.failed}>
              not saved
            </span>
            <button className="tiny" onClick={save} title={status.failed}>
              try again
            </button>
          </>
        ) : readOnly ? (
          <span
            className="save-state"
            title={
              file.truncated
                ? `${file.bytes.toLocaleString()} bytes on disk — Galley read the front of it`
                : file.encoding === 'unknown'
                  ? 'Some bytes are not UTF-8. Saving would write U+FFFD over them.'
                  : undefined
            }
          >
            read-only · {whyReadOnly}
          </span>
        ) : status.dirty || status.saving ? (
          <span className="save-state">saving…</span>
        ) : status.savedAt !== null ? (
          <span className="save-state" title={`written at ${clock(status.savedAt)}`}>
            saved
          </span>
        ) : null}
        {plainText && <span className="save-state">plain text</span>}
        <span className="grow" />
        {onShowInPdf && !binary && (
          <button
            className="tiny"
            onClick={showCursorInPdf}
            disabled={!path}
            title="Find this line in the PDF (Ctrl/Cmd+Alt+J)"
          >
            show in PDF
          </button>
        )}
      </div>

      {error && <div className="notice bad" style={{ margin: '8px 12px' }}>{error}</div>}

      {binary && path && (
        <div className="binary-view">
          {/* Three cases, and only two of them are worth drawing. A browser
              renders a picture and a PDF; it renders neither EPS nor a stray
              payload, and putting one in an iframe gave a blank white page
              where a plain sentence belongs — as well as handing a file of
              unknown type to the renderer on Galley's own origin. */}
          {file.type === 'image' ? (
            <img src={api.blobUrl(path, undefined, reloadKey)} alt={path} />
          ) : path.toLowerCase().endsWith('.pdf') ? (
            <iframe className="pdf" src={api.blobUrl(path, undefined, reloadKey)} title={path} />
          ) : (
            <div className="empty small">
              Nothing to show for this one — {file.bytes.toLocaleString()} bytes of{' '}
              {file.type === 'figure' ? 'a figure the browser cannot draw' : 'something that is not text'}.
            </div>
          )}
        </div>
      )}

      <div className="editor-host" style={binary ? { display: 'none' } : undefined}>
        <div ref={setHost} className="cm-host" style={path ? undefined : { display: 'none' }} />
        {!path && (
          <div className="empty">
            Pick a file in the rail to start writing. Select a passage and {agentName}
            can propose a rewrite of just that passage.
          </div>
        )}

        {bubble && bubbleAt && !asking && (
          <button
            className={`ask-bubble${bubbleAt.above ? ' above' : ''}`}
            style={{ top: bubbleAt.top, left: bubble.left }}
            onKeyDown={(e) => {
              if (e.key === 'Escape') dismissBubble()
            }}
            onClick={() => setAsking(true)}
          >
            ask
            <span className="size">· {bubble.size}</span>
          </button>
        )}

        {bubble && popoverAt && asking && (
          <div
            className={`ask-popover${popoverAt.above ? ' above' : ''}`}
            style={{ top: popoverAt.top, left: bubble.left, width: PANEL_WIDTH }}
          >
            <AskPopover
              key={`${bubble.selection.start}:${bubble.selection.end}`}
              selection={bubble.selection}
              size={bubble.size}
              agentName={agentName}
              quickWhy={quickWhy}
              canReplace={!readOnly}
              busy={busy}
              context={around}
              onChat={ask}
              onTake={takeSuggestion}
              onClose={stopAsking}
            />
          </div>
        )}
      </div>
    </div>
  )
}
