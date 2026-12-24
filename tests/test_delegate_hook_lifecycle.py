"""A workspace worker owns its staged writes until session revocation or actual exit."""

import asyncio
import json

import pytest

from agent.runtime.tools.delegate import register_delegate_tools
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox
from test_delegate import SequenceLLM
from test_delegate import process_manager as process_manager


def call(name, **args):
    return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": json.dumps(args)}]}


def delegate_workspace(root, *models):
    registry = ToolRegistry()
    sandbox = LocalSandbox(workdir=str(root))
    register_file_tools(registry, str(root), sandbox=sandbox)
    workers = iter(models)
    register_delegate_tools(registry, llm_getter=lambda: next(workers), sandbox=sandbox)

    async def execute(name, **args):
        response = await registry.execute(name, args, task_id="owner")
        assert not response["error"], response
        return json.loads(response["output"])

    return registry, execute


class DraftWorker:
    def __init__(self, outcome):
        self.outcome = outcome
        self.staged = asyncio.Event()
        self.resume = asyncio.Event()
        self.observation = ""

    async def chat(self, messages, **kwargs):
        if self.outcome == "timed_out" and self.staged.is_set():
            raise asyncio.TimeoutError
        last = messages[-1]
        if last["role"] == "user":
            return call("begin_file_write", path="draft.txt", overwrite=False)
        if last["tool_call_id"] == "begin_file_write":
            receipt = json.loads(json.loads(last["content"])["output"])
            return call("write_file_chunk", write_id=receipt["write_id"], sequence=0, content="partial")
        if last["tool_call_id"] == "read_file":
            self.observation = last["content"]
        else:
            self.staged.set()
            if self.outcome == "failed":
                raise RuntimeError("scripted worker failure")
            if self.outcome == "timed_out":
                raise asyncio.TimeoutError
            if self.outcome in {"cancelled", "switch"}:
                await self.resume.wait()
                return call("read_file", path="fixture.txt")
        return {"content": "finished", "tool_calls": []}


@pytest.mark.parametrize("mode", ["explorer", "worker"])
def test_same_workspace_delegate_preserves_parent_and_sibling_writes(tmp_path, process_manager, mode):
    async def scenario():
        (tmp_path / "fixture.txt").write_text("fixture", encoding="utf-8")
        writer = DraftWorker("switch")
        reader = SequenceLLM([call("read_file", path="fixture.txt"), {"content": "read", "tool_calls": []}])
        _, execute = delegate_workspace(tmp_path, writer, reader)
        root = str(tmp_path)
        background = await execute("delegate_task", goal="draft", mode="worker", workspace_root=root, background=True)
        try:
            await asyncio.wait_for(writer.staged.wait(), timeout=5)
            stage = tmp_path / ".astra/file-transactions"
            (sibling_part,) = stage.glob("*.part")
            ident = (await execute("begin_file_write", path="parent.txt"))["write_id"]
            await execute("write_file_chunk", write_id=ident, sequence=0, content="开头")
            pending = stage / "pending.tmp"
            pending.write_bytes(b"manifest in progress")

            result = await execute("delegate_task", goal="read", mode=mode, workspace_root=root)
            assert result["worker_status"] == "completed", result
            assert sibling_part.read_bytes() == b"partial"
            assert pending.read_bytes() == b"manifest in progress"
            assert (stage / f"{ident}.manifest.json").is_file()
        finally:
            writer.resume.set()
            finished = await execute("delegate_poll", process_id=background["process_id"], wait_ms=5000)

        assert finished["result"]["worker_status"] == "completed" and not sibling_part.exists()
        await execute("write_file_chunk", write_id=ident, sequence=1, content="-end")
        target = tmp_path / "parent.txt"
        assert not target.exists()
        await execute("commit_file_write", write_id=ident)
        assert target.read_bytes() == "开头-end".encode()
        audit = (stage / "audit.jsonl").read_text(encoding="utf-8")
        assert "process_restart" not in audit

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["completed", "failed", "timed_out", "cancelled", "switch"])
def test_delegate_owns_unfinished_write_until_exit_or_session_end(tmp_path, process_manager, outcome, monkeypatch):
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "1")
    async def scenario():
        child = tmp_path / "worker"
        config = child / ".astra"
        config.mkdir(parents=True)
        stage = config / "file-transactions"
        (child / "fixture.txt").write_text("fixture", encoding="utf-8")
        rule = {"event": "after_tool", "tool": "read_file", "action": "annotate", "message": "local rule"}
        (config / "hooks.json").write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
        model = DraftWorker(outcome)
        registry, execute = delegate_workspace(tmp_path, model)
        registry.grants.remember("session", ["parent"])

        result = await execute(
            "delegate_task",
            goal="start a draft",
            mode="worker",
            timeout=15,
            workspace_root=str(child),
            background=outcome == "cancelled",
            foreground_yield_ms=20 if outcome == "switch" else 0,
        )
        if outcome in {"cancelled", "switch"}:
            await asyncio.wait_for(model.staged.wait(), timeout=5)
            (part,) = stage.glob("*.part")
            assert part.read_bytes() == b"partial"
            pid = result["process_id"]
            if outcome == "cancelled":
                result = await execute("delegate_cancel", process_id=pid)
                assert result["worker"]["status"] == "cancelled"
            else:
                registry.hooks.dispatch_session_end("owner", "session_switch")
                assert not part.exists() and not registry.grants.covering(["parent"])
                registry.grants.remember("session", ["parent"])
                model.resume.set()
                result = (await execute("delegate_poll", process_id=pid, wait_ms=5000))["result"]
                assert "local rule" in model.observation
        if outcome != "cancelled":
            assert result["worker_status"] == ("completed" if outcome == "switch" else outcome), result
        assert registry.grants.covering(["parent"]) == "session"
        assert not (child / "draft.txt").exists()
        assert not list(stage.glob("*.part")) and not list(stage.glob("*.manifest.json"))
        registry.hooks.dispatch_session_end("next", "shutdown")
        records = [json.loads(line) for line in (stage / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [row["bytes"] for row in records if row["event"] == "discarded"] == [len(b"partial")]

    asyncio.run(scenario())
