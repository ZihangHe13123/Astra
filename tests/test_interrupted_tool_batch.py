"""A tool batch stopped midway keeps a complete, truthful call chain.

Calls that returned keep their real result, a call that started without
returning has an unknown outcome (and is never replayed), and a call that never
started says so. The saved session, a resumed session and the next request all
show the model what actually happened.
"""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context import AgentContext
from agent.runtime.llm import LLMIdleTimeout, LLMOverallTimeout, LLMResponseError
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.turn_budget import current_turn_budget
from agent.runtime.turn_change_store import TurnChangeStore

CALLS = [
    {"id": "call-write", "name": "write_note", "arguments": json.dumps({"text": "hello"})},
    {"id": "call-read", "name": "slow_read", "arguments": "{}"},
    {"id": "call-second-write", "name": "write_note", "arguments": json.dumps({"text": "second"})},
]


class BatchLLM:
    class config:
        model = "fake"
        capabilities = frozenset()

    def __init__(self, *, batch: bool = True, calls: list[dict] = CALLS):
        self.batch = batch
        self.calls = calls
        self.requests: list[list[dict]] = []

    @staticmethod
    def estimate_tokens(value):
        return len(str(value)) // 4

    async def chat_stream(self, messages, tools):
        del tools
        self.requests.append(messages)
        if self.batch and len(self.requests) == 1:
            yield {
                "type": "tool_calls", "calls": [dict(call) for call in self.calls], "content": "Writing then reading.",
                "reasoning_content": "", "finish_reason": "tool_calls", "usage": None,
            }
            return
        yield {"type": "chunk", "content": "ok"}
        yield {"type": "done", "content": "ok", "usage": None}


class ScriptLLM(BatchLLM):
    """Each turn's first request issues the next scripted batch; later ones answer."""

    def __init__(self, batches: list[list[dict]]):
        super().__init__(batch=False)
        self.batches = list(batches)

    async def chat_stream(self, messages, tools):
        if self.batches and messages[-1]["role"] == "user":
            self.requests.append(messages)
            yield {
                "type": "tool_calls", "calls": [dict(call) for call in self.batches.pop(0)], "content": "",
                "reasoning_content": "", "finish_reason": "tool_calls", "usage": None,
            }
            return
        async for event in super().chat_stream(messages, tools):
            yield event


def _tool_steps(store: TaskStore, task_id: str) -> dict[str, str]:
    return {step["name"]: step["status"] for step in store.get_task(task_id)["steps"] if step["kind"] == "tool"}


def _registry(note, read_started: asyncio.Event) -> ToolRegistry:
    async def write_note(text: str):
        with note.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")
        return f"wrote {len(text)} bytes to note.txt"

    async def slow_read():
        read_started.set()
        await asyncio.Event().wait()

    registry = ToolRegistry()
    registry.register(ToolDef(
        name="write_note", description="write", fn=write_note, risk="write",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ))
    registry.register(ToolDef(
        name="slow_read", description="read", fn=slow_read, risk="read",
        parameters={"type": "object", "properties": {}},
    ))
    return registry


def _chain(messages: list[dict], expected: list[dict] = CALLS) -> list[tuple[str, str]]:
    """The batch's tool-call chain, as (call id, result) pairs in history order."""
    with_calls = [message for message in messages if message.get("tool_calls")]
    assert len(with_calls) == 1, "the batch's tool calls must stay in history"
    calls = with_calls[0]
    index = messages.index(calls)
    results = messages[index + 1:index + 1 + len(calls["tool_calls"])]
    assert [call["id"] for call in calls["tool_calls"]] == [call["id"] for call in expected]
    assert all(message["role"] == "tool" for message in results)
    return [(message["tool_call_id"], message["content"]) for message in results]


def _assert_truthful_chain(messages: list[dict], reason: str) -> None:
    chain = dict(_chain(messages))
    assert list(chain) == [call["id"] for call in CALLS]
    assert chain["call-write"].startswith("[Tool result: write_note | status: success]\nwrote 5 bytes to note.txt")
    unknown = chain["call-read"]
    assert unknown.startswith("[Tool result: slow_read | status: error]\n[ToolOutcomeUnknown] slow_read started")
    assert reason in unknown and "may have taken effect" in unknown and "Error code: outcome_unknown" in unknown
    assert "Result completeness: none" in unknown and "Result completeness: complete" not in unknown
    not_started = chain["call-second-write"]
    assert not_started.startswith("[Tool result: write_note | status: error]\n[ToolNotStarted] write_note did not start")
    assert reason in not_started and "Error code: not_started" in not_started
    assert not any("Session recovery" in str(message.get("content")) for message in messages)


async def _run_interrupted(tmp_path, *, cancel: bool):
    note = tmp_path / "note.txt"
    session = tmp_path / "sessions" / "batch.json"
    read_started = asyncio.Event()
    llm = BatchLLM()
    store = TaskStore(tmp_path / "tasks.db")
    task = store.start_run("req-1", "write then read", session_id="batch", model="fake")
    agent = ReActAgent(
        "agent", llm, _registry(note, read_started), system_prompt="base", task_store=store,
        turn_timeout_seconds=0 if cancel else 1.0,
    )
    agent.context.set_session(str(session))
    events: list[dict] = []

    async def consume():
        message = Msg(content=[ContentBlock.text("write then read")], metadata={"task_id": task["id"]})
        async for event in agent.reply_stream(message):
            events.append(event)

    turn = asyncio.create_task(consume())
    await asyncio.wait_for(read_started.wait(), timeout=5)
    if cancel:
        await asyncio.sleep(0.05)
        turn.cancel()
    await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), timeout=10)
    return agent, llm, store, task, session, note, events


@pytest.mark.parametrize(("cancel", "reason", "code"), [
    (True, "the turn was cancelled", "cancelled"),
    (False, "the turn ran out of time", "turn_budget_exhausted"),
])
def test_interrupted_batch_keeps_completed_results_and_marks_the_rest(tmp_path, cancel, reason, code):
    async def scenario():
        agent, llm, store, task, session, note, events = await _run_interrupted(tmp_path, cancel=cancel)

        # The write happened once; the queued second write never ran.
        assert note.read_text(encoding="utf-8") == "hello\n"
        assert [event["id"] for event in events if event.get("type") == "tool_result"] == ["call-write"]
        assert [event.get("code") for event in events if event.get("type") == "error"] == [code]
        steps = {step["name"]: step["status"] for step in store.get_task(task["id"])["steps"] if step["kind"] == "tool"}
        assert steps == {"write_note": "completed", "slow_read": "unknown"}

        _assert_truthful_chain(agent.context.messages, reason)
        saved = SessionStore(session).load(readonly=True)["messages"]
        assert saved == json.loads(json.dumps(agent.context.messages))

        # The next request shows the model the same chain, unchanged.
        async for _ in agent.reply_stream(Msg(content=[ContentBlock.text("continue")])):
            pass
        follow_up = [message for message in llm.requests[-1] if message["role"] in {"assistant", "tool"}]
        _assert_truthful_chain(follow_up, reason)
        assert note.read_text(encoding="utf-8") == "hello\n"
        return session

    session = asyncio.run(scenario())

    # A resumed session reads the same chain and runs nothing again.
    resumed_llm = BatchLLM(batch=False)
    resumed = ReActAgent(
        "agent", resumed_llm, _registry(tmp_path / "note.txt", asyncio.Event()), system_prompt="base",
    )
    resumed.context.set_session(str(session))
    assert resumed.context.load()
    _assert_truthful_chain(resumed.context.messages, reason)

    async def resume():
        async for _ in resumed.reply_stream(Msg(content=[ContentBlock.text("what happened?")])):
            pass

    asyncio.run(resume())
    _assert_truthful_chain(
        [message for message in resumed_llm.requests[-1] if message["role"] in {"assistant", "tool"}], reason,
    )
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello\n"


@pytest.mark.parametrize("timeout", [0, 10])
def test_closing_stream_during_batch_persists_the_drained_chain(tmp_path, timeout):
    note = tmp_path / "note.txt"
    session = tmp_path / "sessions" / "batch.json"
    store = TaskStore(tmp_path / "tasks.db")
    task = store.start_run("req-1", "write then read", session_id="batch", model="fake")

    async def scenario():
        reading = asyncio.Event()
        agent = ReActAgent(
            "agent", BatchLLM(), _registry(note, reading), system_prompt="base",
            task_store=store, turn_timeout_seconds=timeout,
        )
        agent.context.set_session(str(session))
        stream = agent.reply_stream(Msg(
            content=[ContentBlock.text("write then read")], metadata={"task_id": task["id"]},
        ))
        try:
            async with asyncio.timeout(5):
                async for event in stream:
                    if event["type"] == "tool_result":
                        assert event["id"] == "call-write"
                        await reading.wait()
                        break
                else:
                    pytest.fail("did not observe the completed write")
        finally:
            await stream.aclose()
        _assert_truthful_chain(agent.context.messages, "the turn was cancelled")
        return agent.context.messages

    live = asyncio.run(scenario())
    assert note.read_text() == "hello\n"
    assert _tool_steps(store, task["id"]) == {"write_note": "completed", "slow_read": "unknown"}
    resumed = AgentContext()
    resumed.set_session(str(session))
    assert resumed.load(readonly=True)
    assert resumed.messages == live
    _assert_truthful_chain(resumed.get_prompt(), "the turn was cancelled")


@pytest.mark.parametrize("lost_reply", [TimeoutError, ConnectionResetError])
def test_write_with_lost_reply_is_unknown_and_not_replayed(tmp_path, lost_reply):
    note = tmp_path / "note.txt"
    registry = ToolRegistry()

    async def write_note(text):
        with note.open("a") as handle:
            handle.write(text + "\n")
        raise lost_reply("no receipt")

    registry.register(ToolDef(
        "write_note", "write", {"type": "object", "properties": {"text": {"type": "string"}}},
        write_note, risk="write",
    ))
    # Tool definitions can be edited after registration.
    registry.get("write_note").max_retries = 1
    store = TaskStore(tmp_path / "tasks.db")
    task = store.start_run("req-1", "write", session_id="write", model="fake")
    agent = ReActAgent("agent", ScriptLLM([CALLS[:1], CALLS[:1]]), registry, system_prompt="base", task_store=store)
    session = tmp_path / "sessions" / "write.json"
    agent.context.set_session(str(session))

    async def issue():
        message = Msg(content=[ContentBlock.text("write")], metadata={"task_id": task["id"]})
        events = await _collect(agent.reply_stream(message))
        return next(e for e in events if e["type"] == "tool_result")

    async def scenario():
        result = await issue()
        assert note.read_text() == "hello\n"
        assert result["outcome_unknown"] and not result["retryable"] and not result["recoverable"]
        assert _tool_steps(store, task["id"]) == {"write_note": "unknown"}
        saved = SessionStore(session).load(readonly=True)["messages"]
        assert "Result completeness: none" in dict(_chain(saved, CALLS[:1]))["call-write"]
        assert (await issue())["recovery_blocked"]
        assert note.read_text() == "hello\n"

    asyncio.run(scenario())


def test_a_call_cancelled_while_awaiting_approval_is_recorded_as_not_started(tmp_path):
    calls = [CALLS[0], {"id": "call-guarded", "name": "guarded_write", "arguments": json.dumps({"text": "x"})}]
    note = tmp_path / "note.txt"
    session = tmp_path / "sessions" / "approval.json"
    asked = asyncio.Event()
    entered: list[str] = []

    async def wait_for_person(request: dict) -> str:
        del request
        asked.set()
        await asyncio.Event().wait()
        return "once"

    def guarded_write(text: str):
        entered.append(text)
        return "written"

    registry = _registry(note, asyncio.Event())
    registry.register(ToolDef(
        name="guarded_write", description="write after approval", fn=guarded_write, risk="write",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        permission_check=lambda args: {"kind": "fixture_write", "scope": "fixture:x", "target": "x"},
        permission_grant=lambda args, request, decision: None,
    ))
    registry.set_approval_handler(wait_for_person)
    agent = ReActAgent("agent", BatchLLM(calls=calls), registry, system_prompt="base")
    agent.context.set_session(str(session))

    async def scenario():
        async def consume():
            async for _ in agent.reply_stream(Msg(content=[ContentBlock.text("write twice")])):
                pass

        turn = asyncio.create_task(consume())
        await asyncio.wait_for(asked.wait(), timeout=5)
        turn.cancel()
        await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), timeout=10)

    asyncio.run(scenario())

    # The guarded tool was never entered: the person had not answered yet.
    assert entered == []
    assert note.read_text(encoding="utf-8") == "hello\n"
    for messages in (agent.context.messages, SessionStore(session).load(readonly=True)["messages"]):
        chain = dict(_chain(messages, calls))
        assert chain["call-write"].startswith("[Tool result: write_note | status: success]")
        assert chain["call-guarded"].startswith(
            "[Tool result: guarded_write | status: error]\n[ToolNotStarted] guarded_write did not start: "
            "the turn was cancelled first"
        )
        assert "ToolOutcomeUnknown" not in chain["call-guarded"]


def test_a_cancelled_non_streaming_reply_saves_the_same_chain(tmp_path):
    note = tmp_path / "note.txt"
    session = tmp_path / "sessions" / "reply.json"
    read_started = asyncio.Event()
    agent = ReActAgent("agent", BatchLLM(), _registry(note, read_started), system_prompt="base")
    agent.context.set_session(str(session))

    async def scenario():
        turn = asyncio.create_task(agent.reply(Msg(content=[ContentBlock.text("write then read")])))
        await asyncio.wait_for(read_started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        turn.cancel()
        outcome = await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), timeout=10)
        # The caller still sees its cancellation.
        assert isinstance(outcome[0], asyncio.CancelledError)

    asyncio.run(scenario())

    assert note.read_text(encoding="utf-8") == "hello\n"
    # Read back from disk by a fresh context, as the next process would.
    restored = AgentContext()
    restored.set_session(str(session))
    assert restored.load()
    _assert_truthful_chain(restored.messages, "the turn was cancelled")
    assert restored.messages == json.loads(json.dumps(agent.context.messages))


# How the model request ends: the error raised, its arguments, and the stream's error code.
MODEL_ENDINGS = {
    "model_error": (LLMResponseError, ("stream_closed", "connection dropped"), "stream_closed"),
    "idle_timeout": (LLMIdleTimeout, ("the model made no progress",), "idle_timeout"),
    "overall_timeout": (LLMOverallTimeout, ("the model request ran out of time",), "overall_timeout"),
}


class ModelErrorLLM(BatchLLM):
    """The first request completes a write; the next one fails with the given model error."""

    def __init__(self, ending: str = "model_error"):
        super().__init__(calls=[CALLS[0]])
        self.error, self.error_args, _ = MODEL_ENDINGS[ending]

    async def chat_stream(self, messages, tools):
        if self.requests:
            self.requests.append(messages)
            raise self.error(*self.error_args)
        async for event in super().chat_stream(messages, tools):
            yield event


def _run_to_model_error(root, entry: str, ending: str = "model_error") -> list[dict]:
    """Run one turn that ends on a model error or timeout; return its history as saved on disk."""
    error, _, code = MODEL_ENDINGS[ending]
    note = root / "note.txt"
    session = root / "sessions" / f"{entry}.json"
    llm = ModelErrorLLM(ending)
    agent = ReActAgent("agent", llm, _registry(note, asyncio.Event()), system_prompt="base")
    agent.context.set_session(str(session))
    message = Msg(content=[ContentBlock.text("write a note")])

    async def scenario():
        if entry == "reply":
            # The non-streaming caller still sees the error.
            with pytest.raises(error):
                await agent.reply(message)
        else:
            events = [event async for event in agent.reply_stream(message)]
            assert [event.get("code") for event in events if event.get("type") == "error"] == [code]
            assert events[-1]["type"] == "done"

    asyncio.run(scenario())

    assert note.read_text(encoding="utf-8") == "hello\n"
    assert len(llm.requests) == 2
    # Read back from disk by a fresh context, as the next process would.
    restored = AgentContext()
    restored.set_session(str(session))
    assert restored.load()
    assert restored.messages == json.loads(json.dumps(agent.context.messages))
    return restored.messages


@pytest.mark.parametrize("ending", list(MODEL_ENDINGS))
def test_a_model_error_or_timeout_after_a_completed_call_saves_the_chain_from_either_entry_point(
    tmp_path, monkeypatch, ending,
):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        ReActAgent, "_make_turn_change_store",
        lambda self, key: TurnChangeStore(tmp_path, key, root=tmp_path / "turn-changes"),
    )
    saved = {entry: _run_to_model_error(tmp_path / entry, entry, ending) for entry in ("reply", "reply_stream")}

    for messages in saved.values():
        assert [message["role"] for message in messages] == ["user", "assistant", "tool"]
        chain = dict(_chain(messages, [CALLS[0]]))
        assert chain["call-write"].startswith("[Tool result: write_note | status: success]\nwrote 5 bytes to note.txt")
    # reply() leaves the same history behind as reply_stream().
    untimed = {
        entry: [{key: value for key, value in message.items() if key != "timestamp"} for message in messages]
        for entry, messages in saved.items()
    }
    assert untimed["reply"] == untimed["reply_stream"]


def test_refusals_and_the_budget_check_before_a_call_keep_their_own_labels(tmp_path):
    calls = [
        {"id": "call-invalid", "name": "write_note", "arguments": "{}"},
        {"id": "call-wait", "name": "wait_past_work_deadline", "arguments": "{}"},
        {"id": "call-late", "name": "write_note", "arguments": json.dumps({"text": "late"})},
    ]
    note = tmp_path / "note.txt"
    session = tmp_path / "sessions" / "budget.json"

    async def wait_past_work_deadline():
        budget = current_turn_budget()
        assert budget is not None
        await asyncio.sleep(max(0.0, budget.work_deadline - time.monotonic()) + 0.02)
        return "waited"

    registry = _registry(note, asyncio.Event())
    registry.register(ToolDef(
        name="wait_past_work_deadline", description="wait", fn=wait_past_work_deadline, risk="write",
        parameters={"type": "object", "properties": {}},
    ))
    agent = ReActAgent(
        "agent", BatchLLM(calls=calls), registry, system_prompt="base", turn_timeout_seconds=1.0,
    )
    agent.context.set_session(str(session))

    async def scenario():
        return [event async for event in agent.reply_stream(Msg(content=[ContentBlock.text("go")]))]

    events = asyncio.run(scenario())

    assert [event.get("code") for event in events if event.get("type") == "error"] == ["turn_budget_exhausted"]
    assert not note.exists()
    for messages in (agent.context.messages, SessionStore(session).load(readonly=True)["messages"]):
        chain = dict(_chain(messages, calls))
        # Refused by argument validation: its own result, not a relabel.
        assert chain["call-invalid"].startswith("[Tool result: write_note | status: error]\n[ToolInputError]")
        assert chain["call-wait"].startswith("[Tool result: wait_past_work_deadline | status: success]\nwaited")
        # Stopped by the budget check before its tool was entered.
        assert chain["call-late"].startswith(
            "[Tool result: write_note | status: error]\n[ToolNotStarted] write_note did not start: "
            "the turn ran out of time first"
        )


def test_a_call_that_never_ran_is_not_started_in_the_task_store_and_may_run_later(tmp_path):
    calls = [CALLS[0], {"id": "call-guarded", "name": "guarded_write", "arguments": json.dumps({"text": "x"})}]
    note = tmp_path / "note.txt"
    asked = asyncio.Event()
    answers = ["wait", "once"]
    entered: list[str] = []

    async def decide(request: dict) -> str:
        del request
        asked.set()
        if answers.pop(0) == "wait":
            await asyncio.Event().wait()
        return "once"

    def guarded_write(text: str):
        entered.append(text)
        return "written"

    registry = _registry(note, asyncio.Event())
    registry.register(ToolDef(
        name="guarded_write", description="write after approval", fn=guarded_write, risk="write",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        permission_check=lambda args: {"kind": "fixture_write", "scope": "fixture:x", "target": "x"},
        permission_grant=lambda args, request, decision: None,
    ))
    registry.set_approval_handler(decide)
    store = TaskStore(tmp_path / "tasks.db")
    task = store.start_run("req-1", "write twice", session_id="approval", model="fake")
    # The second turn sends the very same calls again, as a replay of the turn would.
    agent = ReActAgent("agent", ScriptLLM([calls, calls]), registry, system_prompt="base", task_store=store)
    agent.context.set_session(str(tmp_path / "sessions" / "approval.json"))
    message = {"task_id": task["id"]}

    async def scenario():
        async def consume():
            async for _ in agent.reply_stream(Msg(content=[ContentBlock.text("write twice")], metadata=message)):
                pass

        turn = asyncio.create_task(consume())
        await asyncio.wait_for(asked.wait(), timeout=5)
        turn.cancel()
        await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), timeout=10)
        # History and the task store agree: the guarded call never started.
        assert _tool_steps(store, task["id"]) == {"write_note": "completed", "guarded_write": "not_started"}
        assert "[ToolNotStarted] guarded_write" in dict(_chain(agent.context.messages, calls))["call-guarded"]

        events = [event async for event in agent.reply_stream(
            Msg(content=[ContentBlock.text("again")], metadata=message))]
        return {event["id"]: event for event in events if event.get("type") == "tool_result"}

    results = asyncio.run(scenario())

    # The completed write is not repeated; the call that never ran is no
    # possible duplicate, so it runs now (after its approval).
    assert results["call-write"].get("cached") is True
    assert note.read_text(encoding="utf-8") == "hello\n"
    assert not results["call-guarded"]["error"] and entered == ["x"]
    assert _tool_steps(store, task["id"]) == {"write_note": "completed", "guarded_write": "completed"}


def test_a_call_that_started_without_a_result_is_never_replayed(tmp_path):
    async def scenario():
        agent, llm, store, task, session, note, events = await _run_interrupted(tmp_path, cancel=True)
        assert _tool_steps(store, task["id"]) == {"write_note": "completed", "slow_read": "unknown"}
        agent.llm = ScriptLLM([CALLS])
        replay = Msg(content=[ContentBlock.text("again")], metadata={"task_id": task["id"]})
        events = await asyncio.wait_for(_collect(agent.reply_stream(replay)), timeout=10)
        return {event["id"]: event for event in events if event.get("type") == "tool_result"}, note

    results, note = asyncio.run(scenario())

    assert results["call-write"].get("cached") is True
    assert results["call-read"].get("recovery_blocked") is True
    assert "[ToolRecoveryBlocked]" in results["call-read"]["error"]
    # The queued write was never claimed before, so it runs once now.
    assert not results["call-second-write"]["error"]
    assert note.read_text(encoding="utf-8") == "hello\nsecond\n"


async def _collect(stream) -> list[dict]:
    return [event async for event in stream]


def test_a_synchronous_tool_still_queued_for_a_thread_is_not_started(tmp_path):
    calls = [CALLS[0], {"id": "call-sync", "name": "sync_write", "arguments": json.dumps({"text": "x"})}]
    note = tmp_path / "note.txt"
    ran: list[str] = []
    release = threading.Event()
    occupied: list[asyncio.Future] = []

    def sync_write(text: str):
        ran.append(text)
        return "written"

    def occupy_the_worker(name, args, tool_def):
        # Runs on the loop after the durable claim: the pool's only worker is
        # now busy, so the tool's own thread call has to wait in the queue.
        del args, tool_def
        if name == "sync_write":
            occupied.append(asyncio.get_running_loop().run_in_executor(None, release.wait))

    registry = _registry(note, asyncio.Event())
    registry.register(ToolDef(
        name="sync_write", description="blocking write", fn=sync_write, risk="write",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ))
    registry.hooks.on_before_tool(occupy_the_worker)
    store = TaskStore(tmp_path / "tasks.db")
    task = store.start_run("req-1", "write", session_id="sync", model="fake")
    agent = ReActAgent("agent", BatchLLM(calls=calls), registry, system_prompt="base", task_store=store)
    agent.context.set_session(str(tmp_path / "sessions" / "sync.json"))

    async def scenario():
        pool = ThreadPoolExecutor(max_workers=1)
        asyncio.get_running_loop().set_default_executor(pool)
        message = Msg(content=[ContentBlock.text("write")], metadata={"task_id": task["id"]})

        async def consume():
            async for _ in agent.reply_stream(message):
                pass

        turn = asyncio.create_task(consume())
        try:
            for _ in range(500):
                if occupied:
                    break
                await asyncio.sleep(0.01)
            assert occupied, "the tool call never reached its thread"
            await asyncio.sleep(0.1)
            turn.cancel()
            await asyncio.sleep(0.1)
        finally:
            # Cancellation's own bookkeeping waits behind the busy worker too.
            release.set()
        await asyncio.wait_for(asyncio.gather(turn, *occupied, return_exceptions=True), timeout=10)
        pool.shutdown(wait=True)

    asyncio.run(scenario())

    assert ran == []
    assert _tool_steps(store, task["id"]) == {"write_note": "completed", "sync_write": "not_started"}
    chain = dict(_chain(agent.context.messages, calls))
    assert chain["call-sync"].startswith(
        "[Tool result: sync_write | status: error]\n[ToolNotStarted] sync_write did not start"
    )


def test_a_synchronous_tool_timed_out_in_the_thread_queue_did_not_execute():
    ran: list[str] = []
    release = threading.Event()
    registry = ToolRegistry()
    registry.register(ToolDef(
        name="sync_write", description="blocking write", fn=lambda: ran.append("x") or "written",
        risk="read", timeout=0.2, parameters={"type": "object", "properties": {}},
    ))

    async def scenario():
        pool = ThreadPoolExecutor(max_workers=1)
        loop = asyncio.get_running_loop()
        loop.set_default_executor(pool)
        blocker = loop.run_in_executor(None, release.wait)
        try:
            return await registry.execute("sync_write", {})
        finally:
            release.set()
            await blocker
            pool.shutdown(wait=True)

    result = asyncio.run(scenario())

    # The registry's own deadline passed while the call waited for a thread.
    assert "[ToolTimeout]" in result["error"]
    assert result.get("not_executed") is True
    assert ran == []
