"""A small ask, answered where you are.

A chat is the right size for a change you will want to review: an agent, a
branch of its own, the whole paper to read, a model that thinks first. Asked
to tighten one sentence, all of that is eight seconds before the first word
and a review pane after it.

This is the other size. The passage and the paragraphs around it go straight
to a fast model with no tools and no branch, and the replacement streams back
into the editor in about a second, for you to take or leave. Nothing on disk
changes until you take it, and then it is an edit of yours, undone with
Ctrl+Z.

Each ask is a conversation of its own, so "shorter" a moment later refines
the last answer rather than starting again. The CLI behind it is started when
you open the ask box, not when you send, so by then it is ready.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from ..config import Config, child_env

#: How much of the file on each side of the passage the model is shown.
CONTEXT_CHARS = 2400

#: How long a started CLI, or a finished ask, is kept for the next one.
IDLE_SECONDS = 240.0

#: How many asks are kept open for a follow-up at once.
KEPT = 4

SYSTEM = (
    "You edit one passage of a document for its author, who is looking at it "
    "in an editor and will put your reply in its place.\n\n"
    "Reply with the replacement for the passage and nothing else: no preamble, "
    "no quotation marks or code fence around it, no explanation after it. Keep "
    "what the instruction did not ask you to change: the markup (LaTeX "
    "commands, citations, labels, references, maths), the author's spelling "
    "convention, and the way the lines are broken. Change the wording as "
    "little as the instruction allows.\n\n"
    "The text before and after the passage is there so that your reply reads "
    "correctly in its place. Never repeat it.\n\n"
    "If the instruction is a question about the passage rather than a request "
    "to change it, answer in a few plain sentences that begin with `NOTE:`."
)


@dataclass(frozen=True)
class Passage:
    """What was selected, and what stands on either side of it."""

    path: str
    text: str
    before: str = ""
    after: str = ""

    def prompt(self, instruction: str) -> str:
        parts = [f"The passage is in `{self.path}`."]
        if self.before.strip():
            parts.append(f"<before>\n{self.before[-CONTEXT_CHARS:]}\n</before>")
        parts.append(f"<passage>\n{self.text}\n</passage>")
        if self.after.strip():
            parts.append(f"<after>\n{self.after[:CONTEXT_CHARS]}\n</after>")
        parts.append(f"Instruction: {instruction.strip()}")
        return "\n\n".join(parts)


class _Line:
    """One started CLI, and the task that owns it.

    The SDK's client has to be connected, used and disconnected from one task,
    so nothing else touches it: an ask is put on `asks` with a queue for its
    answer, and the task works through them in order.
    """

    def __init__(self, options: ClaudeAgentOptions) -> None:
        self.asks: asyncio.Queue[tuple[str, asyncio.Queue] | None] = asyncio.Queue()
        self.used = time.monotonic()
        self.task = asyncio.create_task(self._run(options), name="galley-quick")

    async def _run(self, options: ClaudeAgentOptions) -> None:
        client = ClaudeSDKClient(options)
        waiting: asyncio.Queue | None = None
        try:
            await client.connect()
            while (item := await self.asks.get()) is not None:
                prompt, waiting = item
                await self._answer(client, prompt, waiting)
                waiting.put_nowait(None)
                waiting = None
        except Exception as exc:  # noqa: BLE001 - said to whoever is waiting
            # Not signed in, the CLI missing, a rate limit: the ask in hand
            # and any behind it are told, rather than left waiting.
            while True:
                if waiting is not None:
                    waiting.put_nowait({"error": str(exc) or type(exc).__name__})
                    waiting.put_nowait(None)
                try:
                    item = self.asks.get_nowait()
                except asyncio.QueueEmpty:
                    break
                waiting = item[1] if item else None
        finally:
            with contextlib.suppress(Exception):
                await client.disconnect()

    @staticmethod
    async def _answer(client: ClaudeSDKClient, prompt: str, out: asyncio.Queue) -> None:
        await client.query(prompt)
        sent = ""
        async for message in client.receive_response():
            name = type(message).__name__
            if name == "StreamEvent":
                event = getattr(message, "event", None) or {}
                delta = event.get("delta") or {}
                if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                    sent += delta.get("text") or ""
                    out.put_nowait({"text": delta.get("text") or ""})
            elif name == "AssistantMessage":
                # The finished block. With streaming on it repeats what the
                # deltas already said; without, it is the first we hear.
                whole = "".join(getattr(b, "text", "") or "" for b in getattr(message, "content", []) or [])
                if whole.startswith(sent) and len(whole) > len(sent):
                    out.put_nowait({"text": whole[len(sent):]})
                    sent = whole
            elif name == "ResultMessage":
                if getattr(message, "is_error", False):
                    out.put_nowait({"error": str(getattr(message, "result", "") or "the model refused the ask")})
                return

    def close(self) -> None:
        """Stop, mid-answer if need be. The task disconnects on its way out."""
        self.task.cancel()


class Quick:
    """The small asks of one project."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._spare: _Line | None = None
        self._open: dict[str, _Line] = {}
        self._sweeper: asyncio.Task | None = None

    def options(self) -> ClaudeAgentOptions:
        return ClaudeAgentOptions(
            cwd=str(self.cfg.paths.paper_repo),
            # No tools at all: the passage is in the prompt, and a model with
            # nothing to call answers on its first turn.
            tools=[],
            system_prompt=SYSTEM,
            model=self.cfg.agent.quick_model,
            effort="low",
            thinking={"type": "disabled"},
            include_partial_messages=True,
            max_turns=1,
            # The same two rules as a chat: your own Claude Code settings and
            # MCP servers are not this one's business, and no inherited key
            # may bill the API instead of the subscription.
            setting_sources=[],
            strict_mcp_config=True,
            env=child_env(),
        )

    def warm(self) -> None:
        """Start a CLI now, for the ask that is about to be typed."""
        self._sweep()
        if self._spare is None or self._spare.task.done():
            self._spare = _Line(self.options())
        self._spare.used = time.monotonic()
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(self._sweep_later(), name="galley-quick-sweep")

    async def ask(
        self, instruction: str, passage: Passage | None = None, thread: str | None = None
    ) -> AsyncIterator[dict]:
        """The answer, a piece at a time: `{"text"}`, then `{"done", "thread"}`.

        With a `thread` from an earlier answer the instruction continues that
        conversation; a thread that has since been put away starts again from
        the passage.
        """
        self._sweep()
        line = self._open.get(thread or "")
        if line is not None and not line.task.done():
            prompt = instruction.strip()
        else:
            if passage is None:
                yield {"error": "that suggestion has been put away; ask again from the passage"}
                return
            if self._spare is not None and not self._spare.task.done():
                line, self._spare = self._spare, None
            else:
                line = _Line(self.options())
            thread = uuid.uuid4().hex[:12]
            self._open[thread] = line
            prompt = passage.prompt(instruction)
            while len(self._open) > KEPT:
                self.close(next(iter(self._open)))
        line.used = time.monotonic()
        began = time.monotonic()
        out: asyncio.Queue = asyncio.Queue()
        line.asks.put_nowait((prompt, out))
        failed = False
        try:
            while (piece := await out.get()) is not None:
                failed = failed or "error" in piece
                yield piece
        except BaseException:
            # The reader went away: Escape, a closed tab. Stop paying for it.
            self.close(thread)
            raise
        line.used = time.monotonic()
        if failed:
            self.close(thread)
        else:
            yield {"done": True, "thread": thread, "seconds": round(time.monotonic() - began, 2)}

    def close(self, thread: str) -> None:
        line = self._open.pop(thread, None)
        if line is not None:
            line.close()

    def _sweep(self) -> None:
        cutoff = time.monotonic() - IDLE_SECONDS
        for thread, line in list(self._open.items()):
            if line.used < cutoff or line.task.done():
                self.close(thread)
        if self._spare is not None and (self._spare.used < cutoff or self._spare.task.done()):
            self._spare.close()
            self._spare = None

    async def _sweep_later(self) -> None:
        # An idle CLI is a few hundred megabytes of somebody's shared server.
        while self._spare is not None or self._open:
            await asyncio.sleep(30)
            self._sweep()

    async def shutdown(self) -> None:
        lines = [*self._open.values(), *([self._spare] if self._spare else [])]
        self._open.clear()
        self._spare = None
        if self._sweeper is not None:
            self._sweeper.cancel()
        for line in lines:
            line.close()
        await asyncio.gather(*(line.task for line in lines), return_exceptions=True)
