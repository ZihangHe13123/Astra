"""Exit a real child without unwinding the agent, then open the durable session."""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from turn_fixture import simulate_backend_exit
from agent.core.msg import ContentBlock, Msg
from agent.runtime import codex_wire
from agent.runtime.context import AgentContext
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry

USER = "deliver four notices"
IDS = ["call-1", "call-2", "call-3", "call-4"]


class Model:
    class config:
        model = "fixture"
        capabilities = frozenset({"reasoning", "vision"})

    def __init__(self, phase="answer"):
        self.phase = phase
        self.seen = []

    async def chat_stream(self, messages, tools, **kwargs):
        self.seen.append(messages)
        if self.phase == "first_request":
            os._exit(72)
        if self.phase == "answer" or len(self.seen) > 1:
            yield {"type": "done", "content": "ok", "usage": None}
            return
        ids = IDS[:1] if self.phase == "direct" else IDS
        calls = [{"id": key, "name": "notify", "arguments": json.dumps({"item": i})}
                 for i, key in enumerate(ids, 1)]
        state = {"provider": "openai-codex", "account": codex_wire.account_scope("test"), "model": "fixture",
                 "signature": codex_wire.signature({"content": "", "tool_calls": calls}),
                 "items": [{"type": "reasoning", "encrypted_content": "opaque"}] +
                          [{"type": "function_call", "call_id": key} for key in ids]}
        yield {"type": "tool_calls", "content": "", "calls": calls, "_provider_state": state,
               "reasoning_content": "reasoning for replay", "usage": None}


async def _child(root, phase):
    store = TaskStore(root / "tasks.db")
    task = store.start_run("one", USER, session_id="batch")
    tools = ToolRegistry(artifact_dir=root / "results")

    async def notify(item):
        with (root / "attempts").open("a") as out:
            print(item, file=out)
        if item == 2 and phase in {"sync_setting", "async_setting"}:
            # A /think save can land after one real effect but before the
            # remaining calls have results. Exit without unwinding the turn.
            ctx.show_reasoning = False
            if phase == "async_setting":
                await ctx.save_async()
            else:
                ctx.save()
            os._exit(72)
        if item == 2 and phase in {"running", "uncached", "failure"}:
            os._exit(72)
        if phase == "failure":
            raise ValueError("fixture delivery failed")
        return f"delivered {item}"

    tools.register(ToolDef("notify", "deliver", {
        "type": "object", "properties": {"item": {"type": "integer"}}, "required": ["item"],
    }, notify, risk="write", cache_results=phase != "uncached", return_direct=phase == "direct"))
    agent = ReActAgent("test", Model(phase), tools, task_store=store)
    ctx = agent.context
    ctx.set_session(str(root / "batch.json"))
    ctx.add_user("previous request")
    ctx.add_assistant("previous answer")
    ctx.save()
    original_checkpoint = store.checkpoint
    original_header = SessionStore._write_header

    def checkpoint(run_id, data):
        if data["phase"] == "after_llm":
            # Excludes any uncommitted journal suffix from the interrupted write.
            (root / "committed").write_bytes(SessionStore(ctx.session_path).jsonl_path.read_bytes())
        if phase == "before_checkpoint" and data["phase"] == "after_llm":
            os._exit(72)
        if phase == "after_save" and data["phase"] == "after_tools":
            os._exit(72)
        original_checkpoint(run_id, data)

    def write_header(self, header):
        if phase in {"saving", "direct"} and any(m["role"] == "tool" for m in ctx.messages):
            os._exit(72)  # Journal append done, commit header not published.
        original_header(self, header)

    store.checkpoint = checkpoint
    SessionStore._write_header = write_header
    user = Msg(content=[ContentBlock.text(USER), ContentBlock.image_url("data:image/png;base64,AA==")],
               metadata={"task_id": task["id"]})
    events = [event async for event in agent.reply_stream(user)]
    raise AssertionError([e.get("message", e["type"]) for e in events])


def crash(root, phase="running"):
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), HOME=str(root),
               ASTRA_HOME=str(root / "state"), ASTRA_ENV_FILE=str(root / "missing"), AGENT_PROJECT_ROOT=str(root))
    result = subprocess.run([sys.executable, __file__, str(root), phase], cwd=root, env=env,
                            timeout=30, capture_output=True, text=True)
    assert result.returncode == 72, result.stderr
    return TaskStore(root / "tasks.db"), root / "batch.json"


def read(path, *, branch=None):
    ctx = AgentContext()
    ctx.enforce_session_ownership = True
    ctx.set_session(str(path), branch_id=branch)
    ctx.load()
    return ctx


def reopen(path, tasks):
    from agent.runtime.interrupted_batch import recover_tool_batch
    ctx = read(path)
    recover_tool_batch(ctx, tasks, mark=True)
    return ctx


def test_user_and_image_durable_before_first_request(tmp_path):
    _, path = crash(tmp_path, "first_request")
    user = read(path).messages[-1]
    assert user["role"] == "user" and user["content"][0]["text"] == USER
    assert "Image:" in user["content"][1]["text"] and "api_content" not in user


@pytest.mark.parametrize("phase", ["running", "uncached", "failure", "saving", "direct", "sync_setting", "async_setting"])
def test_crash_recovers_one_complete_ordered_batch_and_replays_it_once(tmp_path, phase):
    tasks, path = crash(tmp_path, phase)
    task_id = tasks.last_started_task_id("batch")
    checkpoint = tasks.get_task(task_id)["checkpoint"]
    assert checkpoint["phase"] == "after_llm"
    assert checkpoint["assistant"]["reasoning_content"] == "reasoning for replay"
    assert checkpoint["assistant"]["_provider_state"]["items"][0]["encrypted_content"] == "opaque"
    before = read(path)
    if phase in {"sync_setting", "async_setting"}:
        assert not before.show_reasoning
    prefix = before.messages
    assert len(prefix) == 3 and prefix[-1]["role"] == "user"
    journal = SessionStore(path).jsonl_path
    raw = (tmp_path / "committed").read_bytes()
    assert raw and journal.read_bytes().startswith(raw)
    if phase in {"saving", "direct"}:
        assert len(journal.read_bytes()) > len(raw)
    ctx = reopen(path, tasks)
    msgs = ctx.messages
    assert tasks.get_task(task_id)["status"] == "interrupted"
    assert msgs[:3] == prefix and journal.read_bytes().startswith(raw)
    assert msgs[3] == checkpoint["assistant"]
    ids = IDS[:1] if phase == "direct" else IDS
    assert [m["tool_call_id"] for m in msgs[4:]] == ids
    results = [m["content"] for m in msgs[4:]]
    if phase == "direct":
        assert results == ["[Atomic interaction committed successfully.]"]
    elif phase == "saving":
        assert all(f"delivered {i}" in result for i, result in enumerate(results, 1))
    else:
        assert ("fixture delivery failed" if phase == "failure" else "delivered 1") in results[0]
        assert "[ToolOutcomeUnknown]" in results[1] and "Astra was closed" in results[1]
        assert all("[ToolNotStarted]" in result for result in results[2:])
        assert (tmp_path / "attempts").read_text().splitlines() == ["1", "2"]
    saved = journal.read_bytes()
    again = reopen(path, tasks)
    assert again.messages == msgs and journal.read_bytes() == saved
    assert "api_content" not in json.dumps(msgs)
    model = Model()
    agent = ReActAgent("test", model, ToolRegistry(artifact_dir=tmp_path / "next"))
    agent.context = again

    async def ask():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("继续")]))]

    assert asyncio.run(ask())[-1]["type"] == "done"
    prompt, = model.seen
    assistant, = [m for m in prompt if m.get("tool_calls")]
    assert assistant["reasoning_content"] == "reasoning for replay"
    _, items = codex_wire.input_items(prompt, account="test", model="fixture")
    assert any(item.get("encrypted_content") == "opaque" for item in items)
    assert [item["call_id"] for item in items if item["type"] == "function_call"] == ids
    assert [item["call_id"] for item in items if item["type"] == "function_call_output"] == ids


@pytest.mark.parametrize("phase", ["before_checkpoint", "after_save"])
def test_no_repair_outside_the_uncommitted_interval(tmp_path, phase):
    tasks, path = crash(tmp_path, phase)
    before = read(path).messages
    assert len(before) == (3 if phase == "before_checkpoint" else 8)
    if phase == "before_checkpoint":
        assert not (tmp_path / "attempts").exists()
    else:
        assert tasks.get_task(tasks.last_started_task_id("batch"))["checkpoint"]["phase"] == "after_llm"
    raw = SessionStore(path).jsonl_path.read_bytes()
    assert reopen(path, tasks).messages == before
    assert SessionStore(path).jsonl_path.read_bytes() == raw


@pytest.mark.parametrize("change", ["edit", "edit_earlier", "rollback", "branch", "newer_task"])
def test_never_restore_a_stale_batch(tmp_path, change):
    tasks, path = crash(tmp_path)
    ctx = read(path)
    if change == "branch":
        from agent.runtime.conversation_branches import ConversationBranches
        branches = ConversationBranches(path)
        source = branches.rewind_page("main")["prompts"][0]["source_ref"]
        branch, revision = branches.create_prompt_fork(source, branch_id="main", expected_revision=0)
        branches.select_head(branch, branch_id="main", expected_revision=revision)
        fork = read(path, branch=branch)
        fork.messages = list(ctx.messages)
        ctx = fork
    elif change == "rollback":
        ctx.messages.pop()
    elif change == "newer_task":
        latest = tasks.start_run("two", "later", session_id="batch")
        tasks.finish_run(latest["id"], "completed")
    else:
        ctx.replace_message_content(0 if change == "edit_earlier" else 2, "replacement")
    ctx.save()
    from agent.runtime.interrupted_batch import recover_tool_batch
    before = list(ctx.messages)
    ctx = read(path, branch=ctx.branch_id)
    recover_tool_batch(ctx, tasks, mark=True)
    assert ctx.messages == before
    assert read(path, branch=ctx.branch_id).messages == before


def test_legacy_random_claim_cannot_be_assumed_safe_to_repeat(tmp_path):
    tasks, path = crash(tmp_path, "uncached")
    with sqlite3.connect(tasks.path) as db:
        db.execute("UPDATE steps SET model_call_id=NULL WHERE kind='tool'")
    results = reopen(path, tasks).messages[4:]
    assert all("[ToolOutcomeUnknown]" in r["content"] for r in results) and len(results) == 4


@pytest.mark.parametrize("restricted", [False, True])
def test_channel_only_recovers_its_own_first_open(tmp_path, restricted):
    from agent.channels.router import AgentChannelRouter
    tasks, _ = crash(tmp_path)
    other = tasks.start_run("two", "elsewhere", session_id="other")
    agent = ReActAgent("test", Model(), ToolRegistry(), task_store=tasks)
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path, tasks=tasks)
    open_channel = router._chat_context if restricted else router._context
    ctx = open_channel("batch")
    assert len(ctx.messages) == 8
    assert tasks.get_task(tasks.last_started_task_id("batch"))["status"] == "interrupted"
    assert tasks.get_task(other["id"])["status"] == "running"
    active = tasks.start_run("three", "next turn", session_id="batch")
    assert open_channel("batch") is ctx
    assert tasks.get_task(active["id"])["status"] == "running"


def test_cli_switch_skips_owned_session_then_repairs_and_releases_it(tmp_path, monkeypatch):
    from agent.cli import main, sessions
    tasks, path = crash(tmp_path)
    tasks.recover_interrupted()  # Classic CLI already does this at startup.
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path)
    monkeypatch.setenv("SANDBOX_WORKDIR", str(tmp_path))
    script = ("from agent.ui.session_ownership import claim_session; import sys; "
              "owner = claim_session(sys.argv[1]); print('locked', flush=True); sys.stdin.read()")

    def switch():
        agent = ReActAgent("test", Model(), ToolRegistry(), task_store=tasks)
        agent.context.set_session(str(tmp_path / "another.json"))
        asyncio.run(main.handle_slash("/session batch", agent))
        assert Path(agent.context.session_path) == path
        return agent

    store = SessionStore(path)
    files = [store.jsonl_path, store.snapshot_path, store.header_path]
    before = {p: p.read_bytes() for p in files if p.exists()}
    with subprocess.Popen([sys.executable, "-c", script, str(path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline().strip() == "locked"
            assert len(switch().context.messages) == 3
            assert all(p.read_bytes() == data for p, data in before.items())
        finally:
            process.communicate(timeout=10)
    assert process.returncode == 0
    agent = switch()
    assert len(agent.context.messages) == 8
    subprocess.run([sys.executable, "-c", script, str(path)], input=b"", timeout=10, check=True)


async def _later_batch(root, between):
    import base64
    from types import SimpleNamespace

    class TwoBatches(Model):
        async def chat_limited(self, *args, **kwargs):
            return {"content": "## Active Task\nKeep the delivery schedule.\n\n## Completed Actions\n- Read the plan."}

        async def chat_stream(self, messages, tools, **kwargs):
            self.seen.append(messages)
            n = len(self.seen)
            assert n <= 2
            if n == 2:
                (root / "prefix").write_text(json.dumps(ctx.messages))
            calls = [{"id": f"call-{i}", "name": "notify", "arguments": json.dumps({"item": i})}
                     for i in ([1] if n == 1 else [2, 3])]
            yield {"type": "tool_calls", "calls": calls, "content": "", "usage": None}

    async def notify(item):
        if item == 3:
            os._exit(72)
        if item == 1 and between == "image":
            path = root / "plan.png"
            path.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            ))
            return json.dumps({"type": "image_attachment", "image_paths": [str(path)]})
        return f"delivered {item}"

    store = TaskStore(root / "tasks.db")
    task = store.start_run("two", USER, session_id="batch")
    registry = ToolRegistry(artifact_dir=root / "results")
    registry.register(ToolDef("notify", "deliver", {
        "type": "object", "properties": {"item": {"type": "integer"}}, "required": ["item"],
    }, notify, risk="write", cache_results=False))
    model = TwoBatches()
    agent = ReActAgent("test", model, registry, task_store=store)
    ctx = agent.context
    ctx.set_session(str(root / "batch.json"))
    for n in range(3):
        ctx.add_user(f"question {n}")
        ctx.add_assistant(f"answer {n}")
    ctx.save()
    save = ctx.save_async

    async def tracked_save(*args, **kwargs):
        await save(*args, **kwargs)
        with (root / "saves").open("a") as f:
            print(ctx.messages[-1]["role"], file=f)

    ctx.save_async = tracked_save
    if between == "background":
        agent.background_notices = lambda scope: [("build finished", "build")] if len(model.seen) == 1 else []
    elif between == "delegate":
        agent.delegate_mailbox = SimpleNamespace(
            drain=lambda task_id: ["worker report"] if len(model.seen) == 1 else [],
            has_running=lambda task_id: False,
        )
    elif between == "compaction":
        compress = ctx.compress_if_needed

        async def compact_after_first(*args, **kwargs):
            if len(model.seen) == 1 and ctx.messages[-1].get("tool_call_id") == "call-1":
                kwargs["force"] = True
            return await compress(*args, **kwargs)

        ctx.compress_if_needed = compact_after_first
    msg = Msg(content=[ContentBlock.text(USER)], metadata={"task_id": task["id"]})
    events = [e async for e in agent.reply_stream(msg)]
    raise AssertionError([e.get("message", e["type"]) for e in events])


@pytest.mark.parametrize("between", ["plain", "background", "delegate", "image", "compaction"])
def test_second_batch_follows_the_exact_prefix_seen_before_dispatch(tmp_path, between):
    tasks, path = crash(tmp_path, "later-" + between)
    prefix = json.loads((tmp_path / "prefix").read_text())
    if between == "compaction":
        assert any("Keep the delivery schedule" in str(m["content"]) for m in prefix)
    elif between == "plain":
        assert (tmp_path / "saves").read_text().splitlines() == ["user", "tool"]
    else:
        provenance, text = {"image": ("tool_image", "plan.png"), "delegate": ("delegate", "worker report"),
                            "background": ("background_run", "build finished")}[between]
        assert prefix[-1]["provenance"] == provenance and text in str(prefix[-1]["content"])
    messages = reopen(path, tasks).messages
    assert messages[:-3] == prefix
    assert [c["id"] for c in messages[-3]["tool_calls"]] == ["call-2", "call-3"]
    assert [r["tool_call_id"] for r in messages[-2:]] == ["call-2", "call-3"]
    assert "delivered 2" in messages[-2]["content"]
    assert "[ToolOutcomeUnknown]" in messages[-1]["content"]
    assert read(path).messages == messages


if __name__ == "__main__":
    root, phase = Path(sys.argv[1]), sys.argv[2]
    asyncio.run(_later_batch(root, phase[6:]) if phase.startswith("later-") else _child(root, phase))


@pytest.mark.parametrize(("retry_id", "legacy"), [("first", False), ("second", False), ("first", True)])
def test_recovery_matches_the_attempt_that_actually_started_after_reapproval(tmp_path, retry_id, legacy):
    from agent.runtime.skill_feedback import task_feedback
    from agent.runtime.skill_provenance import skill_scope
    from agent.runtime.skills import SkillStore

    path = tmp_path / "retry.json"
    ctx = read(path)
    tasks = TaskStore(tmp_path / "tasks.db")
    skills = SkillStore(tmp_path / "skills")
    task_id = tasks.start_run("one", USER, session_id=ctx.session_scope)["id"]
    args = {"item": 1}
    tasks.start_step(task_id, "ask", "llm", input_value={"skill_scope": skill_scope(skills.root, tmp_path)})
    claim = tasks.claim_tool(task_id, "notify", args, "write", invocation_id="first", model_call_id="first")
    cancelled = {"cancelled": True, "name": "notify", "not_executed": True}
    tasks.finish_step(claim.step_id, status="not_started", output=cancelled)
    tasks.finish_run(task_id, "cancelled", "cancelled during approval")
    tasks.prepare_resume(task_id)
    ctx.add_user("resume")
    ctx.save()
    second = tasks.start_step(task_id, "ask-again", "llm")
    tasks.finish_step(second["id"])
    assistant = {"role": "assistant", "content": "", "tool_calls": [
        {"id": key, "type": "function", "function": {"name": "notify", "arguments": json.dumps(args)}}
        for key in (retry_id, "never-dispatched")
    ]}
    tasks.checkpoint(task_id, {"phase": "after_llm", "assistant": assistant, "saved_prefix": ctx.saved_prefix()})
    retry = tasks.claim_tool(task_id, "notify", args, "write", invocation_id=retry_id, model_call_id=retry_id)
    assert retry.action == "execute"
    if legacy:
        # Previous versions left the cancelled attempt's receipt on the running step.
        with sqlite3.connect(tasks.path) as db:
            db.execute("UPDATE steps SET output_json=? WHERE id=?", (json.dumps(cancelled), retry.step_id))
    else:
        assert next(s for s in tasks.get_task(task_id)["steps"] if s["id"] == retry.step_id)["output"] is None
    (tmp_path / "attempts").write_text("delivered once")
    # Simulate process death without a completion receipt, including when this
    # attempt reused the earlier durable step.
    simulate_backend_exit(tasks.path)
    restored = reopen(path, TaskStore(tasks.path))
    assert [m["tool_call_id"] for m in restored.messages[-2:]] == [retry_id, "never-dispatched"]
    assert "[ToolOutcomeUnknown]" in restored.messages[-2]["content"]
    assert "[ToolNotStarted]" in restored.messages[-1]["content"]
    assert reopen(path, tasks).messages == restored.messages
    feedback = task_feedback(tasks, skills, task_id, tmp_path)
    assert [(s["step_id"], s["outcome"]) for s in feedback["steps"]] == [
        (claim.step_id, "not_started"), (retry.step_id, "unknown"),
    ]
    assert tasks.claim_tool(task_id, "notify", args, "write", invocation_id=retry_id).action == "uncertain"
    assert (tmp_path / "attempts").read_text() == "delivered once"
