import { json } from './client'

/** One open shell, as the server lists them. Shells run in the paper's own
 *  repository. */
export type TerminalRow = { id: string; cwd: string; started_at: number }

/** The shells the server is keeping, so the dock can reattach to them. */
export const terminalsApi = {
  terminalTicket: () => json<{ ticket: string }>('/api/terminal/ticket', { method: 'POST' }).then((r) => r.ticket),
  terminals: () => json<{ terminals: TerminalRow[] }>('/api/terminals').then((r) => r.terminals),
}
