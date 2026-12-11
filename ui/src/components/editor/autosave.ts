import { HttpError, api, textDigest } from '../../api'
import { record } from '../../usage'
import { type SaveStatus, bufferFor, updateBuffer } from './buffers'
import { asDiskText, lineBreakOf, sameText } from './diskText'

/* Typing is saving.
 *
 * There is no Save button to forget. What you type is written to disk a moment
 * after you stop, and at once when you leave the file, the tab or the page,
 * so the file on disk, the PDF built from it and the text a quick action reads
 * are always the text on your screen. A Save button made those three quietly
 * differ, and the difference only showed when you went looking for a change
 * that was not there.
 *
 * Writes stay guarded: each one says which version of the file it was based
 * on, and the server refuses it if something else — a review you accepted,
 * another program — wrote the file since. Then the bar asks which to keep,
 * and nothing more is written until you say.
 *
 * Module-level, like the buffers, because a write must still land after the
 * editor that started it has gone: you typed, and opened the git tab within
 * the second.
 */

/** How long after the last keystroke the file is written. */
export const SAVE_DELAY = 700

export type SaveHooks = {
  /** The text the file should hold now: the editor's, while it is showing
   *  the file, else the buffer's. */
  text: (rel: string) => string | undefined
  status: (rel: string, status: SaveStatus) => void
  saved: (rel: string) => void
}

/** The editor that is on screen, or was last. Kept after it unmounts, so a
 *  write still in the air reports to someone. */
let hooks: SaveHooks = {
  text: (rel) => bufferFor(rel)?.state.doc.toString(),
  status: () => {},
  saved: () => {},
}

export function attach(next: SaveHooks): void {
  hooks = next
}

const timers = new Map<string, number>()
/** One write per file at a time, so two writes cannot land out of order. */
const queue = new Map<string, Promise<void>>()

/** Write this file a moment from now, unless asked again before then. */
export function schedule(rel: string, delay = SAVE_DELAY): void {
  window.clearTimeout(timers.get(rel))
  timers.set(rel, window.setTimeout(() => void flush(rel), delay))
}

/** Write it now. Resolves when everything typed so far is on disk, or has
 *  failed and said why. */
export function flush(rel: string): Promise<void> {
  window.clearTimeout(timers.get(rel))
  timers.delete(rel)
  const next = (queue.get(rel) ?? Promise.resolve()).then(() => write(rel))
  queue.set(rel, next)
  return next
}

/** Every file with a write waiting. */
export function flushAll(): Promise<void> {
  return Promise.all([...timers.keys()].map(flush)).then(() => {})
}

function report(rel: string, patch: Partial<SaveStatus>): SaveStatus | undefined {
  const buffer = bufferFor(rel)
  if (!buffer) return undefined
  const status = { ...buffer.status, ...patch }
  updateBuffer(rel, { status })
  hooks.status(rel, status)
  return status
}

async function write(rel: string): Promise<void> {
  const buffer = bufferFor(rel)
  // Read-only is not just a missing button: a figure's buffer is the empty
  // string, a truncated file's is its front, a non-UTF-8 one's is U+FFFD over
  // the real bytes. And after "changed on disk" nothing is written until you
  // have said which version to keep.
  if (!buffer || !buffer.meta.editable || buffer.status.changedOnDisk) return
  const text = hooks.text(rel)
  if (text === undefined) return
  if (sameText(text, buffer.saved)) {
    if (buffer.status.dirty || buffer.status.failed) report(rel, { dirty: false, failed: null })
    return
  }
  report(rel, { saving: true })
  // Written with the file's own line breaks: the editor's are all "\n".
  const out = asDiskText(text, lineBreakOf(buffer.saved))
  try {
    const res = await api.writeFile(rel, out, await textDigest(buffer.saved))
    // Typing carries on during the write; anything after `text` is still to go.
    const now = hooks.text(rel) ?? text
    updateBuffer(rel, { saved: out, diskText: null })
    record('file.save', { path: rel, bytes: res.bytes })
    report(rel, {
      dirty: now !== text,
      saving: false,
      failed: null,
      savedAt: Date.now(),
      savedBytes: res.bytes,
    })
    hooks.saved(rel)
    if (now !== text) schedule(rel)
  } catch (e) {
    if (e instanceof HttpError && e.status === 409) {
      // Something else wrote the file. Fetch what it wrote, so "use the disk
      // version" has something to put in.
      const disk = await api.file(rel).then((body) => body.content, () => null)
      updateBuffer(rel, { diskText: disk })
      report(rel, { saving: false, changedOnDisk: true, failed: null })
    } else {
      report(rel, { saving: false, failed: e instanceof Error ? e.message : String(e) })
    }
  }
}

/* Leaving the page or switching to another window: write what is waiting
 * now rather than in a moment that may never come. */
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') void flushAll()
  })
}
