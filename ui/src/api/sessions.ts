import { json, qs } from './client'
import type { Agent, Depth, Selection, Session } from './types'

/** Agent sessions: create one, talk to it, stop it, put its worktree away. */
export const sessionsApi = {
  sessions: () => json<Session[]>('/api/sessions'),
  session: (id: string) => json<Session>(`/api/sessions/${id}`),
  createSession: (prompt: string, selection?: Selection, provider?: Agent, depth?: Depth) =>
    json<Session>('/api/sessions', {
      method: 'POST',
      body: JSON.stringify({ prompt, start: true, selection, provider, depth }),
    }),
  /** Say something to a chat. Mid-turn, Claude is told after its current
   *  step ("steered"); Codex is stopped and starts again ("interrupted"). */
  message: (id: string, text: string) =>
    json<{ ok: boolean; how: 'started' | 'steered' | 'interrupted' }>(`/api/sessions/${id}/message`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),
  /** Fold the conversation so far into a summary the session goes on from. */
  compact: (id: string) =>
    json<{ ok: boolean }>(`/api/sessions/${id}/compact`, { method: 'POST' }),
  stopSession: (id: string) =>
    json<{ ok: boolean }>(`/api/sessions/${id}/stop`, { method: 'POST' }),
  /** Delete a chat: its conversation, its checkout, and — unless asked to
   *  keep it — its branch. */
  removeSession: (id: string, keepBranch = false) =>
    // Spelled out: `qs` drops a false, and the server's default keeps the branch.
    json<{ ok: boolean }>(`/api/sessions/${id}${qs({ keep_branch: keepBranch ? 'true' : 'false' })}`, {
      method: 'DELETE',
    }),
}
