import { AGENT_NAMES, type Agent, type Config, type Depth } from '../../api'
import Composer from './Composer'

/** What an agent may do on this machine, in one sentence you can act on. */
function shellSentence(config: Config, agent: Agent): string {
  const name = AGENT_NAMES[agent]
  switch (config.shell) {
    case 'off':
      return `${name} cannot run commands here; it reads and edits files.`
    case 'full':
      return `${name} can run commands with your permissions.`
    case 'sandboxed':
      return `${name} can run commands, and they can write only inside its copy.`
    default:
      return agent === 'codex'
        ? 'Codex can run commands in its sandbox, which lets them write only inside its copy.'
        : 'Claude can run commands on this computer with your permissions. A reviewer model checks each one against what you asked before it runs; that is a safeguard, not a sandbox.'
  }
}

/**
 * The start of a chat: what will happen, and the box to say what you want.
 *
 * A chat is one conversation and one copy of the paper. The agent works in
 * the copy, so nothing it does touches your files; when it is done you read
 * its changes and take the ones you want. That is the whole model, and this
 * is the one place it is said before it matters.
 */
export default function NewChat({
  config,
  agent,
  onAgent,
  depth,
  onDepth,
  onStart,
}: {
  config: Config
  agent: Agent
  onAgent: (agent: Agent) => void
  /** How big the job is, which is how long you are prepared to wait. */
  depth: Depth
  onDepth: (depth: Depth) => void
  onStart: (prompt: string) => Promise<void>
}) {
  const name = AGENT_NAMES[agent]
  const cannot = config.providers[agent]
  return (
    <div className="chat">
      <div className="log-scroll grow">
        <div className="log new-chat">
          <p>Ask {name} to do something with the paper.</p>
          <p className="muted">
            It works on its own copy, so your files do not change while it works. When it has
            finished, you review what it changed and accept what you want.
          </p>
          <p className="muted">{shellSentence(config, agent)}</p>
          <p className="muted">
            For the wording of one passage, select it in the editor instead: a suggestion there
            takes about a second and needs no review.
          </p>
        </div>
      </div>
      <Composer
        autoFocus
        placeholder={`What should ${name} do?`}
        sendLabel="start"
        disabled={cannot !== null}
        disabledWhy={cannot}
        onSend={onStart}
        before={
          <>
          {agent === 'claude' && (
            <div className="seg" role="radiogroup" aria-label="How big a job">
              <button
                role="radio"
                aria-checked={depth === 'light'}
                className={depth === 'light' ? 'on' : ''}
                title={`${config.light_model}, without the long think. For a change you can say in a line and check at a glance.`}
                onClick={() => onDepth('light')}
              >
                light
              </button>
              <button
                role="radio"
                aria-checked={depth === 'thorough'}
                className={depth === 'thorough' ? 'on' : ''}
                title={`${config.agent_model}, thinking first. For work you will read carefully.`}
                onClick={() => onDepth('thorough')}
              >
                thorough
              </button>
            </div>
          )}
          <div className="seg" role="radiogroup" aria-label="Which agent">
            {(Object.keys(AGENT_NAMES) as Agent[]).map((one) => (
              <button
                key={one}
                role="radio"
                aria-checked={agent === one}
                className={agent === one ? 'on' : ''}
                disabled={config.providers[one] !== null}
                title={config.providers[one] ?? undefined}
                onClick={() => onAgent(one)}
              >
                {AGENT_NAMES[one]}
              </button>
            ))}
          </div>
          </>
        }
      />
    </div>
  )
}
