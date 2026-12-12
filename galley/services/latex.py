"""Compiling the paper, and the second review surface.

Text merging catches wording; it does not catch meaning. `latexdiff` between
the accepted state and the proposed one, compiled, is how you notice a claim
that got quietly strengthened while every individual sentence looked fine.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import shutil
import stat
import subprocess
from collections.abc import Callable, Generator
from typing import Literal

from pydantic import BaseModel, Field, computed_field
from dataclasses import dataclass
from pathlib import Path

# The compile log records the paths of the files it read exactly the way the
# synctex file does, so the same rule turns them back into files of yours. One
# owner for it, or the log and the PDF could disagree about which file a line
# is in.
from ..config import check_state_dir, checked_main_tex, child_cancel, project_relative, run_child
from . import revision
from .synctex import project_path
from .files import atomic_write, editable_path, open_regular, pinned_parent, replace_scratch_file


@dataclass(frozen=True)
class Problem:
    """One thing the compile says you should go and look at.

    `path` and `line` are filled in only when the log said so plainly or the
    guess could be checked against the file itself. When they are None the
    message still stands on its own — being sent to the wrong sentence is worse
    than being sent nowhere.
    """

    severity: str  # "error" or "warning"
    message: str
    path: str | None = None
    line: int | None = None

    def as_dict(self) -> dict[str, str | int | None]:
        return {
            "severity": self.severity,
            "message": self.message,
            "path": self.path,
            "line": self.line,
        }


@dataclass
class CompileResult:
    ok: bool
    pdf: Path | None
    problems: list[Problem]
    log_tail: str
    dependencies: revision.Dependencies | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "pdf": str(self.pdf) if self.pdf else None,
            "problems": [p.as_dict() for p in self.problems],
            "log_tail": self.log_tail,
        }


def compile_pdf(repo: Path, main_tex: str, outdir: Path, timeout: float = 600) -> CompileResult:
    """Run latexmk and report only what a human has to act on."""
    checked_main_tex(repo, main_tex)
    outdir.mkdir(parents=True, exist_ok=True)
    # rc files are executable Perl. Even the first automatic build must
    # ignore them and disable TeX's default restricted shell escape.
    proc = run_child(
        [
            "latexmk",
            "-norc", "-pdf", "-no-shell-escape", "-recorder",
            # Recompile also retries a failed build after its setup changes.
            "-g",
            # Writes <stem>.synctex.gz beside the PDF: the map from a point on
            # the page back to the source line that produced it.
            "-synctex=1",
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-file-line-error",
            f"-outdir={outdir}",
            main_tex,
        ],
        cwd=repo,
        timeout=timeout,
    )
    stem = Path(main_tex).stem
    log_path = outdir / f"{stem}.log"
    log = log_path.read_text(errors="replace") if log_path.exists() else ""
    pdf = outdir / f"{stem}.pdf"
    # Read the *settled* state, not latexmk's console output. latexmk runs
    # LaTeX several times; the first pass has no .aux and reports every single
    # citation as undefined. Those warnings are gone by the last pass, which is
    # what the .log holds. Reporting the console would send you chasing
    # ninety-six problems that no longer exist.
    return CompileResult(
        ok=proc.returncode == 0 and pdf.exists(),
        pdf=pdf if pdf.exists() else None,
        problems=parse_log(log or proc.stdout + "\n" + proc.stderr, repo),
        log_tail="\n".join(log.splitlines()[-60:]) or proc.stderr[-4000:],
    )


@contextlib.contextmanager
def _scratch_copy(
    repo: Path, tree: Path, ignored: Callable[[str, list[str]], set[str]],
) -> Generator[tuple[int, Callable[[], None]], None, None]:
    """Both source and marked trees are single-use children of this generation."""
    with pinned_parent(tree, create=True) as scratch:
        os.mkdir(tree.name, mode=0o700, dir_fd=scratch)
        fd = os.open(tree.name, _DIRECTORY, dir_fd=scratch)

        def check() -> None:
            with pinned_parent(tree / "entry") as current:
                if not os.path.samestat(os.fstat(fd), os.fstat(current)):
                    raise ValueError("the build scratch directory moved")

        try:
            # Even a rename during copy cannot redirect writes through a new
            # .galley or tree link. BuildStore discards failed generations by fd.
            shutil.copytree(repo, Path(f"/dev/fd/{fd}"), symlinks=True, ignore=ignored, dirs_exist_ok=True)
            check()
            yield fd, check
            check()
        finally:
            os.close(fd)


def snapshot_source(
    repo: Path, directory: Path, state_dir: Path, *, verify_copy: Callable[[Path], None] | None = None,
) -> Path:
    """Validate the verbatim copy before confining links on the same pinned tree."""
    tree = directory / ".galley" / "source"
    repo, state_dir = repo.resolve(), state_dir.resolve()

    def ignored(directory: str, names: list[str]) -> set[str]:
        root = Path(directory)
        return {
            name for name in names
            if name in (".git", ".galley", ".worktrees")
            or name == ".env" or name.startswith(".env.")
            or (root / name).resolve() in (state_dir, tree.parent)
            or ((root / name).is_dir() and (root / name / ".git").exists())
        }

    with _scratch_copy(repo, tree, ignored) as (tree_fd, check):
        if verify_copy is not None:
            verify_copy(tree)
            check()
        revision.confine_source_links(tree_fd, repo)
        return tree


def place_beside(pdf: Path, repo: Path, main_tex: str) -> Path:
    """Put the built PDF where latexmk run by hand would have left it.

    Galley builds in a directory of its own, so the paper's folder does not
    fill with .aux files. That left the PDF beside the source as old as the
    last time anyone ran latexmk there: a file with the paper's name that
    quietly disagreed with the paper. Copied through a temporary file, so a
    viewer holding it open never reads half of one.
    """
    target = checked_main_tex(repo, main_tex).with_suffix(".pdf")
    editable_path(repo, target.relative_to(repo.resolve()).as_posix())
    if target.is_symlink():
        raise ValueError("refusing to publish through a PDF symlink")
    with open_regular(pdf) as handle:
        atomic_write(target, handle.read())
    return target


# -- handing a failure to Claude ---------------------------------------------


#: How many errors go into the request by name. Past this the list has stopped
#: being a list of things to fix, and the log below it is the better evidence.
MAX_NAMED_ERRORS = 12

#: The half of the request that is the same every time. Its whole job is to
#: stop a missing brace from coming back as a rewritten paragraph: the merge
#: pane shows every sentence you touched, and a build fix should be one line in
#: it. The agent has no shell (see `WRITING_TOOLS` in `agent.py`), so it cannot
#: run latexmk to check itself — which is exactly why it is told to say what it
#: is unsure of rather than try something and hope. The reading discipline is
#: from the first real press: sixteen whole files read, at 150k tokens of
#: context a call, to move one line the log had already pointed at.
FIX_INSTRUCTIONS = (
    "Fix the source so latexmk succeeds. Start where the log points: read a "
    "window around that line, not the whole file, and Grep for a macro's "
    "definition rather than reading the style files through. Change as little "
    "as it takes: do not reword, reformat or rewrap anything you are not fixing. "
    "You cannot run latexmk yourself here, so where the log does not say enough "
    "to be sure what was meant, fix what you are sure of and say plainly what "
    "you are not."
)


def fix_request(result: CompileResult) -> str | None:
    """What to ask Claude when the build fails, or None when it did not.

    The button is in the PDF pane, but these words are here. A prompt built in
    the browser could not be tested, and this one decides whether the answer
    comes back as a one-character fix or as a rewritten section.

    Warnings are left out on purpose. A real paper carries dozens at all times
    and none of them is why the build failed; naming them buys a turn spent
    tidying underfull boxes instead of fixing the error.
    """
    if result.ok:
        return None
    errors = [p for p in result.problems if p.severity == "error"]
    named = errors[:MAX_NAMED_ERRORS]

    def where(problem: Problem) -> str:
        if problem.path and problem.line:
            return f"{problem.path}:{problem.line}"
        # The log did not say, and the guess could not be checked. Saying so is
        # better than sending the agent to a line that means nothing.
        return problem.path or "no file named"

    if not errors:
        # A failure the parser could not pin down. It still happened, and the
        # log is the whole of what anyone has to go on.
        head = "The paper does not compile, and the log names no error"
    elif len(errors) == 1:
        head = f"Fix the compile error: {errors[0].message} ({where(errors[0])})"
    else:
        head = (
            f"Fix {len(errors)} compile errors, the first: "
            f"{errors[0].message} ({where(errors[0])})"
        )

    lines = [head, ""]
    if named:
        lines.append("latexmk could not build the paper. What it reported:")
        lines.append("")
        lines += [f"  {where(problem)}  {problem.message}" for problem in named]
        if len(errors) > len(named):
            lines.append(f"  … and {len(errors) - len(named)} more")
        lines.append("")
    if result.log_tail.strip():
        lines += ["The end of the log:", "", "```", result.log_tail.rstrip(), "```", ""]
    lines.append(FIX_INSTRUCTIONS)
    return "\n".join(lines)


# -- reading the log ---------------------------------------------------------
#
# TeX's log is a transcript, not a report, and only one thing in it is a
# straight answer: `-file-line-error` puts `file:line:` in front of an error.
# Everything else has to be worked out from where in the transcript the message
# appears, so everything else is checked before it is believed.

# `./sections/intro.tex:41: Undefined control sequence.`
_FILE_LINE = re.compile(r"^\s*(\S*?\.\w{1,5}):(\d+):\s*(.*\S)\s*$")
# `! Undefined control sequence.` — the same error without the file in front.
_BANG = re.compile(r"^! (.*\S)\s*$")
# TeX's own pointer at the offending line, inside an error block.
_TEX_LINE = re.compile(r"^l\.(\d+)\b")
_WARNING = re.compile(r"^(?:LaTeX|Package [\w@.-]+|Class [\w@.-]+)(?: Font)? Warning: (.*)$")
_INPUT_LINE = re.compile(r"\bon input line (\d+)")
_BOX = re.compile(r"^(?:Over|Under)full \\[hv]box ")
_BOX_LINES = re.compile(r"\bat lines? (\d+)(?:--\d+)?")
# A continuation of a package's message, indented under `(packagename)`.
_CONTINUED = re.compile(r"^\([\w@.-]+\)\s*")
# What follows a `(` in the transcript when TeX opens a file, rather than when
# it is simply printing a bracket in a message.
_LOOKS_LIKE_A_FILE = re.compile(r"/|\.[A-Za-z][\w-]{0,4}$")

# A runaway log can hold thousands of identical box warnings; past this many
# the list has stopped being a list of things to do.
MAX_PROBLEMS = 200

#: latexmk's summary of the death: `==> Fatal error occurred, no output PDF
#: file produced!`, and its siblings. It is an error by every test below and it
#: is not one: it names no fault and no place to go, it repeats the line of the
#: real error, and left in it makes one broken command read as "2 errors". That
#: the build failed is already said by the red border and by the missing PDF.
LATEXMKS_OWN_VERDICT = "==>"


def parse_log(text: str, repo: Path) -> list[Problem]:
    """Everything in a compile log worth putting in front of a person.

    `repo` is the tree TeX ran in, which for the marked-up review is the
    scratch copy rather than the paper; either way the paths come back relative
    to it, which is what the editor opens.
    """
    lines = text.splitlines()
    # Where TeX is reading from. It writes `(name` on opening a file and `)` on
    # closing it, so the innermost open file is the one a message without its
    # own filename is talking about.
    open_files: list[str | None] = []
    problems: list[Problem] = []
    lengths: dict[str, int | None] = {}

    def add(severity: str, message: str, path: str | None = None, line: int | None = None) -> None:
        problem = Problem(severity, " ".join(message.split()), path, line)
        if not problem.message or problem.message.startswith(LATEXMKS_OWN_VERDICT):
            return
        if problem not in problems:
            problems.append(problem)

    def here(line: int | None) -> tuple[str | None, int | None]:
        """The innermost open file, if it can carry a line that far.

        The only check available is whether the file is one of yours and is
        long enough. It is weak, but it is a check: when the bracket counting
        has drifted the answer is usually a package file or a short one, and
        that is caught here rather than in the editor.
        """
        recorded = next((f for f in reversed(open_files) if f), None)
        if recorded is None or line is None:
            return None, None
        path = project_path(recorded, repo)
        if path is None:
            return None, None
        if path not in lengths:
            source = repo / path
            lengths[path] = len(source.read_bytes().splitlines()) if source.is_file() else None
        total = lengths[path]
        return (path, line) if total is not None and line <= total else (None, None)

    index = 0
    while index < len(lines):
        raw = lines[index]
        index += 1

        match = _FILE_LINE.match(raw)
        if match:
            recorded, number, message = match.group(1), int(match.group(2)), match.group(3)
            path = project_path(recorded, repo)
            add("error", message, path, number if path else None)
            index = _skip_block(lines, index)
            continue

        match = _BANG.match(raw)
        if match:
            block, index = _read_block(lines, index)
            pointer = next(
                (int(m.group(1)) for m in map(_TEX_LINE.match, block) if m), None
            )
            add("error", match.group(1), *here(pointer))
            continue

        if _BOX.match(raw):
            found = _BOX_LINES.search(raw)
            number = int(found.group(1)) if found else None
            add("warning", raw, *here(number))
            # The block under a box warning is the typeset material itself, and
            # its brackets are prose, not files.
            index = _skip_block(lines, index)
            continue

        match = _WARNING.match(raw)
        if match:
            block, index = _read_block(lines, index)
            # A warning runs on over several lines, and where it breaks depends
            # on `max_print_line`. Joined back together, "on input line 41" is
            # in one piece wherever TeX chose to wrap it.
            whole = " ".join([match.group(1)] + [_CONTINUED.sub("", b) for b in block])
            found = _INPUT_LINE.search(whole)
            add("warning", whole, *here(int(found.group(1)) if found else None))
            continue

        _track_open_files(open_files, raw)

    return problems[:MAX_PROBLEMS]


def _read_block(lines: list[str], index: int) -> tuple[list[str], int]:
    """The rest of a message: TeX ends one with an empty line."""
    block: list[str] = []
    while index < len(lines) and lines[index].strip():
        block.append(lines[index])
        index += 1
    return block, index


def _skip_block(lines: list[str], index: int) -> int:
    return _read_block(lines, index)[1]


def _track_open_files(open_files: list[str | None], line: str) -> None:
    """Follow TeX's brackets, so a message can be attributed to a file.

    Every `(` is pushed, whether or not it opens a file, because the matching
    `)` will pop something regardless: counting only the real files would let a
    `(badness 3942)` in a message close the file it was reported from.
    """
    index = 0
    while index < len(line):
        character = line[index]
        if character == "(":
            end = index + 1
            while end < len(line) and line[end] not in "()[] \t":
                end += 1
            name = line[index + 1 : end]
            open_files.append(name if name and _LOOKS_LIKE_A_FILE.search(name) else None)
            index = end
        else:
            if character == ")" and open_files:
                open_files.pop()
            index += 1


def latexdiff_available() -> bool:
    return shutil.which("latexdiff") is not None


_DOCUMENTCLASS = re.compile(r"\\documentclass\s*(?:\[[^\]]*\])?\s*\{[^}]*\}")
_INPUT = re.compile(r"^[^%\n]*?\\(?:input|include)\s*\{([^}]+)\}", re.M)

DIF_PREAMBLE_MARK = "%DIF PREAMBLE EXTENSION ADDED BY LATEXDIFF"
_PREAMBLE_BLOCK = re.compile(
    re.escape(DIF_PREAMBLE_MARK) + r".*?%DIF END PREAMBLE EXTENSION ADDED BY LATEXDIFF",
    re.S,
)


def _dif_preamble(workdir: Path, timeout: float = 60, *, tree_fd: int | None = None) -> str:
    """latexdiff's own macro definitions, taken from a throwaway diff.

    They are normally injected into whichever file carries `\\documentclass`.
    Galley diffs section files, which carry no preamble, so the block has to be
    fetched once and put into the paper's main file by hand.
    """
    directory = workdir / ("preamble-" + secrets.token_hex(8))
    with pinned_parent(directory if tree_fd is None else Path(directory.name), root_fd=tree_fd) as parent:
        os.mkdir(directory.name, mode=0o700, dir_fd=parent)
        try:
            a, b = directory / "old.tex", directory / "new.tex"
            with pinned_parent(Path(directory.name) / a.name, root_fd=parent) as tmp:
                for file in (a, b):
                    fd = os.open(file.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=tmp)
                    with os.fdopen(fd, "w") as handle:
                        handle.write("\\documentclass{article}\n\\begin{document}\n" + file.stem + "\n\\end{document}\n")
            proc = run_child(["latexdiff", str(a), str(b)], timeout=timeout)
        finally:
            _discard_tree(parent, directory.name)
    match = _PREAMBLE_BLOCK.search(proc.stdout)
    if proc.returncode or not match:
        raise RuntimeError("latexdiff failed to generate its markup preamble")
    return match.group(0)


def find_documentclass(tree: Path, main_tex: str, depth: int = 4) -> Path | None:
    """The file that actually carries `\\documentclass`, following `\\input`.

    A paper's root file is often only a proxy — Overleaf requires the compiled
    file to sit in the repository root, so a project whose real driver lives at
    publications/<kind>/<name>/main.tex keeps a one-line root file that inputs
    it. Putting latexdiff's preamble in the proxy would load packages before the
    document class and the build dies on "Command \\abovecaptionskip already
    defined".
    """
    tree = tree.resolve()
    seen: set[Path] = set()
    queue = [(tree / main_tex, 0)]
    while queue:
        candidate, level = queue.pop(0)
        path = revision.contained_path(tree, candidate)
        if path is None or path in seen or level > depth or not path.is_file():
            continue
        seen.add(path)
        text = path.read_text(errors="replace")
        if _DOCUMENTCLASS.search(text):
            return path
        for rel in _INPUT.findall(text):
            child = tree / (rel if rel.endswith(".tex") else rel + ".tex")
            queue.append((child, level + 1))
    return None


def latexdiff_pdf(
    accepted_repo: Path,
    proposed_repo: Path,
    main_tex: str,
    outdir: Path,
    changed: list[str] | None = None,
    timeout: float = 900,
    *,
    allow_compile: Callable[[Path], bool] | None = None,
) -> CompileResult:
    """Marked-up PDF of the paper: accepted state against the proposed one.

    Diffs **only the files that changed**, rather than latexdiff's `--flatten`.
    That is not a micro-optimisation. On a real paper `--flatten` diffs the
    whole flattened source and is pathological: on FLM it burned five minutes of
    CPU and produced nothing at all, while diffing the one changed section takes
    0.12 seconds. Same marked-up PDF, four orders of magnitude apart.

    The scratch copy has independent files, including unchanged inputs that
    a build tool might open for writing.
    """
    if not changed:
        return CompileResult(
            ok=False,
            pdf=None,
            problems=[
                Problem(
                    "error",
                    "no .tex file changed on this branch, so there is nothing to mark up",
                )
            ],
            log_tail="",
        )

    if not latexdiff_available():
        return CompileResult(
            ok=False,
            pdf=None,
            problems=[Problem("error", "latexdiff is not installed; `tlmgr install latexdiff`")],
            log_tail="",
        )

    tree = outdir.absolute() / "tree"

    def ignored(directory: str, names: list[str]) -> set[str]:
        current = Path(directory)
        return {
            name for name in names
            if name in (".git", ".worktrees", ".galley")
            or name == ".env" or name.startswith(".env.")
            or (current / name).resolve() == tree.parent
        }

    with _scratch_copy(accepted_repo, tree, ignored) as (tree_fd, check):
        return _compile_review(
            accepted_repo, proposed_repo, main_tex, tree, changed, timeout, allow_compile, tree_fd, check,
        )


def _compile_review(
    accepted_repo: Path, proposed_repo: Path, main_tex: str, tree: Path, changed: list[str],
    timeout: float, allow_compile: Callable[[Path], bool] | None, tree_fd: int, check: Callable[[], None],
) -> CompileResult:
    outdir = tree.parent
    revision.confine_source_links(tree_fd, accepted_repo)
    check()

    failures: list[Problem] = []
    accepted_root, proposed_root = accepted_repo.resolve(), proposed_repo.resolve()
    for rel in changed:
        check()
        try:
            if not rel.lower().endswith(".tex"):
                raise ValueError("expected a TeX source file")
            accepted_file = editable_path(accepted_root, rel)
            proposed_file = editable_path(proposed_root, rel)
            if not accepted_file.is_file() or not proposed_file.is_file():
                raise ValueError("missing input")
            proc = run_child(["latexdiff", str(accepted_file), str(proposed_file)], timeout=timeout)
            if proc.returncode or not proc.stdout.strip():
                raise ValueError(f"exit {proc.returncode}, no usable markup")
            replace_scratch_file(tree_fd, rel, proc.stdout.encode(), check)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            failures.append(Problem("error", f"latexdiff failed for {rel}: {exc}", rel))
    if failures:
        return CompileResult(False, None, failures, "")

    check()
    driver = find_documentclass(tree, main_tex)
    if driver is None:
        return CompileResult(
            ok=False,
            pdf=None,
            problems=[
                Problem(
                    "error",
                    f"no \\documentclass found from {main_tex}; "
                    "cannot place the markup preamble",
                )
            ],
            log_tail="",
        )
    driver_rel = driver.relative_to(tree).as_posix()
    with open_regular(driver) as handle:
        source = handle.read().decode(errors="replace")
    if DIF_PREAMBLE_MARK not in source:
        try:
            preamble = _dif_preamble(tree, timeout=min(timeout, 60), tree_fd=tree_fd)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return CompileResult(False, None, [Problem("error", str(exc), main_tex)], "")
        match = _DOCUMENTCLASS.search(source)
        assert match is not None  # find_documentclass only returns files that match
        source = source[: match.end()] + "\n" + preamble + source[match.end() :]
        check()
        replace_scratch_file(tree_fd, driver_rel, source.encode(), check)

    if allow_compile is not None and not allow_compile(tree):
        return CompileResult(False, None, [], "")
    check()
    result = compile_pdf(tree, main_tex, outdir, timeout=timeout)
    check()
    # The UI fetches this under a fixed name.
    if result.ok and result.pdf and result.pdf.exists():
        target = outdir / "latexdiff.pdf"
        if result.pdf != target:
            with open_regular(result.pdf) as src, pinned_parent(target) as parent:
                fd = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=parent)
                with os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        return CompileResult(True, target, result.problems, result.log_tail)
    return result


class BuildProblem(BaseModel):
    kind: Literal["log", "unverified_ai_bib", "source_changed", "build_error"] = "log"
    severity: Literal["error", "warning"] = "error"
    key: str | None = None
    message: str
    path: str | None = None
    line: int | None = None


    @computed_field
    @property
    def file(self) -> str | None:
        return self.path


class PublishedPDF(BaseModel):
    pdf: str | None = None
    pdf_rev: str | None = None
    generation: str | None = None
    dependencies: revision.Dependencies | None = None


class BuildAttempt(PublishedPDF):
    previous: PublishedPDF | None = None
    ok: bool | None = None
    problems: list[BuildProblem] = Field(default_factory=lambda: [])
    log_tail: str | None = None
    error: str | None = None

    def publication(self) -> PublishedPDF:
        return PublishedPDF(
            pdf=self.pdf, pdf_rev=self.pdf_rev, generation=self.generation, dependencies=self.dependencies,
        )


_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_GENERATION = re.compile(r"build-[a-z0-9_]{8}")


def _discard_tree(parent: int, name: str) -> None:
    """Remove only descendants of the directory we actually opened."""
    with contextlib.suppress(OSError):
        fd = os.open(name, _DIRECTORY, dir_fd=parent)
        try:
            for child in os.listdir(fd):
                if stat.S_ISDIR(os.stat(child, dir_fd=fd, follow_symlinks=False).st_mode):
                    _discard_tree(fd, child)
                else:
                    os.unlink(child, dir_fd=fd)
        finally:
            os.close(fd)
        os.rmdir(name, dir_fd=parent)


class BuildStore:
    """Publish a completed PDF and its revision together through one manifest."""

    def __init__(self, legacy_pdf: Path, *, state_dir: Path) -> None:
        check_state_dir(state_dir)
        project_relative(legacy_pdf.relative_to(state_dir).as_posix())
        self.legacy_pdf = legacy_pdf
        self.directory = legacy_pdf.parent
        self.manifest = self.directory / "last-build.json"
        self.generations = self.directory / "generations"

    def read(self, generation: str | None = None) -> BuildAttempt:
        try:
            with open_regular(self.manifest) as handle:
                attempt = BuildAttempt.model_validate_json(handle.read())
        except FileNotFoundError:
            return BuildAttempt()
        except (OSError, ValueError):
            return BuildAttempt(ok=False, error="Invalid build manifest")
        # Never construct a path from a viewer token. The manifest authorizes
        # exactly the two generations retained by cleanup, including ranges.
        if generation is not None and attempt.previous and generation == attempt.previous.generation:
            attempt = BuildAttempt(**attempt.previous.model_dump())
        if attempt.pdf is not None:
            if not self._valid_pdf(attempt.pdf):
                return BuildAttempt(ok=False, error="Invalid or missing build PDF")
            if attempt.generation is None:  # A manifest from before viewer tokens.
                attempt.generation = Path(attempt.pdf).parts[1]
        if generation is not None and generation != attempt.generation:
            return BuildAttempt()
        return attempt

    def _valid_pdf(self, name: str) -> bool:
        try:
            project_relative(name)
            parts = Path(name).parts
            if (len(parts) < 3 or parts[0] != self.generations.name
                    or not _GENERATION.fullmatch(parts[1])):
                return False
            allowed: set[tuple[str, ...]] = {(self.legacy_pdf.name,)}
            if self.legacy_pdf.name == "latexdiff.pdf":
                allowed.add((".galley", "latexdiff.pdf"))
            if parts[2:] not in allowed:
                return False
            # Never resolve the directory first. Pin every ancestor, including
            # state_dir and build/ or review/, before opening the generation.
            with open_regular(self.directory / name):
                return True
        except (ValueError, RuntimeError, OSError):
            return False

    def path(self, attempt: BuildAttempt) -> Path:
        return self.directory / attempt.pdf if attempt.pdf else self.legacy_pdf

    def _check_generations(self, generations: int) -> None:
        with pinned_parent(self.generations / "entry") as parent:
            if not os.path.samestat(os.fstat(parent), os.fstat(generations)):
                raise ValueError("the generations directory moved")

    def run(
        self,
        source_rev: str,
        compile_in: Callable[[Path], CompileResult],
        current_rev: Callable[[], str],
        blockers: Callable[[], list[str]],
        *,
        copy_beside: Callable[[Path], Path] | None = None,
        dependency_roots: tuple[Path, Path],
    ) -> BuildAttempt:
        with pinned_parent(self.manifest, create=True) as descriptor:
            cancel = child_cancel.get()
            if cancel is None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            else:
                while not cancel.is_set():
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        cancel.wait(0.1)
                else:
                    raise subprocess.SubprocessError("build cancelled")
            with contextlib.suppress(FileExistsError):
                os.mkdir(self.generations.name, dir_fd=descriptor)
            generations = os.open(self.generations.name, _DIRECTORY, dir_fd=descriptor)
            try:
                return self._run(generations, source_rev, compile_in, current_rev, blockers, copy_beside, dependency_roots)
            finally:
                os.close(generations)

    def _run(
        self,
        generations: int,
        source_rev: str,
        compile_in: Callable[[Path], CompileResult],
        current_rev: Callable[[], str],
        blockers: Callable[[], list[str]],
        copy_beside: Callable[[Path], Path] | None,
        dependency_roots: tuple[Path, Path],
    ) -> BuildAttempt:
        previous = self.read()
        directory: Path | None = None
        published = False
        try:
            problems = self._citation_problems(blockers())
            attempt = BuildAttempt(**previous.publication().model_dump(), previous=previous.previous, ok=False)
            if not problems:
                generation = "build-" + secrets.token_hex(4)
                os.mkdir(generation, mode=0o700, dir_fd=generations)
                directory = self.generations / generation
                self._check_generations(generations)
                if not stat.S_ISDIR(os.stat(generation, dir_fd=generations, follow_symlinks=False).st_mode):
                    raise ValueError("invalid build directory")
                built = compile_in(directory)
                attempt.log_tail = built.log_tail
                problems.extend(
                    BuildProblem(
                        severity="warning" if problem.severity == "warning" else "error",
                        message=problem.message, path=problem.path, line=problem.line,
                    )
                    for problem in built.problems
                )
                problems.extend(self._citation_problems(blockers()))
                deps = built.dependencies
                if current_rev() != source_rev or (deps is not None and deps != deps.current(*dependency_roots)):
                    problems.append(BuildProblem(
                        kind="source_changed", message="Paper inputs changed during the build. Compile again.",
                    ))
                if built.ok and built.pdf and built.pdf.is_file() and not any(
                    problem.severity == "error" for problem in problems
                ):
                    cancel = child_cancel.get()
                    if cancel is not None and cancel.is_set():
                        raise subprocess.SubprocessError("build cancelled")
                    name = str(built.pdf.relative_to(self.directory))
                    if not built.pdf.is_relative_to(directory) or not self._valid_pdf(name):
                        raise ValueError("invalid build PDF path")
                    if copy_beside is not None:
                        copy_beside(built.pdf)
                    attempt.pdf = name
                    attempt.generation = secrets.token_hex(16)
                    attempt.previous = previous.publication() if previous.pdf else None
                    attempt.dependencies = deps
                    attempt.pdf_rev = deps.stamp(source_rev) if deps else source_rev
                    attempt.ok = True
                elif not any(problem.severity == "error" for problem in problems):
                    problems.append(BuildProblem(kind="build_error", message="The build did not produce a usable PDF."))
            attempt.problems = problems
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            attempt = BuildAttempt(
                **previous.publication().model_dump(), previous=previous.previous, ok=False, error=str(exc),
                problems=[BuildProblem(
                    kind="source_changed" if isinstance(exc, revision.InputChanged) else "build_error",
                    message=str(exc),
                )],
            )
        try:
            self._check_generations(generations)
            atomic_write(self.manifest, attempt.model_dump_json().encode())
            published = attempt.ok is True
            if published and directory is not None:
                # Leave the previous generation readable for requests that already
                # resolved its path. Discard older generations from this slot.
                keep = {directory.name}
                previous_parts = Path(previous.pdf or "").parts
                if len(previous_parts) > 1 and previous_parts[0] == self.generations.name:
                    keep.add(previous_parts[1])
                for old in os.listdir(generations):
                    if _GENERATION.fullmatch(old) and old not in keep:
                        _discard_tree(generations, old)
            return attempt
        finally:
            if directory is not None and not published:
                _discard_tree(generations, directory.name)

    @staticmethod
    def _citation_problems(keys: list[str]) -> list[BuildProblem]:
        return [
            BuildProblem(
                kind="unverified_ai_bib", key=key,
                message=f"AI-introduced citation {key} needs a verified registry record.",
            )
            for key in keys
        ]
