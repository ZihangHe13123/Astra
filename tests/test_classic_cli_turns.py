"""The text CLI's record of a turn: the agent `astra --cli` builds, its own loop, a loopback model."""

import asyncio
import builtins

import pytest

from agent.cli import main as cli
from agent.cli import sessions
from agent.runtime.llm import LLMConfig
from agent.runtime.task_store import TaskStore
from test_persistent_jobs_worker import provider as provider_fixture

# A loopback model whose responses a test sets.
provider = provider_fixture


@pytest.mark.parametrize("blank_answers,recorded", [(1, "completed"), (2, "failed")])
def test_a_turn_fails_on_the_error_that_ends_it_and_not_on_being_asked_again(
        tmp_path, monkeypatch, provider, capsys, blank_answers, recorded):
    """A response that says nothing is discarded and the model is asked once more. The loop took the
    notice of that for a failed turn, whatever the model then answered."""
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")
    for name, value in {
        "AGENT_SETTINGS_PATH": tmp_path / "settings.json",
        "AGENT_SESSION_DIR": tmp_path / "sessions",
        "AGENT_TASK_DB": tmp_path / "tasks.db",
        "AGENT_MEMORY_PATH": tmp_path / "memory.db",
        "AGENT_LEARNING_PATH": tmp_path / "learning.db",
        "AGENT_SKILLS_PATH": tmp_path / "skills",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("SANDBOX_DOCKER", "false")
    monkeypatch.setattr(cli, "find_chrome", lambda: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *_args: None)

    class NoServers:
        async def close(self):
            pass

    async def no_servers(*_args, **_kwargs):
        return NoServers()

    monkeypatch.setattr(cli, "initialize_mcp_tools", no_servers)
    typed = iter(["Any news?"])

    def at_the_prompt(_prompt=""):
        # One message, then the terminal closes.
        try:
            return next(typed)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr(builtins, "input", at_the_prompt)
    provider.blank_answers, provider.reply = blank_answers, "Nothing new today."
    config = LLMConfig(model="cli-fixture", api_key="local", base_url=f"http://127.0.0.1:{provider.server_port}/v1",
                       context_limit=8192, max_tokens=512, max_retries=0)

    asyncio.run(cli._async_init(config, 1, str(tmp_path)))

    [turn] = TaskStore(tmp_path / "tasks.db").list_tasks()
    assert turn["status"] == recorded
    # The response that said nothing and the one asked for after it; a failed turn is not asked a third time.
    asked = [request for request in provider.requests if request["body"].get("stream")]
    assert len(asked) == 2
    assert ("Nothing new today." in capsys.readouterr().out) is (recorded == "completed")


@pytest.mark.parametrize("setting,expected", [("auto", "local"), ("true", "docker")])
def test_classic_selection_is_settled_before_the_prompt(tmp_path, monkeypatch, provider, setting, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import sys

    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")
    for name, filename in {
        "AGENT_SESSION_DIR": "sessions", "AGENT_SETTINGS_PATH": "settings.json",
        "AGENT_TASK_DB": "tasks.db", "AGENT_MEMORY_PATH": "memory.db", "AGENT_SKILLS_PATH": "skills",
    }.items():
        monkeypatch.setenv(name, str(tmp_path / filename))
    monkeypatch.setenv("SANDBOX_DOCKER", setting)
    probe = AsyncMock(return_value=False)
    monkeypatch.setattr("agent.sandbox.router._docker_available", probe)
    monkeypatch.setattr(cli, "find_chrome", lambda: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *_: None)
    monkeypatch.setattr(cli, "initialize_mcp_tools", AsyncMock(return_value=SimpleNamespace(close=AsyncMock())))

    async def prompt(bus, agent):
        assert agent._sandbox.mode == expected
        assert probe.await_count == (0 if setting == "auto" and sys.platform == "win32" else 1)

    monkeypatch.setattr(cli, "cli_loop", prompt)
    config = LLMConfig(model="cli-fixture", api_key="local", base_url=f"http://127.0.0.1:{provider.server_port}/v1")
    asyncio.run(cli._async_init(config, 1, str(tmp_path)))


def _create_conversation(path):
    from agent.runtime.context import AgentContext

    ctx = AgentContext()
    ctx.set_session(str(path))
    ctx.add_user("first")
    ctx.add_assistant("first answer")
    ctx.save()
    ctx.record_session_end("shutdown")


def _desktop_writer(path, pipe):
    from agent.runtime.context import AgentContext

    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(path))
    assert ctx.load()
    pipe.send("ready")
    assert pipe.poll(30) and pipe.recv() == "write"
    ctx.add_user("desktop request")
    ctx.add_assistant("desktop answer")
    ctx.save()
    pipe.send("saved")
    assert pipe.poll(30) and pipe.recv() == "close"


def test_busy_cli_startup_preserves_desktop_edits_and_saves_a_conflict(tmp_path, monkeypatch):
    import json
    import multiprocessing
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from agent.runtime.session_store import SessionStore, SessionWriteConflict

    path = tmp_path / "sessions" / "shared.json"
    monkeypatch.setattr(sessions, "SESSION_DIR", path.parent)
    for key, value in {
        "ASTRA_HOME": tmp_path / "state", "ASTRA_ENV_FILE": tmp_path / "missing",
        "SANDBOX_WORKDIR": tmp_path, "SANDBOX_DOCKER": "false", "AGENT_SESSION": path.stem,
        "AGENT_SESSION_DIR": path.parent, "AGENT_TASK_DB": tmp_path / "tasks.db",
        "AGENT_SETTINGS_PATH": tmp_path / "settings.json", "AGENT_MEMORY_PATH": tmp_path / "memory.db",
        "AGENT_SKILLS_PATH": tmp_path / "skills", "AGENT_LEARNING_PATH": tmp_path / "learning.db",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr(cli, "find_chrome", lambda: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *_: None)
    monkeypatch.setattr(cli, "initialize_mcp_tools", AsyncMock(return_value=SimpleNamespace(close=AsyncMock())))

    # Only the CLI runs in this process. A shared process would share SessionJournal.seen.
    spawn = multiprocessing.get_context("spawn")
    creator = spawn.Process(target=_create_conversation, args=(path,))
    creator.start()
    creator.join(20)
    assert creator.exitcode == 0
    pipe, desktop = spawn.Pipe()
    owner = spawn.Process(target=_desktop_writer, args=(path, desktop))
    owner.start()
    try:
        assert pipe.poll(20) and pipe.recv() == "ready"
        store = SessionStore(path)
        before = {p: p.read_bytes() for p in (store.jsonl_path, store.header_path, store.snapshot_path)}

        async def prompt(bus, agent):
            assert agent.context.messages[-1]["content"] == "first answer"
            assert {p: p.read_bytes() for p in before} == before
            pipe.send("write")
            assert pipe.poll(20) and pipe.recv() == "saved"
            agent.context.add_user("command line request")
            # _async_init saves on leaving the prompt.

        monkeypatch.setattr(cli, "cli_loop", prompt)
        config = LLMConfig(model="fixture", api_key="local", base_url="http://127.0.0.1:1/v1")
        with pytest.raises(SessionWriteConflict) as conflict:
            asyncio.run(cli._async_init(config, 1, str(tmp_path)))
        assert [m["content"] for m in store.load(readonly=True)["messages"]] == [
            "first", "first answer", "desktop request", "desktop answer",
        ]
        saved = conflict.value.path
        assert saved.parent == path.parent / ".conflicts"
        assert [m["content"] for m in json.loads(saved.read_text(encoding="utf-8"))["messages"]] == [
            "first", "first answer", "command line request",
        ]
    finally:
        pipe.send("close")
        owner.join(20)
        if owner.is_alive():
            owner.terminate()
            owner.join(10)
        pipe.close()
        desktop.close()
    assert owner.exitcode == 0


def test_cli_resume_only_accepts_the_active_conversation_version(tmp_path):
    from types import SimpleNamespace
    from agent.runtime.context import AgentContext
    from agent.runtime.conversation_branches import ConversationBranches

    path = tmp_path / "versioned.json"
    _create_conversation(path)
    tasks = TaskStore(tmp_path / "tasks.db")
    main = tasks.start_run("original", "original", session_id=path.stem)
    branches = ConversationBranches(path)
    source = branches.rewind_page("main")["prompts"][0]["source_ref"]
    branch, rev = branches.create_prompt_fork(source, branch_id="main", expected_revision=0)
    branches.select_head(branch, branch_id="main", expected_revision=rev)
    ctx = AgentContext()
    ctx.set_session(str(path))
    assert ctx.load() and ctx.branch_id == branch
    current = tasks.start_run("second", "second", session_id=ctx.session_scope)
    tasks.recover_interrupted()
    agent = SimpleNamespace(context=ctx, task_store=tasks)
    resumed = asyncio.run(cli.handle_slash(f"/resume {current['id']}", agent))
    rejected = asyncio.run(cli.handle_slash(f"/resume {main['id']}", agent))
    assert resumed and resumed.metadata["task_id"] == current["id"]
    assert rejected is None
    assert tasks.get_task(main["id"])["status"] == "interrupted"
    assert tasks.get_task(current["id"])["status"] == "running"


@pytest.mark.parametrize("keys,expected", [("once\r", "once"), ("onx\bce\n", "once"), ("on\x03", ""), ("on\x1a", "")])
def test_classic_windows_approval_keys(monkeypatch, capsys, keys, expected):
    import sys
    from types import SimpleNamespace

    stream = iter(keys)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(kbhit=lambda: True, getwch=lambda: next(stream)))
    monkeypatch.setattr(cli, "os", SimpleNamespace(name="nt"))
    assert asyncio.run(asyncio.wait_for(cli._read_approval_line(), 1)) == expected
    if "\b" in keys:
        assert "\b \b" in capsys.readouterr().out
