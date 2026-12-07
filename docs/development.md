# Working on Galley

Everything you need to change Galley and know you have not broken it. If you
are here to *use* Galley, the `README.md` is shorter.

---

## Four commands

```bash
./run.sh        # Galley, for real. One port, the built UI, no reloading.
./dev.sh        # Galley, while you are changing it. Two servers, hot reload.
./check.sh      # Everything that can be checked without a browser.
./probe/run.sh  # And the part that needs one: a real browser, driven.
```

**`./run.sh`** starts the backend on the port in your config (8124 by default).
The backend serves `ui/dist`, so the UI is whatever you last built. This is the
one to run from tmux and leave running.

**`./dev.sh`** starts two servers instead. Vite serves the UI from source on
`http://127.0.0.1:5173` and forwards every `/api` request to the backend, which
restarts by itself when a Python file changes. Edit a component and the running
page swaps it in — no build, no reload, and the file you had open stays open.
**Open 5173, not 8124**, or you are looking at the old build. Ctrl-C stops both.

**`./check.sh`** runs the backend tests, then TypeScript, then a production
build, in the order that fails fastest. Run it before you commit. What it
cannot tell you is whether anything *works*.

**`./probe/run.sh`** is that part. It builds the UI, makes a throwaway project
under `$TMPDIR`, serves it on 8127, and drives a headless Chromium through it,
printing one line per thing you should be able to see. Run it after any change
to `ui/`. It never opens the real paper. See "Verifying UI work" below.

First time on a machine:

```bash
cp galley.example.toml galley.local.toml    # then edit [paths] paper_repo
uv sync --extra dev
(cd ui && npm install)
```

If `run.sh` starts building a virtualenv inside `$HOME` on a machine where that
is wrong, you are missing `run.env` — copy `run.env.example` and fill it in. It
is gitignored, and it is the only file that knows anything about your box.

---

## Where things live

```
galley/
  __main__.py      the `galley` command: serve, --reload, `galley usage`
  app.py           composes the app; mounts ui/dist last so it cannot shadow /api
  config.py        galley.local.toml -> a frozen Config
  db.py            SQLite: sessions, events, usage
  bus.py           in-process pub/sub, so one agent reaches every open tab
  hub.py           every repository on the machine under /p/<name>/, other machines' hubs under /m/<host>/
  loopback.py      who Galley answers to: the origin check and the host check
  routes/          one module per area of the API + deps.py, the shared object
  services/        the work itself: agent, quick (a suggestion in the editor), terminal, git, latex…
  segment/         sentence-granular LaTeX diffing
ui/src/
  App.tsx          the shell: panels, what is open in the middle, keyboard
  api/             one module per area, composed into one `api` object
  components/      one file per pane, with sub-folders where a pane grew parts
  editor/          languages and completion for CodeMirror
  styles/          one file per area, imported in cascade order by index.css
tests/             behavioural tests for the backend
probe/             the browser probe: fixture.py, drive.py, run.sh; latency.py times a key and a request
```

---

## The seams

Each of these is a place where adding something is one or two lines and nothing
else has to change. They are the reason several people (or agents) can work on
Galley at once without colliding.

| To add… | Do this | And that is all |
|---|---|---|
| **an API area** | a module in `galley/routes/` with `register(app, deps)`, then import it and list it in `AREAS` | `galley/routes/__init__.py`, 2 lines |
| **a client for it** | a module in `ui/src/api/` exporting `somethingApi`, then import and spread it | `ui/src/api/index.ts`, 2 lines |
| **anything a route needs** | a method or field on `Deps` | `galley/routes/deps.py` |
| **a WebSocket** | a route that calls `local_origin(ws.headers)` before `accept()`; the hub passes it through under `/p/<name>/` with nothing to add | `galley/routes/terminal.py` is the example |
| **a stylesheet** | a file in `ui/src/styles/`, then one `@import` in cascade order | `ui/src/styles/index.css`, 1 line |
| **a usage kind** | one `Kind(name, asks)` in `KINDS` | `galley/services/usage.py`. The vocabulary is closed on purpose: an unknown kind is refused and named back to the browser |
| **a language for the editor** | one entry in `BY_EXTENSION` or `BY_FILENAME` | `ui/src/editor/languages.ts` |
| **a preview for a kind of file** | a component in `ui/src/components/preview/`, one entry in `BY_EXTENSION`, one branch in `PreviewPane` | `ui/src/components/preview/kinds.ts` + `PreviewPane.tsx` |
| **a habit for the agent** | a folder with a `SKILL.md` under `galley-skills/skills/` | nothing else; restart Galley. See the README there |
| **a house style the agent must follow** | a `CLAUDE.md` in the paper repository | nothing in Galley. `setting_sources=["project"]` and a cwd inside the worktree mean the project's own file is read every turn, and Galley stays project-agnostic |

`Deps` is the object every route area receives — config, database, bus, agents,
the work table — plus the few questions more than one area asks
(`require_session`, `source_for`, `repo_for`, `tree_for`, `pdf_path`,
`read_working`, `note`). If two areas need the same helper, it goes there rather
than being imported sideways.

**Which key does a route take?** The one matching the question it asks. *Which
checkout* — a diff, a build, the PDF, the marked-up review, SyncTeX — takes
`branch`, resolved through `Deps.source_for`. *Which conversation* — the chat,
a message, stop, compact, remove — takes `session_id`. A session is a branch
with a conversation attached, so it has both; nothing else does, and a route
that takes both is a route that has not decided what it is for.

---

## Things that will cost you an afternoon

**The guard is a `PreToolUse` hook, and it has to be.** `can_use_tool` is the
SDK's replacement for the interactive permission prompt, so it is consulted
*only* for calls that would otherwise prompt — reads, a bare `echo`, and every
`Agent` spawn are approved by the CLI's own rules before it is asked. A helper
started a second helper that way with the rule forbidding it sitting there,
unconsulted. `decide()` in `galley/services/agent.py` owns the rule; the hook
and the callback both ask it. If you add a tool or a tier, change `decide`.

**The sandbox can be off while it says it is on.** On Linux Claude Code's
sandbox needs `bubblewrap` and `socat`. Without them it prints one warning and
runs every command unsandboxed — found on this machine, where `socat` is
missing. `sandbox_problem()` in `galley/services/agent.py` checks for both and
refuses a sandboxed Claude turn instead; the config route shows the same
sentence beside the disabled choice. Codex's own sandbox needs nothing extra.

With both installed it can still fail the other way: on Ubuntu 24.04 and later
AppArmor restricts unprivileged user namespaces
(`kernel.apparmor_restrict_unprivileged_userns = 1`). Bubblewrap starts, but
Claude Code's seccomp step needs a second namespace inside it, and every
command fails with "nested userns is capability-restricted" before it runs.
That is safe but useless, so `sandbox_problem()` reads the knob and refuses
too. The same error appears for any sandbox nested inside another one, which
includes running Galley from a sandboxed Claude Code shell.

That is why the default shell is `auto`: Claude runs unsandboxed, in
`permission_mode="auto"`, and each command is judged by Claude Code's
classifier after Galley's guard (a PreToolUse hook, so it is asked first) has
let it through. The classifier judges against what the session was asked, so a
destructive command the prompt names outright is allowed; it is there for
overreach, not as a ban list. Its refusals reach the log as
`permission_denials` on the turn's `result` event. Codex has no classifier,
so `auto` means `workspace-write` for Codex (`effective_shell`).

**Codex has no hook.** Claude's guard sees every tool call; Codex runs as
`codex exec --json` and Galley only reads what it did. What confines it is its
sandbox (`workspace-write`, with `[paths] writable` as `writable_roots`), and the
rules travel in front of the first prompt of each thread, because Codex has no
appended system prompt. `/tmp` and `$TMPDIR` stay writable in both sandboxes.
`services/codex.py` owns the command line and the event translation; the event
shapes in `tests/test_codex.py` are copied from a real run.

**Name the tools, or the model has no Grep.** Left unset, the CLI's default
tool set is some thirty tools with `Grep` and `Glob` *not* among them — they sit
behind a `ToolSearch` loader, which the guard refuses. One real session
searched the paper with `Read` alone that way. `tool_surface()` in
`galley/services/agent.py` is passed as `tools=` and is exactly what `decide`
allows; add a tool to one of the four sets and both the offer and the guard
change together. The cheap way to see what the model is actually offered is the
`init` system message's `tools` list.

**A symlink resolves outside whatever `add_dirs` granted.** Granting the
codebase does not grant the outputs it points at: `data -> /scratch/datasets/x`
leaves the agent refused on every read through it, silently, with nothing in
the log that names the reason. `[paths] artefacts` is the list for those, and
`Paths.readable` is its one owner — `add_dirs` and the sentence the agent is
told about its surroundings both come from there, so it cannot be told to read
somewhere it cannot reach.

**A reload is not an edit, and the editor has to be told.** CodeMirror's update
listener sees a document change and Galley reads it as your typing, attributed
to whichever file the editor is on. A whole-document replacement — a file
re-read after a merge, or *Reload* — is also a document change, and it can
carry one file's text into a view whose owner has moved on to another. Every
such dispatch carries the `RELOADING` annotation and the dirty tracker skips
it. Without that, a file you saved and left comes back marked unsaved: a dot in
the rail, "leave site?" on every close, and a rename or delete refused until
you save it again.

**Stop was never the thing that leaks a CLI process.** Cancelling the turn's
task raises inside the SDK's own `await`, so its teardown runs there. What
leaks is an exception in `_run`'s *body*: an `async for` does not close its
iterator when the body raises, and the generator then waits on the garbage
collector while the subprocess keeps spending. Hence `contextlib.aclosing`. If
you write a test for this, write it through a failure; a test through the
button passes either way and proves nothing.

**Restarting takes two Ctrl-C while a tab is open.** The chat pane holds an
SSE stream open, and uvicorn's graceful shutdown waits for it — "Waiting for
connections to close" — for as long as the browser keeps it. The second Ctrl-C
forces the quit; the text you typed after the first one was discarded with it,
so type `uv run galley` again.

**Never export `ANTHROPIC_API_KEY`.** The Agent SDK's child process inherits it
and bills the API per token instead of using your Claude subscription. Galley
strips it at spawn (`config.child_env`) and refuses to start if it finds one in
its own environment. `run.sh` unsets both it and `ANTHROPIC_AUTH_TOKEN` first.

**`applyOps` and `apply_ops` are twins.** `ui/src/api/diff.ts` and
`galley/segment/diff.py` must produce byte-identical output; `tests/test_diff.py`
pins them against each other. Change one, change the other. Galley never applies
a partial patch — the client assembles the whole buffer and writes it back — so
a divergence here silently corrupts a file rather than failing.

**The file's bytes decide whether it is text, not its extension.**
`kind_of()` in `galley/services/files.py` is a guess for the rail's icon;
`read()` is the answer, and it sniffs. Two files come back readable but *not*
writable, and `editable` is the field that says so: one whose bytes are not
UTF-8, because saving would put U+FFFD over the real ones, and one past
`MAX_TEXT_BYTES`, because Galley only read the front of it. Never decide
editability from `content !== null`.

**Galley's forms set `input { width: 100% }`.** Every form in the app wants
that; a checkbox does not, and the rule turns one into a full-width band with
the label pushed onto the next line. The one checkbox in Galley — a Markdown
task item — undoes it locally in `preview.css`. Types were clean, the DOM was
right, and only the screenshot showed it.

**PDF.js is pinned to 4.10.38.** Version 6 calls `URL.parse`, which needs
Chrome 126. Do not bump it without checking the browser you actually verify in.

**The `synctex` binary is not installed here.** `galley/services/synctex.py`
parses the `.synctex.gz` itself. Units: 65536 sp = 1 TeX point of 1/72.27 inch,
while a PDF big point is 1/72 inch — the conversion is the first thing to
suspect when a click lands on the wrong line.

**A session forks from your working copy, not from `master`.** The paper
normally has a dozen uncommitted files; forking from the last commit would hide
your recent sentences from the agent and make the merge pane read your own
unsaved paragraphs as changes Claude wants. `base_sha` is the commit
`worktree.seed_working_copy` made, and every diff is taken from it — never from
the branch name.

**A branch is read one of two ways, and the rule is ownership, not the name.**
`services/source.py`: *Galley reads from disk any checkout it did not make.* A
session's worktree is Galley's, committed at the end of every turn, so it is
read at its tip; reading its working tree instead would put a file the agent is
halfway through rewriting into the merge pane. Anyone else's is read as it
stands, because another agent may leave work uncommitted for hours and a review
that could only read commits would show an empty branch — `codex/pat-2026-09-18`
had *nothing* in its branch for the first afternoon; all of it was dirty on
disk. The test is `path.parent == repo/.worktrees`, so renaming a branch by hand
cannot change who owns its files.

**And never write to a checkout you did not make, including its index.**
`git add -N` would let one `git diff` report untracked files; it also stages
another agent's work. `git.changed_against` uses two read-only commands instead.
A branch builds in `source.build_tree`, a detached checkout of Galley's own, so
nothing depends on latexmk keeping its droppings inside `-outdir`.

**A build directory keyed by a branch needs a hash, not just a flatten.**
`codex/pat` and `codex-pat` flatten to the same string and would serve each
other's PDF. `source.slug` flattens *and* appends eight characters of sha1.
Related: the work-table key for your working copy is `compile:accepted`, not
`compile:main`, because a branch is allowed to be called main.

**The thing you are reviewing can move while you review it.** Another agent is a
process, not a document: `codex/pat-2026-09-18` went from nine dirty files to
one commit in the twenty minutes it took to plan the feature. `/api/diff`
returns a `state` fingerprint, the rail polls it, and the pane says so rather
than letting you answer a copy of something that is gone.

**A deletion is not "every sentence replaced by nothing".** It read as one giant
change whose result was the empty string, and taking it wrote an empty file over
the paper. `Source.changed` marks the file `gone`, the diff route sends no ops,
and the UI names it. Latent since the first session could delete a file; a
foreign branch just hits it far more often.

**Nothing stops a write that is based on a stale read.** The merge pane holds
each file from the moment the diff was fetched and Save writes the whole buffer,
so an edit made in the editor meanwhile was overwritten silently. `PUT
/api/files/{path}` takes `if_match` (`files.digest` of what the diff read) and
answers 409. If you add another writer, give it the same guard.

**A message mid-turn needs the turn to take a stream, and to count.** A Claude
turn hands the SDK an async iterable (`Inbox.stream`) instead of a string, so a
message sent while it works can be written to the same CLI; the CLI hands it to
the model after the step under way. The stream must end, or the CLI never
exits — and ending it at the first result loses a message sent during the last
few words, which the CLI would have made into one more turn. So the CLI is run
with `--replay-user-messages`, each prompt it takes comes back, and the stream
ends at a result only when everything sent has come back. A string-content
`UserMessage` on the main thread is that echo, never text to show: `normalise`
used to iterate it a character at a time.

**Never write an address from the root.** The same build is served at `/` on a
port of its own and at `/p/<name>/` under the hub, so `fetch('/api/…')` works in
`./run.sh` and reaches the hub, which answers 404, everywhere else. Every
request, stream, socket and `src` goes through `at()` in `ui/src/api/client.ts`
(`json()` calls it for you), and Vite's `base` is `./`. The probe's own
in-page requests are written `fetch("api/…")` for the same reason. After
touching an address run the probe both ways: `./probe/run.sh` and
`./probe/run.sh hub`.

The hub's own page and its redirects follow the same rule, for a second
reason: the hub of another machine is served under `/m/<host>/`, so the same
page is at `/` and at `/m/<host>/`, and a project's way back to its list is
`../../`, never `/`. `tests/test_hub.py` fails a hub page that contains
`href="/`.

**A WebSocket is not protected by the same-origin rule.** Any page you visit may
open one to `127.0.0.1`, and the terminal's is a shell. `local_origin()` in
`galley/loopback.py` is the check, made by the project and again by the hub
before it starts anything: the page's origin and the name the request was sent
to must both be loopback. A new WebSocket route calls it first.

**Nor is anything protected from a name that resolves to 127.0.0.1.** A hostile
page under such a name is same-origin with Galley as far as the browser can
tell. `LoopbackOnly`, in the same file, refuses any request not sent to
`127.0.0.1`, `localhost` or the address in `[server] bind`, so a test client
must be made with `base_url="http://127.0.0.1"`.

**A link is something any page can make the browser follow.** `GET /hub/go` and
`GET /hub/reach` only start what the hub already lists. Adding a machine puts
that machine's pages under the hub's own address, so it is a POST with a JSON
body, and a new route that grants anything follows it, not them.

**A shell belongs to the server, not to the socket.** `Terminals` in
`galley/services/terminal.py` keeps each one by name with the last 256 kB it
printed; a WebSocket only attaches and detaches. Do not end a shell because a
socket closed: a dropped VPN closes sockets. The page tells a dropped
connection from an ended shell by the `{"ended": true}` frame, and the
emulator in `TerminalDock.tsx` is built once per tab, reading its callbacks
through a ref, because rebuilding it on a parent's redraw reattached every two
seconds.

**The SDK's client lives and dies in one task.** `services/quick.py` gives each
warm CLI a task of its own that connects, answers what is put on its queue and
disconnects. Calling `connect()` in one request and `disconnect()` in another
breaks inside anyio.

**A port on loopback is shared with every account on the machine.** That is
why the hub gives each project a Unix socket in a directory of mode 0700
(`runtime_dir()` in `galley/hub.py`) and why `galley hub --socket` exists. The
socket file's own mode protects nothing; uvicorn makes it world-writable. The
path may not pass 107 bytes, which is why sockets are named by a hash.

**`qs()` drops `false`.** It skips `undefined`, `null`, `false` and `''`, so
`qs({ keep_branch: false })` sends nothing and the server's default — keep —
wins. Deleting a chat kept its branch that way. Spell a false out as a string.

---

## Verifying UI work

There is no UI test runner, and adding one has been postponed deliberately: the
backend suite is thorough, and the person using Galley is the better UI test.
So a green `./check.sh` means the types agree and the bundle builds. It does not
mean a feature works.

The cautionary tale: LaTeX `\cite{}` completion once shipped with clean types, a
green backend, a correct index of 118 entries — and produced no output at all,
because the completion source was rebuilt on every keystroke and CodeMirror
identifies sources by identity, so it restarted the query forever. Nothing but a
real browser could have caught it.

So `./probe/run.sh` drives a real browser over the Chrome DevTools Protocol.
Playwright's Chromium is at
`~/.cache/ms-playwright/chromium-1117/chrome-linux/chrome`; Playwright itself
needs Node 20 and this box has 18, so the probe talks to CDP directly over
`websockets`. Set `GALLEY_PROBE_CHROME` to use another browser.

Three things about it worth knowing before you add a check:

- **It starts from a fresh browser profile every run.** The bundle is
  content-hashed but `index.html` is not, so a kept cache serves the *last*
  build and the run quietly checks code that is no longer there. That cost an
  afternoon: the DOM was right and the screenshot was of the previous build.
- **Write the check as the sentence you would say to someone.** "a task sits on
  one line with its box". When it fails, that sentence is the bug report.
- **Look at the screenshots.** They land in `$TMPDIR/galley-probe`. Three real
  defects here passed every assertion and were obvious in the picture — a check
  can only find what you thought to ask. The third was in the merge pane: every
  assertion about the in-place rewrite box passed, and the header behind it read
  `1 rewritten · 1 to go` when nothing had been typed. Clicking into a sentence
  had become an answer. The fourth was a single orange dot in the file rail,
  on a file that had been saved: a reload was being read as your typing, and
  the fix is the `RELOADING` annotation above.

**A chat log is reachable the same way.** `seed_chat()` writes `text` rows
straight into the `events` table, and the SSE route replays the durable log
before it subscribes — so what the browser sees is exactly what a tab
reconnecting after a real turn sees. That is how the Markdown checks and the
scrolling checks run without a model. What it cannot reach is an event
*arriving* while you read, so "scrolling up stays scrolled up" is checked and
"a new reply does not drag you down" is not.

**Two ordering traps in the probe.** `Input.insertText` stops arriving at the
editor once the merge pane has had the keyboard — the editor is still editable
and still focused, so it is CDP that gives up, not Galley; any section that
types into the editor has to come first. And nothing in the probe may type into
`main.tex` and save it, because the merge pane is about to show the sentences
in that file and a line typed there arrives inside one of them. `preamble.tex`
exists in the fixture for that: a real build input that is not the prose.

**The review pane is reachable without paying for a turn.** `POST /api/sessions`
with `start: false` builds the worktree and stops; committing in that worktree
is exactly what the end of a turn does, so `/api/diff` cannot tell the
difference. `seed_review()` in `probe/drive.py` does it, and the sentences it
rewrites live beside the fixture's own paper in `probe/fixture.py`, so the two
cannot drift apart. The same rule shapes the compile checks: the probe breaks
the fixture paper, compiles it, and reads the prompt behind **Ask Claude to fix**
out of `GET /api/compile` — everything except the press, which would start a
real turn on a real model. This matters more than it sounds: the merge pane is where
the time actually goes, and until this it was the one surface no check could
open.

---

## Before proposing UX work

Run `galley usage` first. It is a local record of how Galley is actually used —
which surfaces, whether the ask-and-merge loop finishes, what gets decided in
review, where the waiting is — and it names the features that have never once
been used, which is the thing guesswork gets wrong. It holds no sentence of the
paper and never leaves the machine. `galley usage --forget` deletes it.

---

## House rules

- **One owner per fact.** A constant, a sentence shown to the user, a path
  mapping — one module owns it and everyone else asks.
- **Behavioural tests only.** A test runs the feature, or pins two live
  authorities against each other. No test greps source text.
- **Explicit paths when you commit.** Never `git add -A`; never force-push.
- **phy's style guide is the standard for words**
  (<https://rareone0602.github.io/phy_friends/style.html>, §2). Prose a person
  reads — the README, the docs, the UI's text — is British English, dry and
  exact. Code is American English and formal: identifiers, comments, docstrings
  and commit messages. Older comments in British spelling are converted as the
  code around them changes, not in a sweep.
- Comments say *why*. The code already says what.


## UX work to do

- [ ] Simplify review: remove the extra write-confirmation step and make staged
  choices, applied changes and the file that will be written clear.
- [x] Save editor changes automatically, including when switching files or
  tabs. Show saving, saved and failed states; retain conflict checks.
  (`ui/src/components/editor/autosave.ts`.) Still open: recovering an edit
  typed in the last moment before the page itself is closed — the browser's
  leave-page warning covers it, and nothing restores it.
- [x] Let a correction reach a running agent and continue the same
  conversation with its work preserved, for both Claude and Codex.
  (`AgentService.send`: Claude is told after its current step; Codex is
  stopped, its work committed, and resumed with the message.)
- [x] Make the agent workflow clearer: show what is running, what is waiting for
  a decision and how proposed changes reach the working file. (The rail lists
  files and chats; the middle shows what you picked; a turn that changed files
  ends with a link to its changes.)
