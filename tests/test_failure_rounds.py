import asyncio
import json

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolDef, ToolRegistry


def exercise(tmp_path, batches):
    requests = []
    attempts = []
    active = peak = 0

    class Planner:
        async def chat_stream(self, messages, tools):
            index = len(requests)
            requests.append((bool(tools), json.dumps(messages, ensure_ascii=False)))
            if tools and index < len(batches):
                calls = []
                for n, result in enumerate(batches[index]):
                    target = f"{result}-{index}-{n}"
                    args = {} if result == "skip" else {"target": target}
                    calls.append({"name": "lookup", "id": target, "arguments": json.dumps(args)})
                yield {"type": "tool_calls", "calls": calls, "content": "", "reasoning_content": "", "usage": None}
                return
            yield {"type": "done", "content": "done", "usage": None}

    async def lookup(target):
        nonlocal active, peak
        attempts.append(target)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if target.startswith("ok-"):
            return "found"
        raise RuntimeError("no match")

    registry = ToolRegistry(artifact_dir=tmp_path)
    registry.register(ToolDef("lookup", "find a contact", {
        "type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"],
    }, lookup, risk="read"))
    agent = ReActAgent("test", Planner(), registry, max_iterations=12, failure_threshold=3, tool_concurrency=5)

    async def conversation():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("look up the addresses")]))]

    events = asyncio.run(conversation())
    opened = any("circuit opened" in e.get("message", "") for e in events)
    return requests, attempts, peak, opened


@pytest.mark.parametrize("sizes", [(5,), (3, 2)])
def test_parallel_failures_leave_the_next_round_available(tmp_path, sizes):
    requests, attempts, peak, opened = exercise(tmp_path, [["fail"] * size for size in sizes] + [["ok"]])
    assert peak > 1
    assert not opened
    assert all(has_tools and "Failure streak" not in prompt for has_tools, prompt in requests)
    assert len(attempts) == 6 and attempts[-1].startswith("ok-")


@pytest.mark.parametrize("size", [1, 2])
def test_notice_and_stop_are_based_on_decisions(tmp_path, size):
    requests, attempts, _, opened = exercise(tmp_path, [["fail"] * size] * 6)
    assert len(attempts) == 5 * size and opened
    assert "Failure streak" not in requests[2][1]
    assert requests[3][1].count("failed 3 times in a row") == 1
    assert not requests[-1][0]


def test_success_in_same_batch_resets_the_streak(tmp_path):
    requests, attempts, _, opened = exercise(tmp_path, [["fail"], ["fail", "fail", "ok"], ["fail"], ["fail"]])
    assert not opened and len(attempts) == 6
    assert all("Failure streak" not in prompt for _, prompt in requests)


def test_missing_arguments_do_not_count_as_a_failed_execution(tmp_path):
    requests, attempts, _, opened = exercise(tmp_path, [["fail"], ["skip"], ["fail"]])
    assert len(attempts) == 2 and not opened
    assert "Failure streak" not in requests[-1][1]
