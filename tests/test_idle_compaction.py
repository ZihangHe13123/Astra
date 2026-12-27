"""A long Claude Code conversation's summary is written while its cache is still warm.

The CLI keeps a request for an hour. A conversation the person comes back to after that is read
whole, at the full price; a summary asked for just before then is read from the cache. The next
turn uses that summary only if the cache has gone since; otherwise the conversation goes on in
full. A real agent loop on the real Claude Code provider, with a stand-in CLI that records what
each request gave it. Time passes through ``idle_compaction.clock``, the clock the rules read.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import stat
import threading
import time

import pytest

from agent.channels.base import ChannelMessage
from agent.channels.router import AgentChannelRouter
from agent.core.msg import ContentBlock, Msg
from agent.runtime import claude_code_provider as ccp
from agent.runtime import idle_compaction
from agent.runtime.claude_code_provider import ClaudeCodeProvider
from agent.runtime.conversation_edits import undo_last_exchanges
from agent.runtime.idle_compaction import IdleCompactor
from agent.runtime.llm import LLMClient, LLMConfig
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolDef, ToolRegistry

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in claude executable is a shebang script")

HOUR = 3600
SUMMARY = "## Active Task\nNone.\n\n## Completed Actions\n1. CHECKPOINT-4417: every note was read and acknowledged."
CHECKPOINT = "Context checkpoint request"

# Records each request's turns; writes the summary when asked for a checkpoint, else acknowledges.
STAND_IN = """#!/usr/bin/env python3
import json, os, sys, time
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}))
    sys.exit(0)
LOG, SUMMARY = %r, %r
arguments = sys.argv[1:]
with open(arguments[arguments.index("--system-prompt-file") + 1], encoding="utf-8") as file:
    system = file.read()
emit = lambda value: (print(json.dumps(value)), sys.stdout.flush())
emit({"type": "system", "subtype": "init", "model": "claude-opus-5"})
turns = []
for line in sys.stdin:
    frame = json.loads(line)
    turns.append([frame["type"], [{key: value for key, value in block.items() if key != "cache_control"}
                                  for block in frame["message"]["content"]]])
    if frame["type"] == "assistant":
        continue
    if frame.get("shouldQuery") is False:
        emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "usage": {}})
        continue
    break
with open(LOG, "a", encoding="utf-8") as log:
    log.write(json.dumps({"turns": turns}) + "\\n")
given = len(system) + sum(len(json.dumps(blocks, ensure_ascii=False)) for _, blocks in turns)
# What the real CLI counts beyond the turns, Astra's tool definitions among it, when a test says so.
extra = int(open(LOG + ".extra").read()) if os.path.exists(LOG + ".extra") else 0
checkpoint = "Context checkpoint request" in json.dumps(turns[-1][1])
usage = {"input_tokens": given // 4 + extra, "output_tokens": 5}
if checkpoint and os.path.exists(LOG + ".cached"):  # otherwise it does not say what came from the cache
    usage["cache_read_input_tokens"] = int(open(LOG + ".cached").read())
    usage["input_tokens"] -= usage["cache_read_input_tokens"]
while checkpoint and os.path.exists(LOG + ".hold"):
    time.sleep(0.02)
answer = SUMMARY if checkpoint else "Noted."
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": answer,
      "usage": usage})
"""


def note(n: int) -> str:
    return f"NOTE-{n:02d} " + "".join(f"line {line} of note {n} for the record. " for line in range(60))


def catalog() -> ToolRegistry:
    """Tools whose definitions are a large part of every request, as Astra's are."""
    async def lookup(q: str = ""):
        return "found"

    registry = ToolRegistry()
    for n in range(16):
        registry.register(ToolDef(name=f"tool_{n:02d}", description=f"Tool {n}. " + "It does one documented thing. " * 70,
                                  parameters={"type": "object", "properties": {"q": {"type": "string"}}}, fn=lookup))
    return registry


def warnings_of(caplog, logger: str) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.name == logger and record.levelno == logging.WARNING]


def outcomes(caplog, *, sessions: bool = False) -> list[str]:
    """What became of the idle summaries, as the backend's log says: each summary's id as #1, #2...
    in the order first seen, and the session of a ready one only when asked for."""
    ids: dict[str, str] = {}
    lines = []
    for record in caplog.records:
        message = record.getMessage()
        if record.levelno != logging.INFO or not message.startswith("idle compaction: summary "):
            continue
        line = message.removeprefix("idle compaction: summary ")
        head, _, rest = line.partition(" ")
        if re.fullmatch(r"[0-9a-f]{8}", head):
            line = f"{ids.setdefault(head, f'#{len(ids) + 1}')} {rest}"
        lines.append(line if sessions else re.sub(r" \(session=[^)]*\)$", "", line))
    return lines


@pytest.fixture
def logged(caplog):
    for name in ("agent.runtime.context", "agent.runtime.idle_compaction"):
        caplog.set_level(logging.INFO, logger=name)
    return caplog


class Setup:
    def __init__(self, tmp_path, monkeypatch, registry: ToolRegistry | None = None):
        self.log = tmp_path / "requests.jsonl"
        cli = tmp_path / "claude"
        cli.write_text(STAND_IN % (str(self.log), SUMMARY), encoding="utf-8")
        cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(cli))
        monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("ASTRA_IDLE_COMPACT_MIN_TOKENS", "2000")
        # These conversations are short: any summary is written, unless a test says otherwise.
        monkeypatch.setenv("ASTRA_IDLE_COMPACT_MIN_GAIN", "0")
        workdir = tmp_path / "claude-code"
        workdir.mkdir()
        monkeypatch.setattr(ccp, "workspace", lambda: str(workdir))
        for flag in ("replay", "cache_marker", "thinking_display"):
            monkeypatch.setattr(ClaudeCodeProvider, flag, True)
        # How far the clock is ahead of the moment the test runs.
        self.ahead = 0.0
        monkeypatch.setattr(idle_compaction, "clock", lambda: time.time() + self.ahead)
        self.registry = registry or ToolRegistry()
        self.path = str(tmp_path / "conversation.json")
        self.events: list[dict] = []
        self.agent = self._agent()

    def _agent(self) -> ReActAgent:
        agent = ReActAgent(
            "agent", LLMClient(LLMConfig(model="opus", provider="claude-code", base_url=ccp.BASE_URL,
                                         capabilities=frozenset({"streaming", "tools", "reasoning"}),
                                         reasoning_effort="high")),
            self.registry, system_prompt="You are Astra.", max_iterations=2,
            progressive_tools=False, query_profile_enabled=False)
        agent.context.set_session(self.path)
        # A tail of about two notes stays word for word; what is older is summarized.
        assert agent.context.compressor is not None
        agent.context.compressor.tail_token_budget = 1_500
        agent.context.compaction_observer = self.events.append
        return agent

    def restart(self) -> None:
        """A new backend process, which opens the conversation as it was saved."""
        self.agent = self._agent()
        assert self.agent.context.load()

    def requests(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    async def turn(self, text: str) -> None:
        await self.send(Msg(content=[ContentBlock.text(text)]))

    async def send(self, msg: Msg) -> None:
        async for _ in self.agent.reply_stream(msg):
            pass

    async def notes(self, count: int) -> None:
        for n in range(count):
            await self.turn(note(n))

    def compactor(self) -> IdleCompactor:
        return IdleCompactor(lambda: [(self.agent.context, {})])


async def idle(compactor: IdleCompactor) -> None:
    """One check of the backend's, and the summary it starts, if any."""
    compactor.tick(busy=False)
    task = compactor._task
    if task is not None:
        await task


def text_of(request: dict) -> str:
    return json.dumps(request["turns"], ensure_ascii=False)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return Setup(tmp_path, monkeypatch)


def test_the_summary_is_written_from_the_cached_request_before_the_hour_is_over(setup):
    async def scenario():
        await setup.notes(6)
        history = [dict(message) for message in setup.agent.context.messages]
        sent = setup.requests()
        compactor = setup.compactor()

        setup.ahead = 50 * 60  # quiet for 50 minutes: not yet
        await idle(compactor)
        assert setup.requests() == sent

        setup.ahead = 55 * 60
        await idle(compactor)
        asked = setup.requests()[len(sent):]
        # One request: the last one word for word, then what came after it and the checkpoint
        # instruction, so the CLI reads all of it from the cache.
        assert len(asked) == 1 and CHECKPOINT in text_of(asked[0])
        assert asked[0]["turns"][:len(sent[-1]["turns"])] == sent[-1]["turns"]
        # The history does not change: the summary waits beside it.
        assert setup.agent.context.messages == history and not setup.events

        # A message Astra sends on its own (a job's report in a chat) joins the history without a
        # turn, and the pause goes on into the next hour of the cache that request kept. The summary
        # still covers what it covered: one summary per pause.
        setup.agent.context.add_assistant("A report.")
        for minutes in (58, 110):
            setup.ahead = minutes * 60
            await idle(compactor)
        assert len(setup.requests()) == len(sent) + 1
    asyncio.run(scenario())


def test_a_turn_after_the_cache_has_gone_starts_from_the_summary(setup, logged):
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        # An hour after the summary request too: the cache is gone.
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" in text_of(request) and CHECKPOINT not in text_of(request)
        assert "NOTE-00" not in text_of(request) and "NOTE-05" in text_of(request)
        messages = setup.agent.context.messages
        assert any("CHECKPOINT-4417" in str(message.get("content")) for message in messages)
        assert not any("NOTE-00" in str(message.get("content")) for message in messages)
        assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == "Noted."
        assert "NOTE-LATE" in str([m.get("content") for m in messages if m["role"] == "user"][-1])
        completed = [event for event in setup.events if event["status"] == "completed"]
        assert len(completed) == 1 and completed[0]["trigger"] == "idle" and completed[0]["method"] == "summary"
        done = completed[0]
        # The log says it was used, with what it took off, and how long the person was away.
        assert outcomes(logged) == [
            "#1 ready",
            f"#1 used: {done['messages_before']} -> {done['messages_after']} messages, "
            f"about {done['tokens_before']} -> {done['tokens_after']} tokens, last turn 116 min ago "
            f"source=conversation prompt_tokens={done['summary']['prompt_tokens']}"]
        # This CLI does not say what it read from its cache, so the count is not known, which 0 would not say.
        assert set(done["summary"]) == {"source", "prompt_tokens"}
        assert done["messages_after"] < done["messages_before"]
        assert outcomes(logged, sessions=True)[0] == f"#1 ready (session={setup.agent.context.session_scope})"
    asyncio.run(scenario())


@pytest.mark.parametrize("back_after, why", [
    # Within the hour of the last turn's request: the summary request was not needed for the cache.
    (58, "the cache is still warm from the last turn (58 min ago)"),
    # Past it: the cache was there only because the summary request read it at 55 minutes.
    (70, "the cache was kept warm by the summary request (last turn 70 min ago, summary 15 min ago)"),
])
def test_a_summary_dropped_for_a_warm_cache_says_which_request_kept_it(setup, logged, back_after, why):
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        setup.ahead = back_after * 60
        await setup.turn("NOTE-LATE one more thing.")
        assert "CHECKPOINT-4417" not in text_of(setup.requests()[-1])
        assert outcomes(logged) == ["#1 ready", f"#1 dropped: {why}"]
    asyncio.run(scenario())


def test_a_turn_while_the_summary_request_keeps_the_cache_goes_on_in_full(setup):
    async def scenario():
        await setup.notes(6)
        conversation = setup.requests()[-1]
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        # 70 minutes after the conversation's last request, 15 after the summary request, which
        # read the cache again: it is still there, and the conversation goes on in full.
        setup.ahead = 70 * 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert request["turns"][:len(conversation["turns"])] == conversation["turns"]
        assert "CHECKPOINT-4417" not in text_of(request)
        assert not any("CHECKPOINT-4417" in str(message.get("content")) for message in setup.agent.context.messages)
        # And the summary is gone: the next pause writes a new one.
        setup.ahead = 4 * HOUR
        await setup.turn("NOTE-LATER")
        assert "CHECKPOINT-4417" not in text_of(setup.requests()[-1])
    asyncio.run(scenario())


def test_a_summary_finished_after_the_conversation_moved_on_is_not_kept(setup):
    async def scenario():
        await setup.notes(6)
        compactor = setup.compactor()
        hold = setup.log.with_name(setup.log.name + ".hold")
        hold.touch()
        setup.ahead = 55 * 60
        compactor.tick(busy=False)
        task = compactor._task
        assert task is not None
        while CHECKPOINT not in setup.log.read_text(encoding="utf-8"):
            await asyncio.sleep(0.05)
        # The person writes while the summary is being written.
        setup.agent.context.add_user("NOTE-LATE")
        hold.unlink()
        await task
        setup.agent.context.add_assistant("Noted.")
        setup.ahead = 4 * HOUR
        await setup.turn("NOTE-LATER")
        assert "CHECKPOINT-4417" not in text_of(setup.requests()[-1])
    asyncio.run(scenario())


@pytest.mark.parametrize("minimum, quiet", [
    ("off", 55 * 60),          # turned off
    ("1000000", 55 * 60),      # the conversation is smaller than the minimum
    ("2000", HOUR + 60),       # the cache is already gone: the request would read nothing cached
])
def test_no_summary_is_written(setup, monkeypatch, minimum, quiet):
    monkeypatch.setenv("ASTRA_IDLE_COMPACT_MIN_TOKENS", minimum)

    async def scenario():
        await setup.notes(6)
        sent = len(setup.requests())
        setup.ahead = quiet
        await idle(setup.compactor())
        assert len(setup.requests()) == sent
    asyncio.run(scenario())


def test_a_chat_waiting_for_its_next_message_is_summarized_and_used_the_same_way(setup, tmp_path):
    """WeChat: one long conversation, written to hours apart."""
    agent = setup.agent

    async def scenario():
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions")
        for n in range(6):
            await router.handle(ChannelMessage("weixin", "owner", "owner", note(n), local_tools=True))
        (name, chat), = router.parked_contexts()
        assert chat is not agent.context
        chat.compressor.tail_token_budget = 1_500
        compactor = IdleCompactor(lambda: [(context, {"source": "channel", "session": session})
                                           for session, context in router.parked_contexts()])
        setup.ahead = 55 * 60
        await idle(compactor)
        assert CHECKPOINT in text_of(setup.requests()[-1])
        setup.ahead = 55 * 60 + HOUR + 60
        await router.handle(ChannelMessage("weixin", "owner", "owner", "NOTE-LATE", local_tools=True))
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" in text_of(request) and "NOTE-00" not in text_of(request)
        assert any("CHECKPOINT-4417" in str(message.get("content")) for message in chat.messages)
    asyncio.run(scenario())


def test_a_conversation_whose_request_cannot_be_repeated_is_not_summarized_from_a_transcript(setup, caplog):
    """A transcript is read whole at the full price: what writing the summary early is meant to save.
    Here the model's window takes the last request again, but without room left for an answer;
    why no summary was written is a warning, which the backend's log shows."""
    async def scenario():
        await setup.notes(6)
        sent = len(setup.requests())
        config = setup.agent.llm.config
        config.max_tokens = 4_096  # an answer is given 8K of the window
        config.context_limit = setup.agent.context.last_prompt_tokens + 8_000
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        assert len(setup.requests()) == sent
        assert len(warnings_of(caplog, "agent.runtime.context_compressor")) == 1
    asyncio.run(scenario())


def test_a_conversation_just_under_the_compaction_line_is_summarized_with_its_tools_counted_once(
        tmp_path, monkeypatch):
    """The summary request, the last request and a few thousand tokens, was held to Claude Code's
    150,000 compaction line, and its size counted the tools twice: in an estimate calibrated on the
    provider's reports, which include them, and once more on their own (live, 2026-11-13: the same
    check put a 151k-token conversation with 111 tools at 184,066). Any conversation above about
    117k with something to summarize was refused. It has to fit the model's window, sized from what
    the provider reported for the last request."""
    setup = Setup(tmp_path, monkeypatch, registry=catalog())
    setup.log.with_name(setup.log.name + ".extra").write_text("8000", encoding="utf-8")

    async def scenario():
        await setup.notes(12)
        context, config = setup.agent.context, setup.agent.llm.config
        reported = context.last_prompt_tokens
        # The line 500 tokens above the conversation; the window holds the summary request with
        # 4,000 tokens to spare (and an answer's 8K), not with the tools counted twice.
        context.max_prompt_tokens = reported + 500
        config.max_tokens = 4_096
        config.context_limit = reported + 4_000 + 8_192
        sent = setup.requests()
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        asked = setup.requests()[len(sent):]
        assert len(asked) == 1 and CHECKPOINT in text_of(asked[0])
        assert asked[0]["turns"][:len(sent[-1]["turns"])] == sent[-1]["turns"]
        # An hour after the summary request the cache has gone: the next turn starts from it.
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" in text_of(request) and "NOTE-00" not in text_of(request)
    asyncio.run(scenario())


def test_a_conversation_with_nothing_new_before_its_kept_part_is_not_summarized_again(setup, monkeypatch, caplog):
    """Live, 2026-11-13 22:09: a long conversation had been compacted an hour before, and all
    that came after that summary was in the part kept word for word. Nothing is asked for, and the
    log says why, not only that no summary was written."""
    from agent.runtime import context as context_module

    real_time = time.time

    class Shifted:
        """The clock requests are stamped with, moved along with the rules' clock."""
        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            return real_time() + setup.ahead

    monkeypatch.setattr(context_module, "time", Shifted())
    monkeypatch.setenv("ASTRA_IDLE_COMPACT_MIN_TOKENS", "500")

    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        assert "CHECKPOINT-4417" in text_of(setup.requests()[-1])
        sent = len(setup.requests())
        setup.ahead += 55 * 60
        with caplog.at_level(logging.INFO, logger="agent.runtime.context_compressor"):
            await idle(setup.compactor())
        assert len(setup.requests()) == sent
        assert [record.levelno for record in caplog.records
                if record.name == "agent.runtime.context_compressor" and "Idle summary" in record.getMessage()
                ] == [logging.INFO]
    asyncio.run(scenario())


def test_a_conversation_moved_to_another_model_since_its_last_request_is_not_summarized(setup):
    """The other model has nothing of it cached: the summary request would be read in full."""
    async def scenario():
        await setup.notes(6)
        sent = len(setup.requests())
        other = LLMClient(LLMConfig(model="sonnet", provider="claude-code", base_url=ccp.BASE_URL,
                                    capabilities=frozenset({"streaming", "tools", "reasoning"})))
        setup.agent.llm = other
        assert setup.agent.context.compressor is not None
        setup.agent.context.compressor.llm = other
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        assert len(setup.requests()) == sent
    asyncio.run(scenario())


def test_the_backend_writes_its_idle_conversations_summary_and_goes_on_in_full_within_the_hour(tmp_path):
    """The real backend over stdio: its own check, between turns, with the quiet time shortened."""
    from test_backend_claude_code_compaction import MODELS
    from test_backend_served_model import send
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend

    log = tmp_path / "requests.jsonl"
    cli = tmp_path / "claude"
    cli.write_text(STAND_IN % (str(log), SUMMARY), encoding="utf-8")
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    models = tmp_path / "claude-models.yaml"
    models.write_text(MODELS, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()

    def requests() -> list[dict]:
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    proc, _, _, wait_for = _start_question_protocol_backend(
        tmp_path, 0, "idle_compaction", settings_overrides={"selected_model": "sonnet"}, workdir=work,
        env_overrides={"AGENT_MODELS_FILE": str(models), "ASTRA_CLAUDE_CODE_COMMAND": str(cli),
                       "ASTRA_IDLE_COMPACT_AFTER_SECONDS": "3", "ASTRA_IDLE_COMPACT_MIN_TOKENS": "1",
                       "ASTRA_IDLE_COMPACT_MIN_GAIN": "0",
                       "ASTRA_CHANNEL_CONFIG": str(tmp_path / "no-channels.json"),
                       "ASTRA_CONTEXT_INDEX_EMBEDDING": "off"})
    try:
        wait_for(lambda event: event.get("type") == "model_info")
        # Longer than the part a compaction keeps word for word, so there is an older part.
        for n in range(4):
            send(proc, {"type": "message", "text": note(n) * 12})
            wait_for(lambda event: event.get("type") == "done", timeout=60)
        conversation = requests()[-1]
        assert CHECKPOINT not in text_of(conversation)
        deadline = time.monotonic() + 30
        while not any(CHECKPOINT in text_of(request) for request in requests()):
            assert time.monotonic() < deadline, "no summary was asked for"
            time.sleep(0.2)
        asked = requests()[-1]
        assert asked["turns"][:len(conversation["turns"])] == conversation["turns"]

        send(proc, {"type": "message", "text": "NOTE-LATE"})
        wait_for(lambda event: event.get("type") == "done", timeout=60)
        request = requests()[-1]
        assert request["turns"][:len(conversation["turns"])] == conversation["turns"]
        assert "CHECKPOINT-4417" not in text_of(request) and "NOTE-LATE" in text_of(request)
    finally:
        _stop_protocol_backend(proc)


def test_a_turn_that_starts_while_the_summary_is_written_does_not_wait_for_it(setup, logged):
    """The model client has one request slot by default: a summary still being written would hold
    the person's request back until it came back. The backend checks four times a second."""
    async def scenario():
        await setup.notes(6)
        hold = setup.log.with_name(setup.log.name + ".hold")
        hold.touch()
        compactor = setup.compactor()
        setup.ahead = 55 * 60
        compactor.tick(busy=False)
        summary = compactor._task
        assert summary is not None
        try:
            async with asyncio.timeout(10):
                while CHECKPOINT not in setup.log.read_text(encoding="utf-8"):
                    await asyncio.sleep(0.02)
            before = len(setup.requests())
            foreground = asyncio.create_task(setup.turn("NOTE-LATE"))
            async with asyncio.timeout(10):
                while len(setup.requests()) == before:
                    compactor.tick(busy=True)
                    await asyncio.sleep(0.25)
                await foreground
        finally:
            hold.unlink(missing_ok=True)
        assert summary.done()
        assert setup.agent.context.messages[-1]["content"] == "Noted."
        assert "CHECKPOINT-4417" not in text_of(setup.requests()[-1])
        # Once, though the backend went on checking while the cancelled summary wound down.
        assert outcomes(logged) == ["cancelled: a turn needs the model"]
    asyncio.run(scenario())


def test_a_summary_being_written_when_the_backend_closes_is_logged_as_cancelled(setup, logged):
    async def scenario():
        await setup.notes(6)
        hold = setup.log.with_name(setup.log.name + ".hold")
        hold.touch()
        compactor = setup.compactor()
        setup.ahead = 55 * 60
        compactor.tick(busy=False)
        try:
            async with asyncio.timeout(10):
                while CHECKPOINT not in setup.log.read_text(encoding="utf-8"):
                    await asyncio.sleep(0.02)
            await compactor.close()
        finally:
            hold.unlink(missing_ok=True)
        assert outcomes(logged) == ["cancelled: the backend is closing"]
    asyncio.run(scenario())


@pytest.mark.parametrize("cut_short_by", ["turn", "close"])
def test_a_summary_kept_before_its_attempt_is_cut_short_while_saving_is_ready_not_cancelled(
        setup, monkeypatch, logged, tmp_path, cut_short_by):
    """Review, 2026-11-17: the summary had come back and was kept, and the attempt was cancelled
    while saving it (another conversation's turn, or the backend closing). The save finishes, a
    return after the cache has gone uses the summary, and the log said "cancelled"."""
    started, release = threading.Event(), threading.Event()

    async def scenario():
        await setup.notes(6)
        context = setup.agent.context
        store = context._session_store
        save, prepare = store.save, context.prepare_idle_summary
        attempts: list[asyncio.Task] = []

        async def tracked(now):
            attempts.append(asyncio.current_task())
            return await prepare(now)

        def held(data, **kwargs):
            if data.get("idle_summary") is not None:
                started.set()
                assert release.wait(10)
            return save(data, **kwargs)

        monkeypatch.setattr(context, "prepare_idle_summary", tracked)
        monkeypatch.setattr(store, "save", held)
        compactor = setup.compactor()
        setup.ahead = 55 * 60
        compactor.tick(busy=False)
        summary, closing = compactor._task, None
        try:
            assert await asyncio.to_thread(started.wait, 10)
            if cut_short_by == "turn":
                compactor.tick(busy=True)
            else:
                closing = asyncio.create_task(compactor.close())
            async with asyncio.timeout(5):
                while not attempts[0].cancelling():
                    await asyncio.sleep(0)
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await summary
            if closing is not None:
                await closing
        finally:
            release.set()
        assert outcomes(logged) == ["#1 ready"]
        setup.restart()
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        assert "CHECKPOINT-4417" in text_of(setup.requests()[-1])
        assert [line.split(":")[0] for line in outcomes(logged)] == ["#1 ready", "#1 used"]
    asyncio.run(scenario())


def test_two_returns_within_the_cache_kept_by_summary_requests_both_go_on_from_the_cache(setup, monkeypatch):
    """Summaries at 55 and 125 minutes, returns at 70 and 140: each summary request read the cache, so
    neither return starts cold, neither summary is used, and the second request repeats the first."""
    from agent.runtime import context as context_module

    real_time = time.time

    class Shifted:
        """The clock messages and requests are stamped with, moved along with the rules' clock."""
        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            return real_time() + setup.ahead

    monkeypatch.setattr(context_module, "time", Shifted())

    async def scenario():
        await setup.notes(6)
        original = setup.requests()[-1]
        compactor = setup.compactor()
        setup.ahead = 55 * 60
        await idle(compactor)
        setup.ahead = 70 * 60
        await setup.turn("FIRST-WARM-RETURN")
        first = setup.requests()[-1]
        assert first["turns"][:len(original["turns"])] == original["turns"]
        setup.ahead = 125 * 60
        await idle(compactor)
        assert CHECKPOINT in text_of(setup.requests()[-1])
        setup.ahead = 140 * 60
        await setup.turn("SECOND-WARM-RETURN")
        second = setup.requests()[-1]
        assert second["turns"][:len(first["turns"])] == first["turns"]
        assert "CHECKPOINT-4417" not in text_of(second)
    asyncio.run(scenario())


def test_a_provider_that_would_send_a_transcript_is_not_asked_for_the_summary(setup, monkeypatch, caplog):
    """The CLI's turn-by-turn replay, switched off for the process after a CLI rejected it: the
    request would go as one transcript, read in full. The refusal is a warning."""
    async def scenario():
        await setup.notes(6)
        before = len(setup.requests())
        monkeypatch.setattr(ClaudeCodeProvider, "replay", False)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        assert setup.requests()[before:] == []
        assert len(warnings_of(caplog, "agent.runtime.context_compressor")) == 1
    asyncio.run(scenario())


def test_a_summary_is_written_for_a_conversation_far_under_the_old_floor_when_it_takes_off_enough(
        tmp_path, monkeypatch):
    """Live, 2026-11-14: a chat that stayed between 84k and 86k tokens was read whole on both of that
    day's returns after an hour: summaries were written only for conversations of 100,000 tokens or
    more. Now one is written when the compressor's plan says it would take off at least 10,000
    tokens (its budget for the summary already taken off), whatever the conversation's size."""
    setup = Setup(tmp_path, monkeypatch)
    monkeypatch.delenv("ASTRA_IDLE_COMPACT_MIN_TOKENS")
    monkeypatch.delenv("ASTRA_IDLE_COMPACT_MIN_GAIN")

    async def scenario():
        for n in range(16):
            await setup.turn(note(n) * 4)
        assert setup.agent.context.last_prompt_tokens < 50_000
        sent = setup.requests()
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        asked = setup.requests()[len(sent):]
        assert len(asked) == 1 and CHECKPOINT in text_of(asked[0])
        assert asked[0]["turns"][:len(sent[-1]["turns"])] == sent[-1]["turns"]
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" in text_of(request) and "NOTE-00" not in text_of(request)
    asyncio.run(scenario())


def test_a_summary_that_would_take_off_less_than_the_minimum_is_not_asked_for(setup, monkeypatch, caplog):
    """The summary request reads the whole conversation and writes the summary, and is wasted if the
    person comes back within the hour. The log says why none was written, once for that history."""
    monkeypatch.delenv("ASTRA_IDLE_COMPACT_MIN_GAIN")

    async def scenario():
        await setup.notes(6)
        sent = len(setup.requests())
        compactor = setup.compactor()
        with caplog.at_level(logging.INFO, logger="agent.runtime.context"):
            for minutes in (55, 57):
                setup.ahead = minutes * 60
                await idle(compactor)
        assert len(setup.requests()) == sent
        assert len([record for record in caplog.records if record.name == "agent.runtime.context"
                    and "would take off" in record.getMessage()]) == 1
    asyncio.run(scenario())


def test_a_summary_written_before_a_restart_is_used_when_the_person_comes_back_after_the_cache_has_gone(
        setup, logged):
    """Live, 2026-11-14: a chat's summary was written, the desktop restarted before the person came
    back, and the return read 83.7k tokens uncached: the summary lived in the backend process only.
    It is saved with the conversation, with when its request read the cache."""
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        assert CHECKPOINT in text_of(setup.requests()[-1])
        setup.restart()
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" in text_of(request) and "NOTE-00" not in text_of(request)
        assert "NOTE-05" in text_of(request)
        completed = [event for event in setup.events if event["status"] == "completed"]
        assert len(completed) == 1 and completed[0]["trigger"] == "idle"
        # The summary's id and when the last turn was are saved with it.
        ready, used = outcomes(logged)
        assert ready == "#1 ready" and used.startswith("#1 used: ") and ", last turn 116 min ago " in used
    asyncio.run(scenario())


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("cached", [0, 900])
def test_a_used_summary_says_what_its_request_read_from_the_cache(setup, logged, restarted, cached):
    async def scenario():
        await setup.notes(6)
        setup.log.with_name(setup.log.name + ".cached").write_text(str(cached))
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        if restarted:
            setup.restart()
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        done, = [event for event in setup.events if event["status"] == "completed"]
        read = done["summary"]["prompt_tokens"]
        assert done["summary"] == {"source": "conversation", "prompt_tokens": read, "cached_tokens": cached} and read > 900
        assert outcomes(logged)[-1].endswith(f" source=conversation prompt_tokens={read} cached_tokens={cached}")
    asyncio.run(scenario())


@pytest.mark.parametrize("saved_report", [None, "94%", {"prompt_tokens": "1000", "cached_tokens": -1}])
def test_a_summary_saved_without_its_counts_is_used_without_them(setup, tmp_path, saved_report):
    """Earlier versions did not save them."""
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        header, = [path for path in tmp_path.glob("*.header.json") if "idle_summary" in path.read_text(encoding="utf-8")]
        saved = json.loads(header.read_text(encoding="utf-8"))
        del saved["idle_summary"]["report"]
        if saved_report is not None:
            saved["idle_summary"]["report"] = saved_report
        header.write_text(json.dumps(saved), encoding="utf-8")
        setup.restart()
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        done, = [event for event in setup.events if event["status"] == "completed"]
        assert done["summary"] == {"source": "conversation"} and "CHECKPOINT-4417" in text_of(setup.requests()[-1])
    asyncio.run(scenario())


def test_after_a_restart_a_return_within_the_hour_repeats_the_cached_request_and_drops_the_summary(setup, logged):
    """The restarted process sends the request the cache was written for, word for word. The summary
    is dropped, and saved so: a later restart and a return hours after do not bring it back."""
    async def scenario():
        await setup.notes(6)
        conversation = setup.requests()[-1]
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        setup.restart()
        setup.ahead = 70 * 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert request["turns"][:len(conversation["turns"])] == conversation["turns"]
        assert "CHECKPOINT-4417" not in text_of(request)
        setup.restart()
        setup.ahead = 6 * HOUR
        await setup.turn("NOTE-LATER")
        assert "CHECKPOINT-4417" not in text_of(setup.requests()[-1])
        assert not setup.events
        assert outcomes(logged) == [
            "#1 ready", "#1 dropped: the cache was kept warm by the summary request (last turn 70 min ago, summary 15 min ago)"]
    asyncio.run(scenario())


def test_a_summary_saved_without_its_last_turn_time_is_restored_and_its_drop_logged(
        setup, logged, tmp_path):
    """Saved by a version before 2026-11-17, without when the last turn was."""
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        header, = [path for path in tmp_path.glob("*.header.json") if "idle_summary" in path.read_text(encoding="utf-8")]
        saved = json.loads(header.read_text(encoding="utf-8"))
        del saved["idle_summary"]["turn_at"], saved["idle_summary"]["id"]
        header.write_text(json.dumps(saved), encoding="utf-8")
        setup.restart()
        setup.ahead = 70 * 60
        await setup.turn("NOTE-LATE")
        assert outcomes(logged)[-1] == (
            "untagged dropped: the cache is still warm (read 15 min ago; when the last turn was is not known)")
    asyncio.run(scenario())


def test_a_summary_saved_before_a_restart_is_not_used_once_the_history_under_it_has_changed(setup, logged):
    """After the restart the person took the last exchange back (/undo) and two of Astra's own
    messages came in (a job's reports in a chat): as many messages as the summary was written on,
    not the same ones."""
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        setup.restart()
        context = setup.agent.context
        undo_last_exchanges(context, 1)
        context.add_assistant("A report.")
        context.add_assistant("Another report.")
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" not in text_of(request) and "NOTE-00" in text_of(request)
        assert not setup.events
        assert outcomes(logged) == ["#1 ready", "#1 dropped: the history it was written on has changed"]
    asyncio.run(scenario())


@pytest.mark.parametrize("switch", ["off", "0", "conversation"])
def test_a_summary_saved_before_compaction_was_turned_off_is_dropped_not_used(setup, monkeypatch, logged, switch):
    """Turned off after the summary was written: by the setting, which a restarted backend reads,
    or for the conversation itself. The return after the hour goes on in full, and turning it on
    again later does not bring that summary back."""
    async def scenario():
        await setup.notes(6)
        setup.ahead = 55 * 60
        await idle(setup.compactor())
        assert CHECKPOINT in text_of(setup.requests()[-1])
        if switch != "conversation":
            monkeypatch.setenv("ASTRA_IDLE_COMPACT_MIN_TOKENS", switch)
        setup.restart()
        if switch == "conversation":
            setup.agent.context.compaction_enabled = False
        setup.ahead = 55 * 60 + HOUR + 60
        await setup.turn("NOTE-LATE one more thing.")
        request = setup.requests()[-1]
        assert "CHECKPOINT-4417" not in text_of(request) and "NOTE-00" in text_of(request)
        monkeypatch.setenv("ASTRA_IDLE_COMPACT_MIN_TOKENS", "2000")
        setup.restart()
        setup.ahead = 55 * 60 + 3 * HOUR
        await setup.turn("NOTE-LATER")
        assert "CHECKPOINT-4417" not in text_of(setup.requests()[-1])
        assert not setup.events
        why = ("compaction is off for this conversation" if switch == "conversation"
               else "idle compaction is off, or this model keeps no cache for a known time")
        assert outcomes(logged) == ["#1 ready", f"#1 dropped: {why}"]
    asyncio.run(scenario())


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"


def test_a_conversation_opened_after_a_restart_sends_the_request_its_cache_was_written_for(setup, tmp_path):
    """Live, 2026-11-14: two of a chat's messages, each a short text with an image (kept in history as
    its "[Image: name]" text), were joined into one text when the conversation was opened after a
    restart. The history no longer matched what its runtime and memory snapshots had been placed
    after, so all of them were dropped and the request changed from the first one on: read again
    in full, had the cache still been there. A conversation is opened as it was written."""
    async def scenario():
        photo = tmp_path / "photo.png"
        photo.write_bytes(__import__("base64").b64decode(PNG))
        await setup.send(Msg(content=[ContentBlock.text("Look at this."),
                                      ContentBlock.image_url(f"data:image/png;base64,{PNG}", source_path=str(photo))]))
        await setup.notes(2)
        history = [dict(message) for message in setup.agent.context.messages]
        assert isinstance(history[0]["content"], list)
        conversation = setup.requests()[-1]
        setup.restart()
        assert setup.agent.context.messages == history
        await setup.turn("NOTE-LATE")
        request = setup.requests()[-1]
        assert request["turns"][:len(conversation["turns"])] == conversation["turns"]
    asyncio.run(scenario())
