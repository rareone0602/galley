import { json } from './client'
import type { Branch } from './types'

/** The branches and worktrees you could review, whoever wrote them. */
export const branchesApi = {
  branches: () => json<Branch[]>('/api/branches'),
}
