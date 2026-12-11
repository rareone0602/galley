import { at, getRoute, postRoute, qs } from './client'
import type { BuildStatus } from './contract'

/** latexmk and latexdiff. Both are started and then polled: a real paper takes
 *  tens of seconds, and latexdiff takes minutes. Every route answers with the
 *  stamped `BuildStatus`, so a branch's build carries its own revision. */
export const buildApi = {
  /** `auto` says the build was not asked for by a press: a save set it off.
   *  It changes nothing about the build; it is there so the usage log can
   *  answer whether building on save earns its place. */
  compile: (branch?: string, auto = false): Promise<BuildStatus> =>
    postRoute('/api/compile', { auto, ...(branch ? { branch } : {}) }),
  compileStatus: (branch?: string): Promise<BuildStatus> =>
    getRoute('/api/compile', branch ? { branch } : {}),
  review: (branch: string): Promise<BuildStatus> => postRoute('/api/review', { branch }),
  reviewStatus: (branch: string): Promise<BuildStatus> => getRoute('/api/review', { branch }),
  pdfUrl: (branch: string | null, review: boolean, stamp: number) =>
    at('/api/pdf' + qs({ branch, review, t: stamp })),
}
