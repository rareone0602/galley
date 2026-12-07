"""The small ask: a passage and an instruction in, a replacement streamed out,
with no branch, no tools and no chat."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from galley.services import quick as quickmod
from galley.services.quick import Passage


class FakeClient:
    """Stands in for the SDK's client: answers each ask in two pieces."""

    made: list["FakeClient"] = []
    fail_on_connect: str | None = None

    def __init__(self, options) -> None:
        self.options = options
        self.asked: list[str] = []
        self.connected = self.disconnected = False
        FakeClient.made.append(self)

    async def connect(self) -> None:
        if FakeClient.fail_on_connect:
            raise RuntimeError(FakeClient.fail_on_connect)
        self.connected = True

    async def query(self, prompt: str) -> None:
        self.asked.append(prompt)

    async def receive_response(self):
        n = len(self.asked)
        for piece in (f"answer {n}", " in two pieces"):
            yield _named("StreamEvent", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": piece}})
            await asyncio.sleep(0)
        yield _named("AssistantMessage", content=[SimpleNamespace(text=f"answer {n} in two pieces")])
        yield _named("ResultMessage", is_error=False, result="")

    async def disconnect(self) -> None:
        self.disconnected = True


def _named(name: str, **fields):
    return type(name, (), fields)()


@pytest.fixture(autouse=True)
def fake_sdk(monkeypatch):
    FakeClient.made = []
    FakeClient.fail_on_connect = None
    monkeypatch.setattr(quickmod, "ClaudeSDKClient", FakeClient)
    monkeypatch.setattr("galley.routes.quick.provider_problem", lambda cfg, provider: None)


def _events(response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


PASSAGE = {"path": "main.tex", "text": "We do a lot of things.", "before": "\\section{Intro}\n", "after": "\nNext sentence."}


def test_the_prompt_carries_the_passage_and_its_surroundings_once_each() -> None:
    prompt = Passage(**PASSAGE).prompt("tighten")
    assert prompt.count("We do a lot of things.") == 1
    assert "<before>" in prompt and "<after>" in prompt and prompt.rstrip().endswith("Instruction: tighten")
    assert "<before>" not in Passage(path="a.tex", text="x").prompt("tighten")


def test_an_ask_streams_a_replacement_and_makes_no_chat(client) -> None:
    res = client.post("/api/quick", json={"instruction": "tighten", "passage": PASSAGE})
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/event-stream")
    events = _events(res)
    assert "".join(e.get("text", "") for e in events) == "answer 1 in two pieces", "the finished block is not said twice"
    assert events[-1]["done"] is True and events[-1]["thread"]
    assert client.get("/api/sessions").json() == [], "no branch, no chat"
    options = FakeClient.made[0].options
    assert options.tools == [] and options.model == "sonnet" and options.thinking == {"type": "disabled"}
    assert "ANTHROPIC_API_KEY" not in options.env


def test_a_follow_up_continues_the_same_conversation(client) -> None:
    first = _events(client.post("/api/quick", json={"instruction": "tighten", "passage": PASSAGE}))
    thread = first[-1]["thread"]
    second = _events(client.post("/api/quick", json={"instruction": "shorter", "thread": thread}))
    assert "".join(e.get("text", "") for e in second) == "answer 2 in two pieces"
    assert second[-1]["thread"] == thread and len(FakeClient.made) == 1
    assert FakeClient.made[0].asked[1] == "shorter", "a follow-up is just what you said"

    assert client.post(f"/api/quick/{thread}/close").json() == {"ok": True}
    gone = _events(client.post("/api/quick", json={"instruction": "shorter", "thread": thread}))
    assert "error" in gone[-1]


def test_opening_the_ask_box_starts_the_cli_the_ask_then_uses(client) -> None:
    assert client.post("/api/quick/warm").json() == {"ok": True}
    assert client.post("/api/quick/warm").json() == {"ok": True}
    assert len(FakeClient.made) == 1, "one spare, however often the box is opened"
    client.post("/api/quick", json={"instruction": "tighten", "passage": PASSAGE})
    assert len(FakeClient.made) == 1 and FakeClient.made[0].asked, "the ask took the one that was waiting"


def test_a_cli_that_will_not_start_is_said_in_the_answer(client) -> None:
    FakeClient.fail_on_connect = "not signed in: run `claude` and /login"
    events = _events(client.post("/api/quick", json={"instruction": "tighten", "passage": PASSAGE}))
    assert events == [{"error": "not signed in: run `claude` and /login"}]


def test_what_is_not_a_small_ask_is_refused(client) -> None:
    assert client.post("/api/quick", json={"instruction": "", "passage": PASSAGE}).status_code == 400
    assert client.post("/api/quick", json={"instruction": "tighten"}).status_code == 400
    huge = {**PASSAGE, "text": "x" * 20000}
    assert client.post("/api/quick", json={"instruction": "tighten", "passage": huge}).status_code == 413


def test_a_light_chat_runs_the_light_model(client, monkeypatch) -> None:
    seen = {}

    async def fake_query(prompt, options):
        seen["model"], seen["effort"] = options.model, options.effort
        async for _ in prompt:
            break
        return
        yield

    monkeypatch.setattr("galley.services.agent.query", fake_query)
    monkeypatch.setattr("galley.services.agent.provider_problem", lambda cfg, provider: None)
    light = client.post("/api/sessions", json={"prompt": "fix the typos in the abstract", "depth": "light"}).json()
    assert light["depth"] == "light"
    for _ in range(100):
        if "model" in seen:
            break
        import time
        time.sleep(0.05)
    assert seen == {"model": "sonnet", "effort": "medium"}
