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
 * The tokenizer attaches the separator before an insertion to the preceding
 * context. Accept that separator with the insertion, preserving other reflow.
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
      if (op.id in edits) return edits[op.id]
      if (accepted.has(op.id)) return op.new
      const next = ops[i + 1]
      if (op.type === 'equal' && next && insertsAsWritten(next, accepted, edits)) {
        return op.old.slice(0, trailingBreakStart(op.old)) + op.new.slice(trailingBreakStart(op.new))
      }
      return op.old
    })
    .join('')
}

function insertsAsWritten(op: DiffOp, accepted: Set<number>, edits: Record<number, string>): boolean {
  return op.type === 'change' && op.old === '' && op.new !== '' && accepted.has(op.id) && !(op.id in edits)
}

/** Scan backward in linear time using the same characters as apply_ops. */
function trailingBreakStart(text: string): number {
  let at = text.length
  while (at > 0 && ' \t\r\n'.includes(text.charAt(at - 1))) at -= 1
  return at
}
