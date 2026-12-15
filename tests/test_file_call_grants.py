"""A one-shot filesystem decision belongs to one invocation, including its worker threads."""

import asyncio
import contextvars

import pytest

from agent.runtime.tools.documents import register_document_tools
from agent.runtime.tools.files import FilesystemPolicy, register_file_tools
from agent.runtime.tools.registry import ToolRegistry


@pytest.fixture
def workspace(tmp_path):
    tmp_path = tmp_path.resolve()
    root = tmp_path / "work"
    root.mkdir()
    target = tmp_path / "reports" / "notes.md"
    target.parent.mkdir()
    target.write_text("# Notes\n", encoding="utf-8")
    registry = ToolRegistry()
    register_file_tools(registry, str(root), policy=FilesystemPolicy(root))
    register_document_tools(registry)
    return registry, target


@pytest.mark.parametrize("directory", [False, True])
def test_an_active_read_cannot_authorize_a_sibling_or_nested_document(workspace, directory):
    registry, target = workspace
    first = "search_files" if directory else "read_file"
    path = target.parent if directory else target
    args = {"path": str(path), **({"pattern": "*.md"} if directory else {})}
    entered, release = asyncio.Event(), asyncio.Event()
    requests, nested, boundary_checks = [], [], []
    started = asyncio.Event()

    def check_boundary(phase):
        policy = registry.filesystem_policy
        if policy.permission_request(str(target), write=False, operation="Read") is not None:
            boundary_checks.append(phase)

    async def approve(request):
        requests.append(request["target"])
        return "once" if len(requests) == 1 else "deny"

    async def other():
        return await registry.execute("doc_outline", {"path": str(target)}, call_id="same", on_start=started.set)

    async def hold(name, _args, _tool, invoke):
        if name == first:
            entered.set()
            await release.wait()
            nested.append(await other())
        return await invoke()

    registry.set_approval_handler(approve)
    registry.hooks.on_around_tool(hold)
    registry.hooks.on_before_tool(lambda name, *_: check_boundary("before") if name == "doc_outline" else None)
    registry.get("doc_outline").permission_finalizer = lambda _: check_boundary("cleanup")

    async def scenario():
        active = asyncio.create_task(registry.execute(first, args, call_id="same"))
        await entered.wait()
        sibling = await other()
        release.set()
        result = await active
        assert not result["error"] and ("notes.md" if directory else "Notes") in result["output"]
        assert not started.is_set()
        assert sibling["error_type"] == nested[0]["error_type"] == "approval_denied"
        assert requests == [str(path), str(target), str(target)]
        assert boundary_checks == ["before", "cleanup", "before", "cleanup"]

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("order", [("read_file", "doc_outline"), ("doc_outline", "read_file")])
def test_overlapping_once_grants_end_independently(workspace, order):
    registry, target = workspace
    policy = registry.filesystem_policy
    ready = {name: asyncio.Event() for name in ("read_file", "doc_outline")}
    finish = {name: asyncio.Event() for name in ready}
    offered = asyncio.Barrier(2)

    async def approve(request):
        if all(event.is_set() for event in ready.values()):
            return "deny"
        await offered.wait()
        if request["tool_name"] == "doc_outline":
            await ready["read_file"].wait()
        return "once"

    async def hold(name, _args, _tool, invoke):
        ready[name].set()
        await finish[name].wait()
        return await invoke()

    registry.set_approval_handler(approve)
    registry.hooks.on_around_tool(hold)

    async def scenario():
        args = {"path": str(target)}
        tasks = {name: asyncio.create_task(registry.execute(name, args)) for name in ready}
        await ready["doc_outline"].wait()
        for name in order:
            finish[name].set()
            result = await tasks[name]
            assert not result["error"] and "Notes" in result["output"]
        assert policy.permission_request(str(target), write=False, operation="Read")
        registry.hooks.dispatch_session_end("test", "session_switch")
        assert (await registry.execute("read_file", args))["error_type"] == "approval_denied"

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_cancelled_read_revokes_copied_contexts(workspace):
    registry, target = workspace
    policy = registry.filesystem_policy
    entered = asyncio.Event()
    copies = []

    async def hold(_name, _args, _tool, invoke):
        assert await asyncio.to_thread(policy.resolve, str(target)) == target
        copies.append(contextvars.copy_context())
        entered.set()
        await asyncio.Event().wait()
        return await invoke()

    registry.set_approval_handler(lambda _: asyncio.sleep(0, result="once"))
    registry.hooks.on_around_tool(hold)

    async def scenario():
        active = asyncio.create_task(registry.execute("read_file", {"path": str(target)}))
        await entered.wait()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        with pytest.raises(ValueError, match="outside allowed"):
            await asyncio.to_thread(copies[0].run, policy.resolve, str(target))

    asyncio.run(asyncio.wait_for(scenario(), 5))
