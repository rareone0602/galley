import { json, qs } from './client'
import type { DiffOp, Diff } from './types'

/** The merge pane: what a branch changed, sentence by sentence. */
export const diffApi = {
  async diff(branch: string, path?: string): Promise<Diff> {
    const body = await json<Diff>('/api/diff' + qs({ branch, path }))
    // A one-file review skips the overview that labels non-editable files.
    const [only] = body.files
    if (body.files.length === 1 && only && !only.editable && 'read_only_reason' in only &&
      typeof only.read_only_reason === 'string') {
      throw new Error(only.read_only_reason)
    }
    return body
  },
}

/** The whole file, as your choices make it.
 *
 * Three ways a change can end up: your wording (the default), theirs
 * (accepted), or something you typed yourself, which beats both.
 *
 * An insertion's separator may span the preceding context and the inserted
 * text. Save it with an acceptance or a rewrite that supplies no separator.
 *
 * This is the client half of a pair — `galley.segment.diff.apply_ops` is the
 * server half, and `tests/test_diff.py` pins them against each other.
 */
export function applyOps(
  ops: DiffOp[],
  accepted: Set<number>,
  edits: Record<number, string> = {},
): string {
  const parts: string[] = []
  let previous: DiffOp | undefined
  for (const [i, op] of ops.entries()) {
    const edit = edits[op.id]
    const next = ops[i + 1]
    let text: string
    if (edit !== undefined) {
      text = edit !== op.new && takesSeparator(op, accepted, edits) ? leadingGap(op.new) + edit : edit
    } else if (accepted.has(op.id)) {
      text = op.new
    } else if (op.type === 'equal' && next && takesSeparator(next, accepted, edits)) {
      text = op.old.slice(0, trailingBreakStart(op.old)) + op.new.slice(trailingBreakStart(op.new))
    } else {
      text = op.old
    }

    if (!text) continue
    // Check both edges of a rewrite against the text actually being saved.
    // Indentation alone cannot terminate a LaTeX comment.
    const left = parts.at(-1)
    if (previous && left && (edits[previous.id] !== undefined || edit !== undefined) &&
        openComment(left) && !/^[ \t]*[\r\n]/.test(text)) {
      if (previous.type === 'equal') parts[parts.length - 1] = left.slice(0, trailingBreakStart(left))
      parts.push(commentBreak(previous, op, parts.at(-2) ?? ''))
    }
    parts.push(text)
    previous = op
  }
  return parts.join('')
}

const GAP = ' \t\r\n'

/** An unescaped percent on the final line consumes whatever follows. */
function openComment(text: string): boolean {
  let i = Math.max(text.lastIndexOf('\r'), text.lastIndexOf('\n')) + 1
  while (i < text.length) {
    if (text[i] === '%') return true
    // Skip escaped pairs, including a backslash escaping another one.
    i += text[i] === '\\' ? 2 : 1
  }
  return false
}

/** Prefer the comment's own terminator, then the adjacent line ending. */
function commentBreak(left: DiffOp, right: DiffOp, before: string): string {
  for (const text of [left.new, before]) {
    const i = Math.max(text.lastIndexOf('\r'), text.lastIndexOf('\n'))
    if (i >= 0) return text.slice(i - 1, i + 1) === '\r\n' ? '\r\n' : text.charAt(i)
  }
  return /\r\n?|\n/.exec(right.new)?.[0] ?? '\n'
}

function isInsertion(op: DiffOp): boolean {
  return op.type === 'change' && op.old === '' && op.new !== ''
}

function takesSeparator(op: DiffOp, accepted: Set<number>, edits: Record<number, string>): boolean {
  if (!isInsertion(op)) return false
  const edit = edits[op.id]
  if (edit === undefined) return accepted.has(op.id)
  // An unchanged proposal (even a blank line) saves exactly like acceptance.
  return edit === op.new || (edit !== '' && !GAP.includes(edit.charAt(0)))
}

/** Keep the inherited separator outside the draft so typed whitespace stays explicit. */
export function proposalSeed(op: DiffOp): string {
  return isInsertion(op) ? op.new.slice(leadingGap(op.new).length) || op.new : op.new
}

function leadingGap(text: string): string {
  let at = 0
  while (at < text.length && GAP.includes(text.charAt(at))) at += 1
  return text.slice(0, at)
}

/** Scan backward in linear time using the same characters as apply_ops. */
function trailingBreakStart(text: string): number {
  let at = text.length
  while (at > 0 && GAP.includes(text.charAt(at - 1))) at -= 1
  return at
}
