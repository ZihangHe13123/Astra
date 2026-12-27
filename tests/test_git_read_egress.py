"""What the read-only Git tools return counts as private text on the plain Local backend, as it does under Native."""

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from agent.runtime.react import ReActAgent
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.git import register_git_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry, approval_conversation_scope
from test_auto_review import VALID_OUTPUT, _call
from test_auto_trial import _assert_no_card_denied, _no_card_outcome, _trial

MARK = "synthetic-git-text-7f3a91c2d8e64b05"
READS = {"git_diff": {"target": "HEAD~1"}, **{name: {"path": "."} for name in ("git_log", "git_show", "git_status", "git_branch")}}


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
                   cwd=root, check=True, capture_output=True)


def repository(root):
    """The marker is in the last commit's message and change, a branch name and an untracked file name."""
    root.mkdir(exist_ok=True)
    git(root, "init", "-q")
    (root / "notes.txt").write_text("first\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first")
    (root / "notes.txt").write_text(f"first\n{MARK}\n")
    git(root, "commit", "-qam", f"record {MARK}")
    git(root, "branch", MARK)
    (root / f"{MARK}.txt").touch()
    return root


def web(name, id, text):
    return (_call("search_web", id=id, query=text) if name == "search_web"
            else _call("web_extract", id=id, urls=[f"https://example.invalid/{text}"]))


@pytest.mark.parametrize("read", READS)
def test_text_a_git_tool_returned_never_reaches_the_web(tmp_path, read):
    calls = [_call(read, id="read", **READS[read]), web("search_web", "search", MARK), web("web_extract", "extract", MARK)]
    with _trial(tmp_path, no_card=True, policy="permissive", mock_web=True, calls=calls) as run:
        repository(run.project)
        run.start()
        assert not run.result("read")["code"]
        for call_id in ("search", "extract"):
            _assert_no_card_denied(run, _no_card_outcome(run, call_id), "private_egress")
        assert run.executions() == ["read"] and not run.server.posts


def test_an_unrelated_search_after_a_git_read_is_reviewed_until_the_person_speaks(tmp_path):
    turns = {"look": [_call("git_log", id="read", path="."), web("search_web", "after", "weather tomorrow")],
             "next": [web("search_web", "later", MARK)]}
    with _trial(tmp_path, no_card=True, policy="permissive", mock_web=True, turns=turns, output=VALID_OUTPUT) as run:
        repository(run.project)
        run.start("look")
        assert not run.result("after")["code"]
        assert run.posted_call_ids() == {"after"}
        run.wait(lambda event: event.get("type") == "done")
        run.start("next")
        assert not run.result("later")["code"]
        assert run.posted_call_ids() == {"after"} and run.executions() == ["read", "after", "later"]


def test_manual_approval_does_not_change(tmp_path):
    calls = [_call("git_log", id="read", path="."), web("search_web", "search", MARK)]
    with _trial(tmp_path, tier="manual", policy="permissive", mock_web=True, calls=calls) as run:
        repository(run.project)
        run.start()
        assert not run.result("search")["code"]
        assert not run.card_ids() and not run.server.posts


def test_a_subagents_git_read_protects_the_conversation_that_started_it(tmp_path):
    repository(tmp_path / "delegate-work")
    calls = [{**_call("git_diff", id="read", target="HEAD~1"), "delegated": True},
             {**web("search_web", "worker-search", MARK), "delegated": True}, web("web_extract", "extract", MARK)]
    with _trial(tmp_path, no_card=True, policy="permissive", mock_web=True, calls=calls) as run:
        run.start()
        assert not run.result("read")["code"]
        for call_id in ("worker-search", "extract"):
            _assert_no_card_denied(run, _no_card_outcome(run, call_id), "private_egress")
        assert run.executions() == ["read"] and not run.server.posts


@pytest.mark.parametrize("read", ["git_diff", "git_log", "git_show"])
def test_a_reused_git_result_is_private_again_after_the_person_speaks(tmp_path, monkeypatch, read):
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    root = repository(tmp_path / "project")
    registry, sent = ToolRegistry(), []
    registry.approval_tier = "auto"
    register_git_tools(registry, workdir=str(root))
    registry.register(ToolDef("search_web", "Fixture", {"type": "object"}, lambda query: sent.append(query), risk="network"))
    agent = ReActAgent("fixture", SimpleNamespace(config=SimpleNamespace(model="fake", capabilities=frozenset())),
                       registry, system_prompt="fixture", task_store=TaskStore(tmp_path / "tasks.db"))
    agent.context.set_session(str(tmp_path / "session.json"))
    scope = (agent.context.session_path, agent.context.branch_id)

    async def scenario():
        task = agent.task_store.start_run("run", "fixture", session_id="fixture", model="fake")["id"]
        token = approval_conversation_scope.set(scope)
        try:
            call = {"id": "one", "name": read, "arguments": json.dumps(READS[read])}
            assert MARK in (await agent._execute_tool_call(call, task))["output"]
            registry.clear_private_reads(scope)  # what the person's next message does
            again = await agent._execute_tool_call({**call, "id": "two"}, task)
            assert again["cached"] and MARK in again["output"]
            return await registry.execute("search_web", {"query": MARK})
        finally:
            approval_conversation_scope.reset(token)

    assert asyncio.run(scenario())["error"] and not sent
