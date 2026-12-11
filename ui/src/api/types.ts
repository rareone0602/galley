import type { components } from './schema'

// Every shape here matches a route in galley/routes/; nothing is invented on
// the client. One file so a new area can read the shared vocabulary without
// importing a sibling's module.

export type WordSpan = { op: 'same' | 'del' | 'ins'; text: string }

export type DiffOp = {
  id: number
  type: 'equal' | 'change'
  old: string
  new: string
  old_words: WordSpan[]
  new_words: WordSpan[]
  kinds: string[]
}

export type FileDiff = {
  path: string
  ops: DiffOp[]
  changes: number
  /** Lines, as git counts them. The pane counts sentences; the file list shows
   *  how much moved, which is what you triage on. Null for a binary file. */
  added: number | null
  removed: number | null
  /** They deleted this file. It is named rather than offered as sentences:
   *  taking "every sentence replaced by nothing" would empty your copy. */
  deleted: boolean
  /** There is text here to compare. A figure that changed is not reviewable. */
  editable: boolean
  /** You changed this file too, after they forked. Taking theirs on a passage
   *  you have since rewritten is the one way this pane can lose your work. */
  yours_moved: boolean
  /** What must still be on disk for Save to be allowed to write it. */
  sha: string
}

export type Diff = {
  branch: string
  /** What sort of branch it is, as the backend names it. */
  kind: string
  label: string
  base: string
  /** Moves when the branch does. The rail polls it; the pane compares. */
  state: string
  files: FileDiff[]
}

/** A branch or worktree you can review, as `/api/branches` lists it. */
export type Branch = components['schemas']['BranchSummary']

/** One entry in the project rail. Folders carry children; files do not. */
export type TreeNode = {
  name: string
  path: string
  type: 'dir' | 'tex' | 'text' | 'image' | 'figure' | 'binary'
  children?: TreeNode[]
}

/** A file as the editor gets it.
 *
 * `content` is null for anything with no text in it — a picture, a figure, a
 * payload. `editable` is the one to obey before writing: a file can be
 * perfectly readable and still not safe to save, because Galley read only the
 * front of it or because its bytes are not UTF-8. `bytes` is always the size
 * on disk, which is not the length of `content` when `truncated`. */
export type FileBody = {
  path: string
  type: TreeNode['type']
  content: string | null
  bytes: number
  /** Too big to open whole: `content` is the first part of it. */
  truncated: boolean
  /** Null when there is no text at all. */
  encoding: 'utf-8' | 'unknown' | null
  editable: boolean
  /** The revision this text was read at, when the backend reports one. A
   *  quick action is pinned to it, so a proposal made against it can be
   *  refused if the passage has moved since. Not in the locked Phase 1
   *  contract: proposed to the backend branch. */
  rev?: string | null
}

/** A block you highlighted, and where in the file it came from. */
export type Selection = { path: string; start: number; end: number; text: string }

/** Where a point on the printed page came from. `line` is 1-based. */
export type SourceLocation = { path: string; line: number; in_project: boolean }

/** A rectangle on one page, in big points from that page's top-left corner —
 *  the same measure a double-click on the PDF sends back the other way. */
export type PageArea = { page: number; x: number; y: number; width: number; height: number }

/** Where a source line ended up in print. `line` is the line that was actually
 *  found: it differs from `asked_line` when the line you asked about printed
 *  nothing and the search fell forward to the next one that did. */
export type SourceView = {
  path: string
  asked_line: number
  line: number
  fell_forward: boolean
  areas: PageArea[]
}

export type GitStatus = {
  branch: string
  head: string | null
  clean: boolean
  files: { path: string; index: string; worktree: string }[]
  worktrees: { path: string; branch: string }[]
  log: { sha: string; author: string; ts: number; subject: string }[]
  publish: {
    branch: string
    on_main: boolean
    clean: boolean
    remote: string
    remote_branch: string
    /** Where the remote stands, read locally: `ready` means we hold a ref for
     *  its branch and the counts are real, `unpushed` that this machine has
     *  never seen that branch on it, `no_remote` that git has no remote by
     *  that name — ordinary for a new project. */
    state: 'ready' | 'unpushed' | 'no_remote'
    /** Why Sync cannot run right now, or null when it can. The backend owns
     *  this sentence: pressing Sync would refuse with exactly these words. */
    blocked: string | null
    ahead: number | null
    behind: number | null
    conflicts: string[]
  }
}

export type Config = {
  paper_repo: string
  /** Null when the project has no companion codebase, which is the usual case. */
  code_mirror: string | null
  main_branch: string
  main_tex: string
  /** Whether `main_tex` is really there. Everything LaTeX — the PDF, SyncTeX,
   *  `\cite` completion — is hidden rather than offered when it is not. */
  builds_pdf: boolean
  /** `remote/branch`, the place Sync pushes to. */
  publish: string
  /** The hub that started this Galley, or null when it was started alone. */
  hub: string | null
  /** The file the editor starts on, or null when nothing obvious is there. */
  opens: string | null
  /** Which machine this Galley runs on: `user@hostname`. */
  where: string
  /** Why the quick actions on a selection cannot run here, or null when
   *  they can. */
  quick: string | null
  latexdiff: boolean
  /** Whether Galley keeps a local record of how you use it. Never leaves this
   *  machine; `[usage] enabled` in the config is the switch. */
  usage: boolean
  bind: string
}

export type SyncResult = {
  ok: boolean
  step: string
  message: string
  conflicts: string[]
  pushed: boolean
}
