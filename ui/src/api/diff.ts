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
  return ops
    .map((op, i) => {
      const edit = edits[op.id]
      if (edit !== undefined) {
        return edit !== op.new && takesSeparator(op, accepted, edits) ? leadingGap(op.new) + edit : edit
      }
      if (accepted.has(op.id)) return op.new
      const next = ops[i + 1]
      if (op.type === 'equal' && next && takesSeparator(next, accepted, edits)) {
        return op.old.slice(0, trailingBreakStart(op.old)) + op.new.slice(trailingBreakStart(op.new))
      }
      return op.old
    })
    .join('')
}

const GAP = ' \t\r\n'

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
