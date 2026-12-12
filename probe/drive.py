"""Drive the real browser, and read back what is on the screen.

`ui/` has no test runner. A green `./check.sh` means the types agree and the
bundle builds; it has never meant that a feature works, and twice now a change
has shipped clean and done nothing at all. This is the answer: open the page
Galley really serves, click what a person would click, and check what is drawn.

Run it with `./probe/run.sh`. It wants a Chromium — Playwright's is fine — and
it never touches the real paper; `fixture.py` builds a throwaway project for it.

Each check is one sentence about what you should see. When one fails, the
sentence is the bug report.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

import websockets

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fixture  # noqa: E402  — the probe and the fixture agree on the sentences

CHROME = os.environ.get(
    "GALLEY_PROBE_CHROME",
    os.path.expanduser("~/.cache/ms-playwright/chromium-1117/chrome-linux/chrome"),
)
PORT = int(os.environ.get("GALLEY_PROBE_CDP", "9223"))
# With a trailing slash. Under the hub this is http://…/p/<name>/, so a request
# made from the page below is written relative ("api/…"), never from the root.
APP = os.environ.get("GALLEY_PROBE_APP", "http://127.0.0.1:8127/")
HERE = os.environ.get("GALLEY_PROBE_DIR", "/tmp/galley-probe")

fails: list[str] = []
#: The worktree the seeded session works in, so a check can look inside it.
REVIEW_TREE = None
#: The checkout standing in for another agent's, so a check can look in it too.
FOREIGN_TREE = None
FOREIGN_BRANCH = "codex/probe-2026-09-18"
#: And its id, so a chat log can be put in front of the browser.
REVIEW_SESSION = None

#: What the agent says, as it really says it: Markdown. Written straight into
#: the events table, because the alternative is paying for a turn.
CHAT = [
    ("prompt", {"text": "Check the claim in section 2."}),
    ("text", {"role": "assistant", "text": (
        "I read `main.tex` and the claim **does not hold** as written.\n\n"
        "- The kernel check is *necessary*, not sufficient.\n"
        "- The second sentence cites no number.\n\n"
        "Here is what I would write instead:\n\n"
        "```latex\n\\section{Method}\nThe kernel ratifies the term.\n```\n\n"
        "| cell | loss |\n| --- | ---: |\n| N9p1 | 4.887 |\n\n"
        "<script>window.__chat_pwned = true</script>\n"
    )}),
]


def seed_chat(session_id):
    """A conversation in the log, without an agent and without a turn.

    The SSE route replays the durable log before it subscribes, so a row
    written here is exactly what a tab reconnecting after a real turn sees.
    """
    import sqlite3

    db = sqlite3.connect(f"{HERE}/project/state/galley.db")
    with db:
        for kind, payload in CHAT:
            db.execute(
                "INSERT INTO events (session_id, kind, payload_json, ts)"
                " VALUES (?, ?, ?, ?)",
                (session_id, kind, json.dumps(payload), time.time()),
            )
        # Enough filler to make the log taller than the pane, so scrolling is
        # a real gesture rather than a no-op.
        for i in range(40):
            db.execute(
                "INSERT INTO events (session_id, kind, payload_json, ts)"
                " VALUES (?, ?, ?, ?)",
                (session_id, "text", json.dumps(
                    {"role": "assistant", "text": f"Paragraph {i} of the working out."}
                ), time.time()),
            )
    db.close()

def check(name, ok, detail=""):
    print(("  ok   " if ok else "  FAIL ") + name + ("" if ok else f"  <- {detail}"))
    if not ok:
        fails.append(name)

class Page:
    def __init__(self, ws):
        self.ws, self.n, self.noise = ws, 0, []

    def _note(self, msg):
        method = msg.get("method")
        if method == "Runtime.exceptionThrown":
            self.noise.append(msg["params"]["exceptionDetails"].get("text", "exception"))
        elif method == "Runtime.consoleAPICalled" and msg["params"]["type"] in ("error", "warning"):
            args = " ".join(str(a.get("value", a.get("description", ""))) for a in msg["params"]["args"])
            self.noise.append(f'{msg["params"]["type"]}: {args}')

    async def send(self, method, **params):
        self.n += 1
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            self._note(msg)
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})

    async def js(self, expr):
        out = await self.send(
            "Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True
        )
        if "exceptionDetails" in out:
            raise RuntimeError(out["exceptionDetails"].get("text"), expr[:80])
        return out["result"].get("value")

    async def until(self, expr, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if await self.js(expr):
                return True
            await asyncio.sleep(0.1)
        return False

    async def open_file(self, path):
        await self.js(f'document.querySelector(\'[data-path="{path}"]\').click()')
        await self.until(f'document.querySelector(".editor-bar .path")?.title === "{path}"')
        await asyncio.sleep(0.4)

    async def click_at(self, selector, fx=0.5, fy=0.5):
        """A real click at a point inside an element, in page coordinates.

        Not `element.click()`: *where* in the sentence you clicked is the thing
        under test, and a synthetic click carries no coordinates."""
        spot = await self.js(
            "(() => { const r = document.querySelector(%r)?.getBoundingClientRect();"
            " return r ? {x: r.left + r.width * %s, y: r.top + r.height * %s} : null })()"
            % (selector, fx, fy)
        )
        if not spot:
            return False
        for kind in ("mousePressed", "mouseReleased"):
            await self.send("Input.dispatchMouseEvent", type=kind, x=spot["x"], y=spot["y"],
                            button="left", clickCount=1)
        await asyncio.sleep(0.25)
        return True

    async def chord(self, key, code, vk, modifiers=0):
        for kind in ("keyDown", "keyUp"):
            await self.send("Input.dispatchKeyEvent", type=kind, key=key, code=code,
                            windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk,
                            modifiers=modifiers)
        await asyncio.sleep(0.35)

    async def ctrl_s(self):
        await self.chord("s", "KeyS", 83, modifiers=2)

    async def shot(self, name):
        out = await self.send("Page.captureScreenshot", format="png")
        open(f"{HERE}/{name}.png", "wb").write(base64.b64decode(out["data"]))


def seed_review():
    """A session with changes in it, made without starting an agent.

    The review pane is the surface that matters most and the one nothing could
    reach: putting a diff in front of the browser used to mean paying for a
    turn. `start: false` builds the worktree and stops there; the commit below
    is the one the turn would have ended with, so the pane cannot tell the
    difference. Returns the worktree path, or None if the server refused.
    """
    body = json.dumps({"prompt": "probe: rewrite two sentences", "start": False}).encode()
    request = urllib.request.Request(
        f"{APP}api/sessions", body, {"Content-Type": "application/json"}
    )
    row = json.load(urllib.request.urlopen(request))
    tree = row["worktree_path"]
    target = f"{tree}/main.tex"
    with open(target, encoding="utf-8") as handle:
        text = handle.read()
    for was, now in fixture.PROPOSED:
        assert was in text, was
        text = text.replace(was, now)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(text)
    subprocess.run(
        ["git", "-C", tree, "-c", "user.email=probe@galley", "-c", "user.name=probe",
         "commit", "-qam", "probe: proposed changes"],
        check=True,
    )
    globals()["REVIEW_SESSION"] = row["id"]
    return tree


def seed_foreign(paper):
    """A branch with its own checkout and work nobody has committed.

    Galley did not make this one, so it is read from disk exactly as it stands —
    which is the case that matters. The branch this was written for sat as nine
    edited, uncommitted files for most of an afternoon, and a review that could
    only read commits would have shown an empty branch.

    Two files, so the review has something to triage and opens on the list.
    The sentences come from the fixture so the probe and the paper cannot drift.
    """
    tree = f"{HERE}/elsewhere"
    shutil.rmtree(tree, ignore_errors=True)
    subprocess.run(["git", "-C", paper, "worktree", "prune"], check=True)
    subprocess.run(
        ["git", "-C", paper, "worktree", "add", "-q", "-b", FOREIGN_BRANCH, tree, "master"],
        check=True,
    )
    with open(f"{tree}/main.tex", encoding="utf-8") as handle:
        text = handle.read()
    was, now = fixture.PROPOSED[0]
    assert was in text, was
    with open(f"{tree}/main.tex", "w", encoding="utf-8") as handle:
        handle.write(text.replace(was, now))
    with open(f"{tree}/preamble.tex", "a", encoding="utf-8") as handle:
        handle.write("\n%% a line another agent added\n")
    return tree


async def main():
    # A fresh profile every run. The bundle is content-hashed but index.html is
    # not, so a kept cache serves the last build and the run silently checks
    # code that is no longer there — which cost an afternoon once already.
    shutil.rmtree(f"{HERE}/chrome", ignore_errors=True)
    # Before the page loads, so the session is in the first list it fetches.
    global REVIEW_TREE, FOREIGN_TREE
    REVIEW_TREE = seed_review()
    seed_chat(REVIEW_SESSION)
    FOREIGN_TREE = seed_foreign(f"{HERE}/project/paper")
    print(f"seeded a session to review: {REVIEW_TREE}")
    print(f"seeded another agent's branch:  {FOREIGN_TREE}")
    chrome = subprocess.Popen(
        [CHROME, "--headless=new", "--password-store=basic", f"--remote-debugging-port={PORT}", "--no-sandbox",
         "--disable-gpu", "--window-size=1600,1000", f"--user-data-dir={HERE}/chrome", APP],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=1)
                break
            except Exception:
                await asyncio.sleep(0.3)
        target = None
        for _ in range(60):
            pages = [t for t in json.load(urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}/json/list")) if t["type"] == "page"]
            if pages:
                target = pages[0]
                break
            await asyncio.sleep(0.3)
        async with websockets.connect(target["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024) as ws:
            page = Page(ws)
            await page.send("Runtime.enable")
            await page.send("Page.enable")
            await run(page)
    finally:
        chrome.terminate()
    print("\n" + ("ALL GREEN" if not fails else f"{len(fails)} FAILED: " + ", ".join(fails)))
    return 1 if fails else 0


async def run(page):
    check("the app loads", await page.until('!!document.querySelector(".ide")', 20))
    await page.js('document.fonts.ready')
    check("the house face has loaded", await page.js('[...document.fonts].some(f => f.family === "Shantell Sans" && f.status === "loaded")'))
    check("the pencil marks have loaded", await page.js('getComputedStyle(document.documentElement).getPropertyValue("--mark-box").includes("url(")'))
    check("the light sheet uses paper", await page.js('getComputedStyle(document.body).backgroundColor') == 'rgb(251, 249, 243)')
    await page.shot('style-light')
    await page.send('Emulation.setEmulatedMedia', features=[{'name': 'prefers-color-scheme', 'value': 'dark'}])
    check("the dark sheet follows the system", await page.js('getComputedStyle(document.body).backgroundColor') == 'rgb(61, 60, 57)')
    await page.shot('style-dark')
    await page.send('Emulation.setEmulatedMedia', features=[{'name': 'prefers-color-scheme', 'value': 'light'}])
    check("the rail lists the project",
          await page.until('!!document.querySelector(\'[data-path="README.md"]\')'))

    print("\n-- markdown --")
    await page.open_file("README.md")
    check("a preview pane appears", await page.until('!!document.querySelector(".preview-pane")'))
    check("it says which kind", await page.js('document.querySelector(".preview-pane .chip")?.textContent') == "Markdown")
    check("the heading is drawn", await page.js('document.querySelector(".md h1")?.textContent') == "Probe paper")
    check("bold survives", await page.js('!!document.querySelector(".md strong")'))
    check("the table has both rows",
          await page.js('document.querySelectorAll(".md tbody tr").length') == 2)
    check("numbers are right-aligned",
          await page.js('getComputedStyle(document.querySelector(".md tbody td:last-child")).textAlign') == "right")
    check("the code block is drawn",
          "loss_mask" in (await page.js('document.querySelector(".md pre.md-code")?.textContent') or ""))
    check("a task list gets checkboxes",
          await page.js('document.querySelectorAll(".md li.md-task input").length') == 2)
    check("a task sits on one line with its box",
          await page.js('(()=>{const li=document.querySelector(".md li.md-task");'
                        'const box=li.querySelector("input").getBoundingClientRect();'
                        'const label=li.querySelector("span").getBoundingClientRect();'
                        'return Math.abs(box.top - label.top) < 8 && box.right <= label.left + 1'
                        ' && box.width < 30})()'))
    check("a plain list item is one line too",
          await page.js('document.querySelectorAll(".md ul li > p").length') == 0)
    check("the ticked one is ticked",
          await page.js('[...document.querySelectorAll(".md li.md-task input")].map(i=>i.checked).join()') == "false,true")
    src = await page.js('document.querySelector(".md img")?.getAttribute("src")')
    check("a repo figure is served by Galley", "/api/blob?" in (src or ""), src)
    check("the figure actually loads",
          await page.until('document.querySelector(".md img")?.naturalWidth > 0'))
    check("an outside link stays a link",
          await page.js('document.querySelector(\'.md a[href^="https"]\')?.target') == "_blank")

    print("\n-- markdown cannot run --")
    check("no script from the file ran", await page.js('window.__pwned === undefined'))
    check("raw HTML is shown as text",
          "<script>" in (await page.js('document.querySelector(".md .md-html")?.textContent') or ""))
    check("no script element was created",
          await page.js('document.querySelectorAll(".md script").length') == 0)
    check("a javascript: link is not a link",
          await page.js('!!document.querySelector(\'.md a[href^="javascript"]\')') is False)

    print("\n-- the preview follows what you type --")
    await page.js('document.querySelector(".cm-content").focus()')
    await page.send("Input.insertText", text="ZZTOPMARKER ")
    ok = await page.until('document.querySelector(".md")?.textContent.includes("ZZTOPMARKER")', 5)
    check("typing reaches the preview", ok)
    check("the pane says it is live",
          "live" in (await page.js('document.querySelector(".preview-pane .pdf-bar")?.textContent') or ""))
    # Put it back so the file on disk is never dirty for the next checks.
    for _ in range(12):
        await page.send("Input.dispatchKeyEvent", type="keyDown", windowsVirtualKeyCode=8, nativeVirtualKeyCode=8, key="Backspace")
        await page.send("Input.dispatchKeyEvent", type="keyUp", windowsVirtualKeyCode=8, nativeVirtualKeyCode=8, key="Backspace")
    await asyncio.sleep(0.4)

    print("\n-- a link inside the preview opens the file --")
    await page.js('[...document.querySelectorAll(".md button.md-link")].find(b=>b.title==="notes.md").click()')
    opened = await page.until('document.querySelector(".editor-bar .path")?.title === "notes.md"', 5)
    check("a relative link opens that file", opened)
    check("and the preview follows it",
          await page.until('document.querySelector(".md h1")?.textContent === "Notes"', 5))

    print("\n-- json --")
    await page.open_file("config.json")
    check("the JSON pane appears", await page.until('!!document.querySelector(".json-view")'))
    check("keys are coloured apart from values",
          await page.js('document.querySelectorAll(".json-view .j-key").length') >= 8)
    check("it is indented, not one line",
          (await page.js('document.querySelector(".json-view pre")?.textContent') or "").count("\n") > 8)
    check("null keeps its own colour",
          await page.js('!!document.querySelector(".json-view .j-null")'))

    print("\n-- tables --")
    await page.open_file("table.csv")
    check("a csv is a table", await page.until('!!document.querySelector(".table-view table")'))
    check("a quoted comma stays one cell",
          await page.js('document.querySelector(".table-view tbody tr td:last-child")?.textContent') == "a value, quoted")
    check("the footer counts the rows",
          "2 of 2 rows" in (await page.js('document.querySelector(".table-foot")?.textContent') or ""))
    await page.open_file("cells.tsv")
    check("a tsv is a table too",
          await page.js('document.querySelectorAll(".table-view tbody tr").length') == 2)

    print("\n-- files the editor used to refuse --")
    await page.open_file("helper.ts")
    check("a .ts opens as text",
          "helper" in (await page.js('document.querySelector(".cm-content")?.textContent') or ""))
    check("and is editable",
          await page.js('document.querySelector(".editor-bar")?.textContent.includes("read-only")') is False)
    check("no preview for it",
          await page.js('!!document.querySelector(".preview-pane")') is False)

    await page.open_file("old.bib")
    check("a non-UTF-8 file is readable",
          "@book" in (await page.js('document.querySelector(".cm-content")?.textContent') or ""))
    check("and locked, with the reason",
          "read-only · not UTF-8" in (await page.js('document.querySelector(".editor-bar")?.textContent') or ""))

    await page.open_file("big.log")
    check("a huge file shows its front",
          "read-only · first part only" in (await page.js('document.querySelector(".editor-bar")?.textContent') or ""))

    await page.open_file("blob.txt")
    check("a payload is not decoded",
          "read-only · not text" in (await page.js('document.querySelector(".editor-bar")?.textContent') or ""))
    check("and is not handed to the renderer",
          await page.js('document.querySelectorAll(".binary-view iframe").length') == 0)
    check("it says so in words instead",
          "25 bytes" in (await page.js('document.querySelector(".binary-view")?.textContent') or ""))

    await page.open_file("figures/plot.png")
    check("a picture is still drawn",
          await page.until('document.querySelector(".binary-view img")?.naturalWidth > 0', 5))

    print("\n-- back to the paper --")
    await page.open_file("main.tex")
    check("a .tex leaves the PDF alone",
          await page.js('!!document.querySelector(".preview-pane")') is False)
    check("the PDF pane is still there",
          await page.js('!!document.querySelector(".pdf-pane")'))

    await page.open_file("README.md")
    await page.until('!!document.querySelector(".preview-pane")')
    await asyncio.sleep(0.6)
    await page.shot("readme")
    await page.open_file("config.json")
    await asyncio.sleep(0.4)
    await page.shot("json")
    await page.open_file("table.csv")
    await asyncio.sleep(0.4)
    await page.shot("csv")

    await page.open_file("README.md")
    await page.until('!!document.querySelector(".preview-pane")')
    await page.js('[...document.querySelectorAll(".preview-pane button")].find(b=>b.textContent.includes("PDF")).click()')
    check("PDF › puts the preview away",
          await page.until('!!document.querySelector(".preview-pane") === false', 5))
    await page.open_file("notes.md")
    check("and the next file still previews",
          await page.until('!!document.querySelector(".preview-pane")', 5))

    print("\n-- typing is saving --")
    helper = f"{HERE}/project/paper/helper.ts"
    await page.open_file("helper.ts")
    await page.js('document.querySelector(".cm-content").focus()')
    await page.send("Input.insertText", text="// probe\n")
    check("what you type reaches the disk with nothing pressed",
          await page.until(f'fetch("api/file?path=helper.ts").then(r => r.json()).then(b => (b.content || "").includes("// probe"))', 5),
          open(helper, encoding="utf-8").read()[:80])
    check("and the bar says it is saved",
          await page.until('document.querySelector(".editor-bar .save-state")?.textContent === "saved"', 5),
          await page.js('document.querySelector(".editor-bar")?.textContent'))
    check("there is no Save button to forget",
          await page.js('![...document.querySelectorAll(".editor-bar button")].some(b => b.textContent.trim() === "save")'))
    # The case that lost work: type, and open another file within the second.
    await page.js('document.querySelector(".cm-content").focus()')
    await page.send("Input.insertText", text="// and straight on\n")
    await page.open_file("notes.md")
    await asyncio.sleep(0.8)
    check("leaving a file the moment you typed still writes it",
          "// and straight on" in open(helper, encoding="utf-8").read())

    # The agent's house style comes from the project, not from Galley: its cwd
    # is this worktree, so a CLAUDE.md at the project root is read every turn
    # and Galley stays project-agnostic. Getting the file there is Galley's job.
    check("the project's own CLAUDE.md reaches the agent's worktree",
          os.path.isfile(f"{REVIEW_TREE}/CLAUDE.md"), f"{REVIEW_TREE}/CLAUDE.md")

    print("\n-- writing is recompiling --")
    if shutil.which("latexmk") is None:
        print("  skip  latexmk is not installed, so there is nothing to rebuild")
    else:
        await save_rebuilds_the_paper(page)

    print("\n-- the review pane: rewrite in place, Claude's still beside you --")
    await page.js('[...document.querySelectorAll(".session")]'
                  '.find(r => r.textContent.includes("rewrite two sentences"))?.click()')
    check("picking a chat opens its conversation",
          await page.until('!!document.querySelector(".chat .log")', 8))
    clicked = await page.until(
        '(() => { const b = [...document.querySelectorAll(".tabs button")]'
        '.find(b => b.textContent.trim().toLowerCase().startsWith("changes")); if (!b) return false;'
        ' b.click(); return true })()', 8)
    check("and its changes are one click away", clicked)
    check("both changes are listed",
          await page.until('document.querySelectorAll(".drow.change").length === 2', 8))
    check("your sentence and Claude's are side by side",
          await page.js('!!document.querySelector(".drow.change .cell.old") '
                        '&& !!document.querySelector(".drow.change .cell.new")'))

    # Reading a sentence more closely is not a decision. This was a real
    # regression the moment a single click opened the box: a stray click ticked
    # a change off the counter without a word being typed.
    await page.click_at(".drow.change .cell.old .txt", fx=0.5, fy=0.5)
    check("clicking in opens a box",
          await page.until('!!document.querySelector(".drow.change.editing textarea")', 5))
    await page.chord("Escape", "Escape", 27)
    check("leaving it untouched answers nothing",
          await page.js('document.querySelectorAll(".drow.change.rewritten").length') == 0)
    check("and both changes are still to go",
          "2 to go" in (await page.js('document.querySelector(".where")?.textContent') or ""),
          await page.js('document.querySelector(".where")?.textContent'))

    # Click near the start of your own sentence, the way you would to change a
    # word at the front of it.
    await page.click_at(".drow.change .cell.old .txt", fx=0.08, fy=0.5)
    check("clicking your sentence opens a box in that same cell",
          await page.until('document.querySelectorAll(".drow.change.editing .cell.old.writing textarea").length === 1', 5))
    check("the row keeps its three columns",
          await page.js('document.querySelector(".drow.change.editing")?.children.length') == 3)
    check("Claude's wording is still on screen beside it",
          (await page.js('document.querySelector(".drow.change.editing .cell.new")?.textContent') or "")
          .find("Acceptance is decided") >= 0)
    caret = await page.js('document.querySelector(".drow.change.editing textarea")?.selectionStart')
    length = await page.js('document.querySelector(".drow.change.editing textarea")?.value.length')
    check("the caret lands where you clicked, not at the end",
          isinstance(caret, int) and isinstance(length, int) and caret < length / 2,
          f"caret {caret} of {length}")
    check("the box has your wording in it, not Claude's",
          (await page.js('document.querySelector(".drow.change.editing textarea")?.value') or "")
          .startswith("Acceptance is therefore"))
    check("and no scrollbar hides half the comparison",
          await page.js('(() => { const t = document.querySelector(".drow.change.editing textarea");'
                        ' return t ? t.scrollHeight <= t.clientHeight + 2 : false })()'))
    await page.shot("review-editing")

    await page.send("Input.insertText", text="Kernel a")
    check("typing lands at the caret",
          (await page.js('document.querySelector(".drow.change.editing textarea")?.value') or "")
          .startswith("Kernel aAcceptance"))
    check("and marks the change as yours, rewritten",
          await page.until('!!document.querySelector(".drow.change.rewritten")', 5))

    await page.ctrl_s()
    check("Ctrl S inside the box shows what applying writes, not the browser's",
          await page.until('!!document.querySelector(".save-plan")', 5))
    check("the plan names the file it would write",
          "main.tex" in (await page.js('document.querySelector(".save-plan")?.textContent') or ""))
    await page.js('[...document.querySelectorAll(".save-plan button")].find(b=>b.textContent.trim().toLowerCase().startsWith("write")).click()')
    check("applying writes it",
          await page.until('!!document.querySelector(".save-plan") === false', 8))

    await page.open_file("main.tex")
    check("and the rewrite is really in the file now",
          "Kernel aAcceptance" in (await page.js('document.querySelector(".cm-content")?.textContent') or ""))

    # A file you saved and left must not come back marked unsaved. It used to:
    # the reply to a file read could land between the render that moved the
    # editor to the next file and the cleanup that cancels the read, and the
    # new file's text was then written under the old file's name. The rail
    # showed the dot, the browser asked "leave site?" on every close, and
    # renaming or deleting that file was refused until you saved it again.
    check("no file is marked as stuck",
          await page.js('[...document.querySelectorAll(".dirty")].length') == 0,
          await page.js('[...document.querySelectorAll(".dirty")]'
                        '.map(d => d.closest("[data-path]")?.dataset.path).join(", ")'))

    print("\n-- the chat: the conversation, the box, and the way out of one --")
    await page.js('[...document.querySelectorAll(".session")]'
                  '.find(r => r.textContent.includes("rewrite two sentences"))?.click()')
    check("the conversation opens", await page.until('!!document.querySelector(".chat .log")', 8))
    check("the conversation is there",
          await page.until('document.querySelectorAll(".log .ev.text").length > 40', 8))

    # What the agent writes is Markdown. It was being shown as the source, so
    # every list was a run of asterisks and every code block was a line of
    # backticks with the LaTeX in it.
    check("bold in a reply is bold, not asterisks",
          await page.js('!!document.querySelector(".ev.text .md strong")'))
    check("a bulleted list is bullets",
          await page.js('document.querySelectorAll(".ev.text .md ul li").length') == 2)
    check("a code fence is a code block",
          "\\section{Method}" in (await page.js(
              'document.querySelector(".ev.text .md pre.md-code")?.textContent') or ""))
    check("a table is a table",
          await page.js('document.querySelectorAll(".ev.text .md table td").length') == 2)
    check("inline code keeps its own style",
          await page.js('!!document.querySelector(".ev.text .md code")'))
    # The same renderer as the preview pane, for the same reason: it makes
    # React elements, never an HTML string. The agent quotes files back.
    check("nothing in a reply can run as script",
          await page.js('window.__chat_pwned === undefined'))

    print("\n-- reading the log without it dragging you down --")
    check("it opens at the latest, the way a chat should",
          await page.js('(() => { const l = document.querySelector(".log");'
                        ' return l.scrollHeight - l.scrollTop - l.clientHeight < 40 })()'))
    check("there is nothing to catch up on while you are at the bottom",
          await page.js('!document.querySelector(".catch-up")'))
    await page.js('document.querySelector(".log").scrollTop = 0')
    await asyncio.sleep(1.6)  # two of the rail's polls, which re-render this pane
    check("scrolling up stays scrolled up",
          await page.js('document.querySelector(".log").scrollTop') == 0)

    check("the box to write in is there, not greyed out",
          await page.js('(() => { const t = document.querySelector(".composer textarea");'
                        ' return !!t && !t.disabled })()'))
    # The seeded session has never had a turn, so there is nothing to fold,
    # and a button that could only fail is not offered.
    check("compact is not offered before the first turn",
          await page.js('![...document.querySelectorAll(".composer button")]'
                        '.some(b => b.textContent.trim().startsWith("compact"))'))
    await page.shot("chat")
    # Deleting a chat is the one thing here that cannot be undone: it is a
    # right-click, then a question that says what goes with it.
    await page.js('(() => { const r = [...document.querySelectorAll(".session")]'
                  '.find(r => r.textContent.includes("rewrite two sentences"));'
                  ' const b = r.getBoundingClientRect();'
                  ' r.dispatchEvent(new MouseEvent("contextmenu", {bubbles: true, cancelable: true,'
                  ' clientX: b.left + 20, clientY: b.top + 10})) })()')
    check("right-clicking a chat offers to delete it",
          await page.until('[...document.querySelectorAll(".tree-menu button")]'
                           '.some(b => b.textContent.startsWith("delete"))', 5))
    await page.js('[...document.querySelectorAll(".tree-menu button")]'
                  '.find(b => b.textContent.startsWith("delete")).click()')
    check("and asks first, saying what goes with it",
          await page.until('/copy of the paper/.test(document.querySelector(".dialog")?.textContent || "")', 5))
    await page.shot("delete-chat")
    await page.js('[...document.querySelectorAll(".dialog button")].find(b => b.textContent === "cancel").click()')
    await asyncio.sleep(0.6)
    check("cancel leaves the chat where it was",
          await page.js('[...document.querySelectorAll(".session")]'
                        '.filter(r => r.textContent.includes("rewrite two sentences")).length') == 1)

    print("\n-- work another agent left on a branch --")
    await review_another_agents_branch(page)

    print("\n-- a branch a deleted chat left behind --")
    await clear_a_branch_left_by_a_deleted_chat(page)

    print("\n-- a build that fails, and the button that hands it to Claude --")
    if shutil.which("latexmk") is None:
        print("  skip  latexmk is not installed, so there is no build to fail")
    else:
        await run_a_failing_build(page)

    print("\n-- files changed outside Galley --")
    repo = os.path.join(HERE, 'project', 'paper')
    vanished = os.path.join(repo, 'external-note.txt')
    with open(vanished, 'w') as f:
        f.write('A note.\n')
    subprocess.run(['git', '-C', repo, 'add', 'external-note.txt'], check=True)
    check("an external file appears without reloading the page",
          await page.until("!!document.querySelector('[data-path=\"external-note.txt\"]')", 12))
    os.unlink(vanished)
    check("an external deletion disappears without committing",
          await page.until("!document.querySelector('[data-path=\"external-note.txt\"]')", 12))

    print("\n-- a shell in the repository --")
    await use_the_terminal(page)

    check("nothing complained in the console", not page.noise, "; ".join(page.noise[:4]))


async def use_the_terminal(page):
    """Typed into beside other work, put away, reloaded over, and found as it
    was left: the shells are the server's, not the page's."""
    shown = "document.querySelector('.shell-pane:not([hidden]) .xterm-rows')"
    screen = f"({shown}?.textContent || '')"
    rail = ("[...document.querySelectorAll('.rail-link')]"
            ".find(b => b.textContent.trim() === 'terminal').click()")

    async def type_in(line):
        """A line, then Enter as a key: inserted text carries no key press."""
        await page.js("document.querySelector('.shell-pane:not([hidden]) textarea').focus()")
        if line:
            await page.send("Input.insertText", text=line)
        enter = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
        await page.send("Input.dispatchKeyEvent", type="keyDown", text="\r", **enter)
        await page.send("Input.dispatchKeyEvent", type="keyUp", **enter)

    await page.js(rail)
    check("the terminal opens", await page.until(f"!!{shown}", 15))
    await asyncio.sleep(1.0)  # the shell's own start-up files
    # Arithmetic, so the answer is on the screen only if the shell ran it.
    await type_in("cd . && echo galley-$((6*7)) && pwd")
    check("what you type is run by a shell", await page.until(f"{screen}.includes('galley-42')", 10),
          await page.js(screen))
    check("and the shell is in the paper's repository",
          await page.until(f"{screen}.replace(/\\s/g, '').includes('project/paper')", 5),
          await page.js(screen))
    check("it sits under the editor, not in place of it",
          await page.js(f"!!document.querySelector('.pane-column .pane') && !!{shown}"))
    await page.shot("terminal")

    await page.js("[...document.querySelectorAll('.rail-link')]"
                  ".find(b => b.textContent.includes('git')).click()")
    await asyncio.sleep(0.3)
    check("and stays while you look at something else", await page.js(f"{screen}.includes('galley-42')"))

    await page.js("[...document.querySelectorAll('.dock-tabs button')].find(b => b.textContent.trim() === '+').click()")
    check("a second shell is a second tab",
          await page.until("document.querySelectorAll('.dock-tab').length === 2", 10))
    await asyncio.sleep(0.8)
    await type_in("echo second-$((20+1))")
    check("which is a shell of its own",
          await page.until(f"{screen}.includes('second-21') && !{screen}.includes('galley-42')", 10),
          await page.js(screen))
    await page.js("document.querySelectorAll('.dock-tab .end')[1].click()")
    check("closing it ends it and shows the first again",
          await page.until(f"document.querySelectorAll('.dock-tab').length === 1 && {screen}.includes('galley-42')", 10),
          await page.js(screen))

    await page.js(rail)
    check("put away, the shell is hidden", await page.until(f"!{shown}", 5))
    await asyncio.sleep(0.6)  # the layout is remembered a moment after it changes
    await page.send("Page.reload")
    await page.until("!!document.querySelector('.rail-link')", 20)
    await asyncio.sleep(0.5)
    check("a reload leaves the terminal put away", not await page.js(f"!!{shown}"))
    await page.js(rail)
    check("and opening it finds the same shell, with what it printed",
          await page.until(f"{screen}.includes('galley-42')", 15), await page.js(screen))
    await type_in("echo still-$((40+2))")
    check("still listening", await page.until(f"{screen}.includes('still-42')", 10), await page.js(screen))
    check("the tab says which machine this is",
          await page.js("document.title.includes(' · ') && !!document.querySelector('.toolbar .machine')"),
          await page.js("document.title"))
    await page.js(rail)


async def clear_a_branch_left_by_a_deleted_chat(page):
    """Chats deleted before deleting took the branch left it under "other
    branches", and nothing on the rail could remove it. Deleting with the
    branch kept is how such a chat was deleted then."""
    branch = await page.js(
        '(async () => { const r = await fetch("api/sessions", {method: "POST",'
        ' headers: {"Content-Type": "application/json"},'
        ' body: JSON.stringify({prompt: "left behind by an old delete", start: false})});'
        ' const row = await r.json();'
        ' await fetch(`api/sessions/${row.id}?keep_branch=true`, {method: "DELETE"});'
        ' return row.branch })()')
    find = ('[...document.querySelectorAll(".session")]'
            '.find(r => r.textContent.includes("left behind by an old delete"))')
    check("it shows up under other branches", await page.until(f'!!{find}', 12))
    await page.js(f'(() => {{ const r = {find}; const b = r.getBoundingClientRect();'
                  ' r.dispatchEvent(new MouseEvent("contextmenu", {bubbles: true, cancelable: true,'
                  ' clientX: b.left + 20, clientY: b.top + 10})) })()')
    check("right-clicking it offers to delete it",
          await page.until('[...document.querySelectorAll(".tree-menu button")]'
                           '.some(b => b.textContent.startsWith("delete"))', 5))
    await page.js('[...document.querySelectorAll(".tree-menu button")]'
                  '.find(b => b.textContent.startsWith("delete")).click()')
    check("and asks, saying the chat is already gone",
          await page.until('/chat was deleted earlier/.test(document.querySelector(".dialog")?.textContent || "")', 5))
    await page.js('document.querySelector(".dialog button.danger").click()')
    check("delete takes it off the rail", await page.until(f'!{find}', 12))
    gone = await page.js(f'fetch("api/branches").then(r => r.json()).then(bs => !bs.some(b => b.branch === {branch!r}))')
    check("and the branch is gone from git", gone)

    # A branch nobody here made could be the only copy of someone's work.
    await page.js('(() => { const r = [...document.querySelectorAll(".session")]'
                  '.find(r => r.textContent.includes("codex/probe")); const b = r.getBoundingClientRect();'
                  ' r.dispatchEvent(new MouseEvent("contextmenu", {bubbles: true, cancelable: true,'
                  ' clientX: b.left + 20, clientY: b.top + 10})) })()')
    await asyncio.sleep(0.4)
    check("a branch Galley did not make offers no delete",
          not await page.js('!!document.querySelector(".tree-menu")'))


async def review_another_agents_branch(page):
    """A branch Galley did not write, reviewed the way a session is.

    Everything here is about the case the feature exists for: work that another
    agent left in its own checkout, some of it not committed, which Galley must
    read as it stands and must never write to.
    """
    check("a branch nobody chatted about is not mixed in with the chats",
          not await page.js('[...document.querySelectorAll(".session")].some(x => x.textContent.includes("codex/probe"))'))
    await page.js('document.querySelector(".tiny.others")?.click()')
    there = await page.until(
        '[...document.querySelectorAll(".session")].some(x => x.textContent.includes("codex/probe"))',
        10)
    check("it is under other branches", there)
    rows = await page.js(
        '[...document.querySelectorAll(".session")].map(x => x.textContent)') or []
    check("and the rail says its work is not committed",
          any("uncommitted" in row for row in (rows or []) if "codex/probe" in row), rows)

    await page.js('[...document.querySelectorAll(".session")]'
                  '.find(r => r.textContent.includes("codex/probe"))?.click()')
    check("picking it opens the review rather than a chat it does not have",
          await page.until('!!document.querySelector(".overview")', 8))
    check("and offers no conversation it does not have",
          await page.js('![...document.querySelectorAll(".tabs button")]'
                        '.some(b => b.textContent.trim().toLowerCase().startsWith("conversation"))'))

    check("the review opens on the files it changed, not on sentence one",
          await page.until('document.querySelectorAll(".orow").length === 2', 8))
    check("each file says how much of it moved",
          await page.js('!!document.querySelector(".orow .lines .plus") '
                        '&& !!document.querySelector(".orow .bar .fill")'))
    await page.shot("branch-overview")

    # The file it edited but never committed. Reading the commit would show
    # nothing here, which is the whole reason the disk is read.
    check("a file it edited and never committed is in the list",
          await page.js('[...document.querySelectorAll(".orow .path .base")]'
                        '.some(p => p.textContent === "preamble.tex")'))

    # The name is the way in: it is the thing you are choosing between.
    await page.js('(() => { const row = [...document.querySelectorAll(".orow")]'
                  '.find(r => r.querySelector(".path .base")?.textContent === "main.tex");'
                  ' row.querySelector(".oname").click() })()')
    check("opening one gets you the sentences",
          await page.until('document.querySelectorAll(".drow.change").length >= 1', 8))
    check("the other column is headed with the branch, not with Claude",
          "codex/probe" in (await page.js('document.querySelector(".col-head.theirs")?.textContent') or ""),
          await page.js('document.querySelector(".col-head.theirs")?.textContent'))
    await page.shot("branch-review")

    # Back to the list, and answer a whole file from there.
    await page.js('[...document.querySelectorAll(".merge-bar button")]'
                  '.find(b => b.textContent.toLowerCase().includes("files"))?.click()')
    await page.until('!!document.querySelector(".overview")', 8)
    # The name opens the file; the tick answers the whole of it. Same two marks
    # the gutter uses for one sentence.
    await page.js('(() => { const row = [...document.querySelectorAll(".orow")]'
                  '.find(r => r.querySelector(".path .base")?.textContent === "preamble.tex");'
                  ' row.querySelector(".oacts button.take").click() })()')
    check("taking a whole file from the list answers every change in it",
          await page.until('(() => { const row = [...document.querySelectorAll(".orow")]'
                           '.find(r => r.querySelector(".path .base")?.textContent === "preamble.tex");'
                           ' return !!row && row.classList.contains("done") })()', 8))

    before = open(f"{FOREIGN_TREE}/preamble.tex", encoding="utf-8").read()
    await page.js('[...document.querySelectorAll(".merge-bar button")]'
                  '.find(b => b.textContent.trim().toLowerCase().startsWith("apply"))?.click()')
    check("apply says what it is about to write", await page.until('!!document.querySelector(".save-plan")', 8))
    await page.js('document.querySelector(".save-plan button.primary")?.click()')
    check("and writes it into your working copy",
          await page.until('!!document.querySelector(".notice.good")', 10))

    paper = f"{HERE}/project/paper/preamble.tex"
    check("your copy has their line in it now",
          "a line another agent added" in open(paper, encoding="utf-8").read())
    check("and their checkout was not touched",
          open(f"{FOREIGN_TREE}/preamble.tex", encoding="utf-8").read() == before)
    check("nor was their index",
          subprocess.run(["git", "-C", FOREIGN_TREE, "diff", "--cached", "--name-only"],
                         capture_output=True, text=True).stdout == "")


async def save_rebuilds_the_paper(page):
    """Writing starts a build, the way it does in Overleaf.

    Only for a file the paper is built from: saving a note must not set
    latexmk going. And only for the accepted build — the editor writes to the
    paper's working copy and never to a branch, so a save cannot make a
    proposed or a marked-up build stale.

    This section has to come before the merge pane. `Input.insertText` stops
    arriving at the editor once the merge pane has had the keyboard — the
    editor is still editable and still focused, so it is the CDP side that
    gives up, not Galley. An hour went into that; the order is the fix.
    """
    await page.open_file("notes.md")
    await page.click_at(".cm-content", 0.2, 0.1)
    await page.until('/built in/.test(document.querySelector(".pdf-bar")?.textContent || "")', 60)
    before = await page.js('document.querySelector(".pdf-bar")?.textContent')
    await page.send("Input.insertText", text="A note, which prints nothing.\n")
    await asyncio.sleep(1.8)
    check("writing a note does not set latexmk going",
          await page.js('document.querySelector(".pdf-bar")?.textContent') == before,
          await page.js('document.querySelector(".pdf-bar")?.textContent'))

    # `preamble.tex`, not `main.tex`: the merge pane is about to show the
    # sentences in main.tex, and a line typed here would arrive inside one of
    # them. The rule is about what a file is, not which file it is.
    await page.open_file("preamble.tex")
    await page.click_at(".cm-content", 0.2, 0.1)
    typed_at = time.time()
    await page.send("Input.insertText", text="% harmless to the build\n")
    check("writing the paper builds it, with nothing pressed",
          await page.until('/compiling/.test(document.querySelector(".pdf-bar .primary")'
                           '?.textContent || "")', 25),
          await page.js('document.querySelector(".pdf-bar")?.textContent'))
    check("and the rail stops calling it unsaved",
          await page.until('!document.querySelector(\'[data-path="preamble.tex"] .dirty\')', 8),
          "the dot in the file rail is still there")
    check("and the paper on screen is the one you just saved",
          await page.until('/built in/.test(document.querySelector(".pdf-bar")'
                           '?.textContent || "")', 60),
          await page.js('document.querySelector(".pdf-bar")?.textContent'))
    # The PDF with the paper's name, beside its source, is that build too. It
    # had stayed as old as the last latexmk anyone ran by hand.
    beside = os.path.join(HERE, 'project', 'paper', 'main.pdf')
    check("and the PDF beside main.tex is that build, not an older one",
          os.path.isfile(beside) and os.path.getmtime(beside) > typed_at)

    # And a copy of it open in the middle is read again, not left a build behind.
    await page.until("!!document.querySelector('[data-path=\"main.pdf\"]')", 12)
    await page.open_file("main.pdf")
    first = await page.until('document.querySelector(".binary-view iframe")?.getAttribute("src")', 8)
    await page.until('!document.querySelector(".pdf-bar .primary")?.disabled', 30)
    await page.js('document.querySelector(".pdf-bar .primary").click()')
    check("the PDF open in the middle reloads when the paper is rebuilt",
          await page.until(f'(s => s && s !== {json.dumps(first)})'
                           '(document.querySelector(".binary-view iframe")?.getAttribute("src"))', 60),
          first)


async def run_a_failing_build(page):
    """Break the paper, compile it, and check what the pane offers.

    The button is never pressed. Pressing it starts a real agent turn on a real
    model, and nothing else in this probe spends money; what can be checked for
    free is that the button appears exactly when there is something to send,
    and that the words behind it name the line that broke.
    """
    paper = f"{HERE}/project/paper/main.tex"
    with open(paper, encoding="utf-8") as handle:
        whole = handle.read()
    broken = whole.replace(
        "We train on the serialisation of the term itself.",
        "We train on the \\thisCommandDoesNotExist of the term itself.",
    )
    assert broken != whole, "the fixture sentence moved"
    line = next(
        n for n, text in enumerate(broken.splitlines(), 1) if "thisCommandDoesNotExist" in text
    )
    with open(paper, "w", encoding="utf-8") as handle:
        handle.write(broken)

    async def recompile():
        return await page.until(
            '(() => { const b = [...document.querySelectorAll(".pdf-bar button")]'
            '.find(b => b.textContent.trim().toLowerCase() === "compile");'
            ' if (!b || b.disabled) return false; b.click(); return true })()', 60
        )

    check("Compile runs", await recompile())
    check("the failure is reported",
          await page.until('!!document.querySelector(".pdf-problems.failed")', 90))
    listed = await page.js('document.querySelector(".pdf-problem-list")?.textContent') or ""
    check("the error names the line that broke", f"main.tex:{line}" in listed, listed[:120])
    check("and the pane offers to hand it to Claude",
          await page.until('!!document.querySelector(".ask-fix")', 5))
    check("the button is ready to press",
          await page.js('document.querySelector(".ask-fix")?.disabled') is False)
    check("the count is not inflated by latexmk's own verdict",
          "1 error" in (await page.js('document.querySelector(".pdf-problems-head")?.textContent') or ""),
          await page.js('document.querySelector(".pdf-problems-head")?.textContent'))
    await page.shot("compile-failed")

    asked = json.load(urllib.request.urlopen(f"{APP}api/compile")).get("fix_prompt") or ""
    check("the request names the file and the line", f"main.tex:{line}" in asked, asked[:160])
    check("it carries the log as well", "The end of the log" in asked)
    check("and tells Claude not to reword the paper",
          "do not reword, reformat or rewrap anything you are not fixing" in asked)

    with open(paper, "w", encoding="utf-8") as handle:
        handle.write(whole)
    check("Compile runs again", await recompile())
    check("a paper that builds stops asking",
          await page.until('!document.querySelector(".ask-fix")', 90))
    check("and nothing is left marked failed",
          await page.js('!document.querySelector(".pdf-problems.failed")'))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
