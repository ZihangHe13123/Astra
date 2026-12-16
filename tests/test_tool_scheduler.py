import asyncio

import pytest

from agent.runtime.tool_scheduler import execute_ordered
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from test_search_responsiveness import call, make_agent


@pytest.mark.parametrize(("initial", "updated"), [(1, 4), (4, 2), (2, 1)])
def test_concurrency_change_takes_effect_on_the_next_batch(tmp_path, initial, updated):
    async def scenario():
        registry = ToolRegistry(artifact_dir=tmp_path)

        async def read():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            agent.tool_concurrency = updated
            try:
                # Keep a full group active together without relying on elapsed time.
                await group.wait()
                await asyncio.sleep(0)
                return "ok"
            finally:
                active -= 1

        registry.register(ToolDef("read", "read", {"type": "object"}, read, risk="read"))
        agent = make_agent(registry, tool_concurrency=initial)
        for batch, expected in enumerate((initial, updated)):
            active = peak = 0
            group = asyncio.Barrier(expected)
            calls = [call("read", f"{batch}-{i}") for i in range(8)]
            results = await asyncio.wait_for(agent._execute_tool_calls(calls), 2)
            assert [result["output"] for result in results] == ["ok"] * len(calls)
            assert peak == expected and active == 0

    asyncio.run(scenario())


def test_reads_observe_the_correct_version_across_write_barriers(tmp_path):
    async def scenario():
        path = tmp_path / "state.txt"
        path.write_text("before")
        registry = ToolRegistry(artifact_dir=tmp_path / "results")

        async def read():
            return path.read_text()

        async def write():
            path.write_text("after")
            return "written"

        for name, fn, risk in [("read", read, "read"), ("write", write, "write")]:
            registry.register(ToolDef(name, name, {"type": "object"}, fn, risk=risk))
        events = await make_agent(registry)._execute_tool_calls([
            call("read", "before"), call("write", "change"), call("read", "after"),
        ])
        assert [event["output"] for event in events] == ["before", "written", "after"]
        assert path.read_text() == "after"
    asyncio.run(scenario())


def test_queued_tool_reclassified_as_exclusive_waits_for_the_pool_to_drain():
    async def scenario():
        release = asyncio.Event()
        both = asyncio.Event()
        running = set()
        order = []
        exclusive = set()

        async def execute(index):
            if index == 2:
                assert not running
            running.add(index)
            order.append(index)
            if index == 0:
                await release.wait()
            if index == 1:
                exclusive.add(2)
                both.set()
            running.remove(index)
            return index

        task = asyncio.create_task(execute_ordered(list(range(4)), execute, lambda index: index not in exclusive, 2))
        await asyncio.wait_for(both.wait(), 1)
        await asyncio.sleep(0)
        assert order == [0, 1]
        release.set()
        assert await task == [0, 1, 2, 3]
        assert order == [0, 1, 2, 3]
    asyncio.run(scenario())


def test_scheduler_failure_drains_started_calls_and_never_starts_the_barrier():
    async def scenario():
        running = asyncio.Event()
        stopped = asyncio.Event()
        order = []

        async def execute(index):
            order.append(index)
            if index == 0:
                running.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            if index == 1:
                await running.wait()
                raise ValueError("injected scheduler failure")
            return index

        with pytest.raises(ValueError, match="injected"):
            await execute_ordered([0, 1, 2], execute, lambda index: index != 2, 2)
        assert stopped.is_set()
        assert order == [0, 1]
    asyncio.run(scenario())
