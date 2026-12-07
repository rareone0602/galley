/* Typed access to the Galley backend, one module per area of the API.
 *
 * Adding an area is one import and one spread below, plus a new file beside
 * this one; nothing that calls `api.something()` has to know the split exists.
 */
import { branchesApi } from './branches'
import { buildApi } from './build'
import { configApi } from './config'
import { diffApi } from './diff'
import { filesApi } from './files'
import { gitApi } from './git'
import { projectApi } from './project'
import { quickApi } from './quick'
import { sessionsApi } from './sessions'
import { synctexApi } from './synctex'
import { usageApi } from './usage'

export * from './types'
export * from './project'
export { applyOps } from './diff'
export { textDigest } from './files'
export { BASE, HttpError, Unreachable, at, connection, json, qs } from './client'

export const api = {
  ...configApi,
  ...branchesApi,
  ...sessionsApi,
  ...filesApi,
  ...diffApi,
  ...gitApi,
  ...projectApi,
  ...buildApi,
  ...synctexApi,
  ...usageApi,
  ...quickApi,
}
