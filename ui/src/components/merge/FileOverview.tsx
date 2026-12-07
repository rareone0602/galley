import type { FileDiff } from '../../api'
import { changesIn, tally, type Decisions } from './decisions'

/**
 * What a branch touched, before you read a word of it.
 *
 * A session usually changes one file and you go straight to the sentences. A
 * branch another agent worked on for an afternoon is a different animal: the
 * one that prompted this screen moved 1,537 lines across ten files, which is
 * more decisions in one sitting than this workbench had seen in a month. Met
 * one sentence at a time, that is not a review, it is an endurance test.
 *
 * So: the files first, how much moved in each, and the two answers you can give
 * to a whole file without reading it — take theirs, or keep mine. Those are the
 * same decisions the pane records one at a time, so they undo the same way and
 * nothing is written until Save. A passage you already rewrote is left alone.
 *
 * The bar is the size of the change, not its importance. It is there so a
 * 421-line cut does not look like a typo fix in a list of ten rows.
 */
export default function FileOverview({
  files,
  decisions,
  theirs,
  onOpen,
  onAnswerAll,
}: {
  files: FileDiff[]
  decisions: Decisions
  /** Whoever wrote the other side, for the buttons to name. */
  theirs: string
  onOpen: (at: number) => void
  onAnswerAll: (path: string, kind: 'theirs' | 'keep') => void
}) {
  const widest = Math.max(1, ...files.map((f) => (f.added ?? 0) + (f.removed ?? 0)))

  return (
    <div className="overview">
      <div className="overview-head">
        <h2>{files.length} files changed</h2>
        <p className="muted small">
          Open one to decide it sentence by sentence, or decide a whole file here. Nothing is
          written to your files until you apply.
        </p>
      </div>

      <div className="overview-list">
        {files.map((file, at) => {
          const counts = tally(changesIn(file), decisions[file.path] ?? {})
          const moved = (file.added ?? 0) + (file.removed ?? 0)
          const settled = counts.total > 0 && counts.open === 0
          return (
            <div key={file.path} className={`orow${settled ? ' done' : ''}`}>
              <button className="oname" onClick={() => file.editable && onOpen(at)} title={file.path}>
                {/* The name first, then where it lives. Ten files from one
                    paper share a directory and differ in the last word, and
                    trimming the end of the whole path hides exactly that. */}
                <span className="path">
                  <span className="base">{file.path.split('/').pop()}</span>
                  {file.path.includes('/') && (
                    <span className="dir">{file.path.slice(0, file.path.lastIndexOf('/'))}</span>
                  )}
                </span>
                <span className="lines">
                  {file.added !== null && <span className="plus">+{file.added}</span>}
                  {file.removed !== null && <span className="minus">−{file.removed}</span>}
                </span>
                <span className="bar" title={`${moved} lines moved`}>
                  <span className="fill" style={{ width: `${Math.round((moved / widest) * 100)}%` }} />
                </span>
              </button>

              {/* The same two marks the gutter uses for a single sentence, so
                  answering a whole file is visibly the same gesture as
                  answering one — and so a real path like
                  `publications/paper/iclr27/sections/appendix.tex` still fits
                  on the row it belongs to. */}
              <div className="oacts">
                {file.deleted ? (
                  <span className="note gone" title={`${theirs} deleted this file`}>
                    they deleted it — deleting yours is the rail's job
                  </span>
                ) : !file.editable ? (
                  <span className="note">not text</span>
                ) : (
                  <>
                    {file.yours_moved && (
                      <span
                        className="both"
                        title="you have changed this file too since they forked — taking theirs will replace what you wrote"
                      >
                        ●
                      </span>
                    )}
                    <span className="state">
                      {settled ? `${counts.taken}✓ ${counts.rewritten}✎ ${counts.kept}✗` : `${counts.open} to go`}
                    </span>
                    <button
                      className="take"
                      onClick={() => onAnswerAll(file.path, 'theirs')}
                      title={`Accept all of ${theirs}'s changes in this file`}
                    >
                      ✓
                    </button>
                    <button
                      className="take keep"
                      onClick={() => onAnswerAll(file.path, 'keep')}
                      title="Reject all of its changes in this file"
                    >
                      ✗
                    </button>
                  </>
                )}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
