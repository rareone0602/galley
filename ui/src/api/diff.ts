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
 * This is the client half of a pair — `galley.segment.diff.apply_ops` is the
 * server half, and `tests/test_diff.py` pins them against each other.
 */
export function applyOps(
  ops: DiffOp[],
  accepted: Set<number>,
  edits: Record<number, string> = {},
): string {
  return ops
    .map((op) => {
      if (op.id in edits) return edits[op.id]
      // Equal context may have been rewrapped without an approval.
      return accepted.has(op.id) ? op.new : op.old
    })
    .join('')
}
