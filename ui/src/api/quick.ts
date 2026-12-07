import { json, reach } from './client'

/** One open shell, as the server lists them. */
export type TerminalRow = { id: string; cwd: string; session_id: string | null; started_at: number }

/** What a small ask is about: the passage, and the text on either side. */
export type Passage = { path: string; text: string; before: string; after: string }

/**
 * The small things: a suggestion in the editor, and the list of shells.
 *
 * A suggestion is a passage and an instruction, answered by a fast model with
 * no tools and no branch, streamed back a few words at a time. `thread` in the
 * answer continues the same conversation, so "shorter" refines the last one.
 */
export const quickApi = {
  terminals: () => json<{ terminals: TerminalRow[] }>('/api/terminals').then((r) => r.terminals),

  /** The ask box has opened: start the CLI now, so the ask does not wait for it. */
  warmQuick: () => void json('/api/quick/warm', { method: 'POST' }).catch(() => {}),

  closeQuick: (thread: string) => void json(`/api/quick/${thread}/close`, { method: 'POST' }).catch(() => {}),

  /** Ask, and hear the answer as it is written. Resolves with the thread to
   *  continue; rejects with what went wrong. */
  async quick(
    ask: { instruction: string; passage?: Passage; thread?: string },
    onText: (piece: string) => void,
    signal?: AbortSignal,
  ): Promise<{ thread: string; seconds: number }> {
    const res = await reach('/api/quick', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(ask),
      signal,
    })
    if (!res.ok || !res.body) {
      let detail = res.statusText
      try {
        detail = (await res.json()).detail ?? detail
      } catch {
        /* not JSON; the status line will do */
      }
      throw new Error(detail)
    }
    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffered = ''
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffered += decoder.decode(value, { stream: true })
      let end: number
      while ((end = buffered.indexOf('\n\n')) >= 0) {
        const line = buffered.slice(0, end)
        buffered = buffered.slice(end + 2)
        if (!line.startsWith('data: ')) continue
        const event = JSON.parse(line.slice(6))
        if (event.text) onText(event.text)
        if (event.error) throw new Error(event.error)
        if (event.done) return { thread: event.thread, seconds: event.seconds }
      }
    }
    throw new Error('the answer stopped before it was finished')
  },
}
