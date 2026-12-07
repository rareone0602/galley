# Galley

A local workbench for writing a paper with Claude, where the only thing the
agent does is propose a patch, and every word that lands in the manuscript is
one you accepted by hand.

**Status:** implemented. See [`docs/architecture.html`](docs/architecture.html)
for the original design document (the [rendered version](https://claude.ai/code/artifact/8dfdd950-7dce-4647-b9de-2393e09e20b6)),
and [`docs/implementation.md`](docs/implementation.md) for where the code
departs from it and why — including the parts that were cut.

```bash
cp galley.example.toml galley.local.toml   # then edit the paths
uv sync --extra dev
(cd ui && npm install && npm run build)
./run.sh                                   # http://127.0.0.1:8124
```

**Every repository on this machine:** `deploy/install.sh` installs the `galley`
command, and `galley hub --port 8120` serves a page listing every git repository
under your home directory. Open one and the hub starts its own Galley and serves
it under `/p/<name>/`; the toolbar's **Galley** goes back to the list. A
repository without a `galley.local.toml` gets a generated config under
`~/.local/share/galley/`, so nothing is written into the repository; edit that
file to set `writable`, `shell` and the rest. `deploy/galley-hub.service` keeps
the hub running as a systemd user service.

**Another machine:** the hub's page has **+ another machine**. Name one the way
you would after `ssh`, `you@server`, with Galley installed there the same way,
and the hub starts the hub there, keeps an SSH tunnel to it and shows it under
the same address: that machine's repositories, files, builds, agents and
terminals, in the same browser tab, one click from this machine's. It is
remembered, and a tunnel that drops is opened again when you next use it. SSH
is the login: you reach what your account there can, and nobody else's Galley.
The hub cannot type a password, so this needs key login (`ssh-copy-id`).
A machine you add is trusted as this one is, since its pages are served under
the hub's own address.

**From a computer with nothing installed:** the foot of the hub's page gives
one `ssh -N -L …` command. Run it on a laptop that can SSH to this machine and
open `http://127.0.0.1:8120/` there. `galley connect <host>` does the same from
a computer that has Galley, starts the far hub if it is not running, and opens
the tunnel again when it drops. Closing a tunnel stops nothing; `galley hub
--stop`, run on the machine, ends its hub and agents. On a machine other people
log in to, start the hub only these ways or with `galley hub --socket`: nothing
then listens on a port, which every account on the machine could open.

**Terminals:** **terminal** on the rail, or Ctrl+`, opens your shell under
whatever you are working on, in the repository, on the machine Galley runs on.
**+** opens another; a chat's menu opens one in that chat's copy of the paper.
A shell belongs to the machine, not to the page: hide it, reload, lose the VPN
or open the page from another computer, and it is still running, with what it
printed meanwhile shown when you look again. It ends when you `exit` or close
its tab.

Working on Galley itself: `./dev.sh` runs it with the UI hot-reloading from
source and the backend restarting on change, and `./check.sh` runs everything
that can be checked without a browser. [`docs/development.md`](docs/development.md)
is the guide — the seams, the traps, and how to verify UI work.

---

## The problem

Writing a paper with an agent has two awkward seams:

1. **Agents edit in place.** You want to read every prose change before it
   reaches the manuscript, not discover it later in a diff of forty files.
2. **LaTeX defeats line diffs.** A paragraph is frequently one very long line,
   so a stock diff reports it as wholly deleted and wholly re-added.

Galley is the smallest thing that addresses both.

## The four decisions

| | |
|---|---|
| **Isolation** | One git worktree per session. The agent — Claude or Codex — works on `claude/<slug>` or `codex/<slug>` in its own checkout; your main working tree is never touched by an agent. |
| **Diffing** | Git is the diff substrate; the UI is a view. The merge pane renders the diff from where the session forked to the session's branch — no shadow copies, no bespoke patch format. |
| **Scope** | The agent does research, not just prose: it reads, runs code and drives a pipeline, in a shell: Claude's commands are each judged first by Claude Code's auto-mode classifier, and Codex's are confined by its sandbox to its own checkout and the directories you name as writable. Galley commits its checkout when each turn ends. |
| **Authority** | Merges are manual. You accept every sentence by hand, and you are free to rewrite it instead. Committing on your branch, pushing and publishing are yours alone; `git push` is refused to the agent by name. |

## Topology

```
  YOUR MACHINE
  ┌────────────────────────────┐
  │ paper/                     │
  │   main worktree — yours    │
  │ paper/.worktrees/<slug>/   │        OVERLEAF
  │   branch claude/<slug>     │        ┌────────────────────────┐
  │ code-mirror/               │  push  │ git.overleaf.com/<id>  │
  │   read beside the paper,   │───────►│   single branch        │
  │   passed via --add-dir     │  (main │   a second writer:     │
  │ galley-api (FastAPI)       │   only)│   assume it drifted    │
  │ galley-ui  (React)         │        └────────────────────────┘
  └────────────────────────────┘
```

The codebase is mirrored beside the paper so Claude can read what the
experiments actually did — with real Grep/Glob/Read tools, at local speed —
before it writes a sentence describing them. It cannot run them.

## Writing

The layout is Overleaf's, because that is the one you already know: the
project's files on the left, the source in the middle, the PDF on the right,
dividers you can drag.

The editor is CodeMirror 6 — the same editor Overleaf uses — and it picks its
highlighting from the file: LaTeX for the paper, and the right mode for the
scripts, configs and `.bib` beside it. A file it has no mode for stays plain
text and says so, because wrong colours are worse than none. `Ctrl` with `+`,
`-` or `0` sizes the text (the editor's, not the whole page's). What appears in the file tree is
git's answer (`git ls-files` plus untracked-but-not-ignored), so build output and
session worktrees never show up, and the rail is exactly the set of files that
can reach Overleaf. The rail also does what Overleaf's does — new file, new
folder, rename, delete, drag a figure in — and refuses the things that would
quietly break the paper, `main.tex` and ignored paths among them.

**Typing is saving.** There is no Save button. What you type is written to disk
a moment after you stop, and at once when you open another file, a chat, or
another window — so the file on disk, the PDF built from it and the copy a new
chat starts from are always the text on your screen. A file of the paper
rebuilds the PDF when it is written, and each good build also writes the PDF
beside the main `.tex` (`main.pdf` for `main.tex`), where latexmk run by hand
would leave it — a failed one leaves the last good PDF there. The bar says `saving…`, `saved`, or why it
is not saved; every file keeps its cursor, scroll position and undo history
when you leave it. Writes are guarded: if something else wrote the file since
the editor read it, nothing is overwritten, and the bar asks whether to use the
disk's version (undoable) or keep yours.

**`\cite{`, `\ref{` and your own macros complete.** Read from the project's
own `.bib` and `.tex` — and from `.sty` and `.cls`, which is where a paper
usually keeps the names it invented. Each option carries what you would
otherwise open another file to check: the author and year beside a citation, the
section or caption beside a label, the argument count beside a macro.

**Select a passage and ask, in the size the ask is.** A bubble appears on the
selection, the way Overleaf's offers a comment.

For wording, type what you want and press Enter, or click **tighten**, **fix
grammar**, **clearer** or **more formal**. The passage and the paragraphs
around it go to a fast model with no tools and no branch, and its replacement
is written under the selection in about a second, with the words it changed
marked. Enter puts it in the passage's place, as an edit you can undo; type
"shorter" first to refine it; Escape leaves the paper alone.

For work, Ctrl+Enter starts a chat about the passage instead: Galley quotes it
verbatim to the agent, names its file and lines, and asks for the rest of the
file back unchanged. Its changes you accept a sentence at a time.

## Chats

A chat comes in two sizes, chosen where you start it. **Thorough** is the
configured model at its configured effort, for work you will read carefully.
**Light** is a quicker model that does not think first, for a change you can
say in a line and check at a glance. The third size, a suggestion in the
editor, is above.

The left rail lists your files and your **chats**. A chat is one conversation
with an agent and one copy of the paper — its own git branch and checkout —
that the agent works in, so nothing it does touches your files. Pick a file and
the middle is the editor; pick a chat and it is the conversation, with
**changes** one click away. Start one with **+ new chat**, from a selected
passage, or from a failed build's **ask Claude to fix**.

A chat forks from your *working copy*, not your last commit: uncommitted work
is carried into the new checkout and committed there first. Otherwise the agent
opens a file without the sentence you typed a minute ago, and the merge pane
reads your own paragraph as a change Claude wants to make.

**You can write while it works.** Claude reads a message sent mid-turn after the
step it is on — a command finishing, a file written — and carries on with it in
mind; the log shows the message as waiting until then, and puts it where Claude
read it. Codex cannot be told anything mid-turn, so a message to a working
Codex stops its turn (what it changed is kept) and starts the next one with
your message; the box says so before you send. **Stop** sits beside **send**.

**Right-click a chat to stop or delete it.** Deleting asks first, and says what
goes: the conversation, the checkout and the branch. What you already accepted
is in your files and stays. Branches with no chat are listed apart, under
*other branches*, and can be reviewed the same way. One left behind by a chat
deleted earlier can be right-clicked and deleted too; one Galley did not make —
another agent's checkout, your own — is yours to delete, with git.

## Two agents

A session runs **Claude** (the Claude Agent SDK, on your Claude subscription)
or **Codex** (the Codex CLI, on your ChatGPT subscription). Pick one above the
new-chat box; the choice is remembered, and each chat keeps the agent it
started with. Both strip their API-key variables at spawn, so neither bills
per token: Codex is run with `forced_login_method = "chatgpt"` and refuses
anything but the ChatGPT login, so run `codex login` once first.

How much of a shell they get is one setting, `[agent] shell`:

| | Claude | Codex |
|---|---|---|
| `auto` (default) | Bash with your permissions, each command judged first by Claude Code's auto-mode classifier | `workspace-write` sandbox (Codex has no classifier) |
| `sandboxed` | Bash in Claude Code's sandbox (needs `bubblewrap` and `socat` on Linux; without them the turn is refused rather than run unsandboxed) | `workspace-write` sandbox |
| `full` | Bash with your permissions | `danger-full-access` |
| `off` | file tools only | unavailable |

Under `auto`, the classifier judges each command against what the session was
asked to do and refuses one that goes beyond it or would be hard to undo; what
it refuses is kept in the session's log. It does not ban commands outright: a
destructive command you asked for in so many words is allowed. Use `sandboxed`
where a hard boundary matters more than a working shell — on Ubuntu 24.04 and
later Claude's sandbox cannot run commands at all (see `docs/development.md`).

Either way a sandboxed command may write in the session's checkout, the
directories listed in `[paths] writable`, and the temporary directory — and
nowhere else. The codebase and `artefacts` stay read-only unless you list them
as writable. Claude's tool calls also pass Galley's own guard, which refuses
`git push` and writes outside those places; Codex has no per-tool hook, so its
sandbox and its instructions are its boundary.

## Merge UX

Diffs are computed at **sentence** granularity with word-level emphasis inside
each changed sentence:

```
   We evaluate on three benchmarks (§4.1).
 − The model improves over the baseline by a large margin across all settings.
 + The model improves over the baseline by 4.2 BLEU on average, though the
   gain narrows to 0.8 on low-resource pairs.
   We ablate the retrieval component in Table~\ref{tab:ablation}.
```

The tokenizer must not break on `e.g.`, `i.e.`, `et al.`, `Fig.`, `Eq.`, `cf.`,
`vs.`, decimals, or a period inside `\cite{}`; must treat inline math as opaque;
and must pass `%` comments and non-prose environments through as atomic units.
It ships standalone with fixture tests taken from the real paper.

**Partial patches are never applied.** The merge pane holds the full resulting
buffer, so accepting a sentence is a client-side edit and the backend writes the
final text. Git computes and displays the diff; it never applies a partial one.
Rejecting everything reproduces your file byte for byte, and accepting
everything reproduces Claude's — both are asserted in the test suite against
real paper sections.

The pane's shape follows [Diffchecker](https://www.diffchecker.com/): your text
in the left column, Claude's in the right, changed passages tinted, and the words
that moved marked inside them. The middle column is the merge control — one
button per change: `✓` accepts Claude's wording, `✗` rejects it and keeps
yours. Whichever side loses is dimmed, so the solid column is always the file
**apply** would write.

It is a review tool rather than a long scroll: a keyboard for stepping and
deciding (with the keys shown in the pane, not buried in a docstring), a header
that reads `change 3 of 17 · 5 accepted · 2 rewritten`, ticks down the side
showing where the changes are and which are decided, accept-all and reject-all
per file with an undo stack, and an **apply** that first says which files it
would write and what size each becomes.

**There are three answers per change, not two.** Double-click either side, or
press the pencil, and the row becomes a text box seeded from the side you were
reading; what you type wins over both. Claude's draft is a suggestion, and the
sentence that lands is the one you decided on.

A second review surface catches meaning rather than wording. With a chat open,
the PDF pane can show **yours**, the agent's copy, or — when `latexdiff` is
installed — yours with its changes **marked up**. Leaving the chat brings your
paper back, so the PDF beside the editor is always the one you are editing.

## The PDF

Rendered by PDF.js, the renderer Overleaf uses, rather than handed to the
browser's viewer — because that buys one gesture: **double-click a word and the
editor goes to the line that wrote it.**

It goes the other way too: `Ctrl/Cmd+Alt+J`, or **Show in PDF**, takes the line
you are writing and marks where it printed. A line that printed nothing falls
forward to the next one that did, and says so.

Both work by reading the `.synctex.gz` TeX writes beside the PDF. TeX Live's
`synctex` command does the same job, but it is a separate package and is not
installed everywhere a paper compiles, so Galley parses the file itself. If a
double-click says there is no SyncTeX data, the PDF was built before this
existed — compile it again.

When a build fails, the errors are listed rather than dumped, each one clickable
through to the line that broke. LaTeX's log names a file for almost nothing, so
the file is inferred from the transcript and then checked against the project;
where it cannot be checked the message is kept and the location dropped, because
a wrong line number is worse than none.

## Publishing

Overleaf is the remote this was built against, and it is a dumb single-branch
remote with a second writer attached — one branch, force-push unreliable, and
you in the web editor moving it while you are not looking. So there is one
compound **Sync** button: refuse unless you are on the main branch with a clean
tree, `pull --rebase`, stop on a conflict with each file a link to open — take
the markers out, save, and **Continue** stages whatever has none left — then
push. Never a force. Claude's branches stay local, so the remote
only ever sees prose you already accepted.

Any ordinary remote behaves the same way, so the config calls it
`publish_remote` / `publish_branch` rather than naming the mechanism after one
service. **A project with no remote is fine**: the panel says there is nowhere
to publish to, and the button carries the reason rather than failing when
pressed. The sentence beside the disabled button is the one pressing it would
have produced — the backend owns it, and a test pins the two against each
other.

## Your own usage, logged

Galley keeps a local record of how you use it, so the next round of changes can
be aimed at what you actually do rather than what seems likely.

It answers the questions you would otherwise guess at. Which of the four
surfaces do you use? Does the select-ask-merge loop finish, or do sessions get
started and abandoned? When you review, do you take Claude's wording, keep
yours, or write a third thing — and how often is that a bulk sweep rather than
a decision? Where do you wait, and how much does a month of this cost? And,
the one that is hardest to answer any other way, **which of these features have
you never once used.**

```
galley usage              # the last 30 days
galley usage --days 7     # a shorter window
galley usage --json       # the same thing as data
galley usage --forget     # delete it and start again
```

Two properties hold it up, and both are tested rather than promised.

**It records what you did, never what you wrote.** No sentence of the paper, no
prompt, no selection, no diff text. Where a size is the interesting part — how
much text you hand to Claude — the size is kept and the text is not. A path is
a name, not prose, so paths are kept. The rule that separates the two is mostly
about spaces: the longest path in this paper is 69 characters with no space in
it, while an ordinary sentence of it is 65 characters with ten.

**It never leaves this machine.** There is no network call and no reporting
endpoint; it is a table in the same SQLite file as everything else, next to
your own paper. `[usage] enabled = false` turns it off.

## Using it for another project

A Galley is one git repository plus whatever that repository happens to have. A
companion codebase, a remote, a LaTeX root — name each in `galley.local.toml`
when the project has one, and Galley reports the absent ones as absent instead
of failing when you press the button. Only `paper_repo` is required.

Put a `galley.local.toml` beside the other project and start `galley` there:
it walks up from the working directory to find one, or takes `--config`. Give
the second one a different `[server] port` and `[paths] state_dir` so the two do
not fight over one database. Anything a particular machine needs — where the
virtualenv lives, where big temporary files go — belongs in `run.env` beside
`run.sh`; see `run.env.example`.

Without a LaTeX root the PDF, SyncTeX and `\cite`/`\ref` completion switch
themselves off and say why; the rail, the editor, Claude and the merge pane all
work regardless.

## Stack

- **Backend** — FastAPI, Python 3.11+ via `uv`
- **Frontend** — Vite, React, TypeScript, CodeMirror 6, PDF.js
- **Agent** — `claude-agent-sdk` or the `codex` CLI, subscription auth for both
- **State** — SQLite (`sessions`, `events`)
- **Git** — plain `subprocess` around real `git`, not GitPython or pygit2

> **Subscription auth footgun.** The SDK uses your logged-in Claude credentials
> *only* when no API key is present in the child environment. An exported
> `ANTHROPIC_API_KEY` silently inherits and bills per-token instead. Galley
> strips it at spawn and fails startup loudly if it is set.

## Licence

AGPL-3.0-or-later. See [`LICENSE`](LICENSE).

The split view uses [`react-resizable-panels`](https://github.com/bvaughn/react-resizable-panels)
(MIT) — the same library Overleaf uses for its own editor/PDF split — and the
editor is CodeMirror 6 (MIT) with modes from `@codemirror/legacy-modes` rather
than Overleaf's own Lezer grammar. The PDF is drawn by PDF.js
(Apache-2.0), pinned to the 4.x line because 6.x needs Chrome 126. The palette
is Overleaf's published design tokens. No Overleaf source is vendored here.

## Non-goals

Galley is a plain source editor, not Overleaf. No LaTeX autocomplete, no
bibliography management, no rich-text mode, no collaborators, no comments. It
does not run experiments, own a scheduler, or generate your numbers — your repository already has tooling for
that, and a second owner for a fact is worse than none. Its only jobs are
running the agent, showing you what it proposed, and moving accepted prose to
Overleaf.
