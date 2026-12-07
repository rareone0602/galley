import { json, qs } from './client'
import type { Branch } from './types'

/** The work you could review, whoever wrote it. */
export const branchesApi = {
  branches: () => json<Branch[]>('/api/branches'),
  /** A branch left behind by a chat that is gone. A chat's own goes with the chat. */
  removeBranch: (branch: string) =>
    json<{ ok: boolean }>(`/api/branches${qs({ branch })}`, { method: 'DELETE' }),
}
