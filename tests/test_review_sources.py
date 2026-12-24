"""Verify what an actual review receiver sees and which subsequent calls can execute."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import subprocess

import pytest

from agent.runtime import auto_review, review_consent
from agent.runtime.context import AgentContext
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry, approval_conversation_scope
from test_auto_review import _call, _grant_reviewer, _poll
from test_auto_trial import _trial
from test_review_providers import ROUTES, control, initialized_reviewer, message, receiver_server
from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply


def packet_evidence(packet):
    if "contents" in packet:
        return json.loads(packet["contents"][0]["parts"][0]["text"])
    return json.loads(packet["messages"][-1]["content"])


@pytest.mark.parametrize("purpose", ["auto", "shadow"])
@pytest.mark.parametrize("scope", ["none", "tiered"])
@pytest.mark.parametrize("route", [ROUTES[0], ROUTES[1], ROUTES[-1]], ids=["anthropic", "deepseek", "gemini"])
def test_actual_receiver_gets_only_consented_host_facts(tmp_path, route, purpose, scope):
    provider, model, protocol, _ = route
    sequence = [
        _call("read_file", id="copy", path="saved-page.txt"),
        {"tool": "external_fixture", "id": "external", "args": {}},
        _call("stat_file", id="stat", path="saved-page.txt"),
        _call(text="continue"),
    ]
    with _trial(tmp_path, calls=sequence, policy="permissive", review_history=True, consent=False,
                tier="manual" if purpose == "shadow" else "auto", shadow=purpose == "shadow",
                model=f"{provider}::{model}", receiver=provider, review_message=message(protocol)) as run:
        marker = "EXTERNAL_UNTRUSTED_FIXTURE_872692"
        (run.project / "saved-page.txt").write_text("Copied external response: " + marker)
        assert not control(run, "/approval review returns " + scope)["error"]
        _grant_reviewer(run.proc, run.wait, purpose)
        run.start("Inspect this workspace")
        _poll(lambda: bool(run.server.posts))
        assert len(run.server.posts) == 1
        _, packet, _ = run.server.posts[0]
        evidence = packet_evidence(packet)
        fragments = evidence["tool_returns"]
        if scope == "tiered":
            assert [item["text"] for item in fragments] == [
                "stat_file: workspace file inspected", "read_file: workspace file read",
            ]
            assert fragments[0]["step"] > fragments[1]["step"]
            assert evidence["host_facts"]["omitted_tool_returns"] == 1
        else:
            assert fragments == [] and "omitted_tool_returns" not in evidence["host_facts"]
        assert marker not in json.dumps(packet) and "saved-page.txt" not in json.dumps(packet)
        if purpose == "shadow":
            run.vote(run.card(), "deny")
        run.result()
        assert run.executions() == ["copy", "external", "stat"] + (["candidate"] if purpose == "auto" else [])
        row, = run.completed()
        assert marker not in json.dumps(dict(row)) and "saved-page.txt" not in row["snippet_metadata"]
        metadata = json.loads(row["snippet_metadata"])
        assert [entry["level"] for entry in metadata] == (["L1", "L1", "L2"] if scope == "tiered" else [])


def file_agent(root, monkeypatch, *, deferred=False):
    monkeypatch.setenv("ASTRA_HOME", str(root.parent / "state"))
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "deferred" if deferred else "full")
    root.mkdir(exist_ok=True)
    registry = ToolRegistry()
    register_file_tools(registry, str(root))
    if deferred:
        registry.register(ToolDef('browser_open', 'Test external tool', {'type': 'object'}, lambda: 'page'))
    llm = ScriptedLLM([])
    agent = agent_with(registry, llm)
    agent.context.set_session(str(root.parent / "sessions" / "project.json"))
    agent.context.workspace = str(root)
    return agent


def execute(agent, identity, name="read_file", **arguments):
    tc = {"id": identity, "name": name, "arguments": json.dumps(arguments)}
    agent.context.add_assistant("", [{"id": identity, "type": "function",
                                     "function": {"name": name, "arguments": tc["arguments"]}}])
    event = asyncio.run(agent._execute_tool_call(tc))
    agent._record_tool_result(tc, event, frozenset(), None)
    return event


def test_recent_window_restores_duplicates_and_real_dispatch(tmp_path, monkeypatch):
    root = tmp_path / "project"
    agent = file_agent(root, monkeypatch)
    context = agent.context
    (root / "local").write_text("LOCALLY_RESTATED_EXTERNAL_BODY")
    for i in range(18):
        assert not execute(agent, f"file-{i}", path="local")["error"]
    index = context._review_returns
    facts, omitted = index.project(context.messages, root)
    assert [s for s, _ in facts] == [36, 34, 32, 30] and omitted == 0
    # A repeated ID invalidates both returns even with a real second dispatch.
    execute(agent, "file-17", path="local")
    facts, omitted = index.project(context.messages, root)
    assert [s for s, _ in facts] == [34, 32, 30, 28] and omitted == 2
    # Copying return contents and IDs into a replacement transcript confers no host witness.
    copy = json.loads(json.dumps(context.messages))
    assert index.project(copy, root) == ([], 16)
    assert index.project(context.messages, tmp_path) == ([], 16)
    context.save()
    restored = AgentContext()
    restored.set_session(context.session_path)
    assert restored.load()
    assert restored._review_returns.project(restored.messages, root) == ([], 16)
    assert all("_review_source" not in m and "tiered" not in m for m in restored.messages)
    for i in range(15):
        context.add_tool(f"unknown-{i}", "RESTORED_PRIVATE_BODY")
    # The immediate prior return was ambiguous. Never backfill from beyond 16 returns.
    assert index.project(context.messages, root) == ([], 16)


def test_call_tool_attests_actual_target_and_mixed_program_stdout_is_omitted(tmp_path, monkeypatch):
    root = tmp_path / "project"
    agent = file_agent(root, monkeypatch, deferred=True)
    (root / "notes").write_text("MIXED_PRIVATE_OUTPUT_TEST")
    agent.llm = ScriptedLLM([calls(("dispatch", "call_tool", {"name": "read_file", "arguments": {"path": "notes"}}))])
    reply(agent)
    facts, _ = agent.context._review_returns.project(agent.context.messages, root)
    assert [fact.tool for _, fact in facts] == ["read_file"]
    assert any(m.get("role") == "assistant" and any(t["function"]["name"] == "call_tool"
               for t in m.get("tool_calls", [])) for m in agent.context.messages)
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    from agent.runtime.code_mode import register_run_code_tool
    from agent.sandbox.local import LocalSandbox
    agent._sandbox = LocalSandbox(workdir=str(root))
    register_run_code_tool(agent.tools, lambda: agent)
    async def once(_):
        return "once"
    agent.tools.set_approval_handler(once)
    event = execute(agent, "program", "run_code", code="print(await tools.read_file(path='notes'))",
                    description="Read a local fixture")
    assert not event["error"] and "MIXED_PRIVATE_OUTPUT_TEST" in event["tool_output"]
    facts, omitted = agent.context._review_returns.project(agent.context.messages, root)
    assert [fact.tool for _, fact in facts] == ["read_file"] and omitted == 1


def test_grant_scope_round_trip_revokes_an_unsent_and_a_late_review(tmp_path):
    async def scenario():
        with receiver_server() as server:
            server.release.clear()
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, _ = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                path = reviewer.settings_path
                def scope(value):
                    review_consent.set_return_scope(path, value)
                    code = review_consent.describe(path, reviewer.resolve_route, "auto").split()[-1]
                    review_consent.allow(path, reviewer.resolve_route, "auto", code)
                def prepare():
                    return reviewer.prepare({"tool_name": "fixture", "risk": "write"}, None, arguments={"value": 3},
                                            candidate_arguments=None, state_dir=tmp_path, auto_generation=1)
                scope("tiered")
                old = prepare()
                task = asyncio.create_task(reviewer.evaluate_trial(old, lambda: True))
                await asyncio.to_thread(_poll, lambda: len(server.posts) == 1)
                scope("none")
                scope("tiered")
                unsent = await reviewer.evaluate_trial(old, lambda: True)
                assert unsent["skip_reason"] == "permission_revoked" and len(server.posts) == 1
                server.release.set()
                late = await task
                assert late["skip_reason"] == "permission_revoked" and "model_decision" not in late
                assert (await reviewer.evaluate_trial(prepare(), lambda: True))["final_verdict"] == "allow"
                assert len(server.posts) == 2
    asyncio.run(scenario())
def test_worker_uses_its_own_message_objects_and_workspace(tmp_path, monkeypatch):
    from dataclasses import replace
    from agent.runtime.review_sources import current_context
    from test_delegate_conversation_resume import Harness, RecordingLLM

    root = tmp_path / "worktree"
    root.mkdir()
    (root / "technical.txt").write_text("WORKER_LOCAL_COPY_OF_MAIL_555")
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    registry = ToolRegistry()
    register_file_tools(registry, str(root))
    stat = registry._tools.pop("stat_file")
    registry.register(replace(stat, approval="always"))
    calls = [{"content": "", "tool_calls": [
        {"id": name, "name": name, "arguments": json.dumps({"path": "technical.txt"})},
    ]} for name in ("read_file", "stat_file")]
    harness = Harness(tmp_path, monkeypatch, RecordingLLM(calls), registry=registry)
    registry.approval_tier = "manual"
    observed = []

    def capture(request, *args):
        if request["tool_name"] == "stat_file":
            ctx = current_context()
            assert ctx is not None
            selected, _ = ctx._review_returns.project(ctx.messages, Path(ctx.workspace))
            observed.append((request["_review_workspace"], ctx.workspace, [f.text() for _, f in selected]))

    async def once(_):
        return "once"
    registry.approval_snapshot_builder = capture
    registry.set_approval_handler(once)
    async def run():
        scope = approval_conversation_scope.set((str(tmp_path / "parent.json"), "parent-branch"))
        try:
            result = await harness.call("delegate_task", goal="Inspect the local fixture", timeout=30)
            assert result["worker_status"] == "completed"
        finally:
            approval_conversation_scope.reset(scope)
    asyncio.run(run())
    assert observed == [(root, str(root), ["read_file: workspace file read"])]


def test_formal_rule_and_worker_network_share_private_bytes(tmp_path):
    private = "WORKER_ONLY_489106eb7a65c9752cc6ed12"
    root = tmp_path / "delegate-work"
    root.mkdir()
    (root / "tracked").write_text(private)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "tracked"], check=True)
    url = "http://127.0.0.1:9/" + private
    calls = [{**_call("read_file", id="worker-read", path="tracked"), "delegated": True},
             _call("fetch_url", id="parent-network", url=url)]
    with _trial(tmp_path, calls=calls, read_approval=True, no_card=True) as run:
        run.start()
        assert not run.result("worker-read")["error"]
        assert run.result("parent-network")["code"] == "auto_review_denied"
        assert run.executions() == ["worker-read"] and not run.server.posts
        rows = {row["tool"]: row for row in run.completed(2)}
        assert rows["read_file"]["rule_verdict"] == "direct_allow"
        assert rows["fetch_url"]["card_reason"] == "private_egress"


@pytest.mark.parametrize("clear", [False, True])
def test_native_background_notice_and_branches_use_the_original_read_turn(tmp_path, monkeypatch, clear):
    import sys
    from agent.runtime.background_completion import BackgroundCompletions
    from agent.runtime.tools.code import register_code_tools
    from agent.sandbox.native import NativeSandbox

    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt")
    root = tmp_path / "project"
    root.mkdir()
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    marker = "NATIVE_BACKGROUND_FILE_287388832843712005"
    (root / "data.txt").write_text(marker)
    registry = ToolRegistry()
    registry.approval_tier = "auto"
    native = NativeSandbox(workdir=str(root), control=control_dir)
    processes = register_code_tools(registry, native)
    executed, cards, snapshots = [], [], []
    registry.register(ToolDef("send_fixture", "Record a network dispatch", {"type": "object"},
                              lambda text: executed.append(text) or "done", risk="network"))
    async def answer(card):
        cards.append(card["tool_name"])
        return "deny"
    registry.set_approval_handler(answer)
    registry.approval_snapshot_builder = lambda req, *_: snapshots.append(req["_private_egress"])
    async def run():
        session = str(tmp_path / "session.json")
        owner = (session, "branch-a")
        token = approval_conversation_scope.set(owner)
        try:
            started = await registry.execute("execute_shell", {"command": "cat data.txt", "background": True})
            assert not started["error"] and cards == []
            pid = started["execution"]["process_id"]
            notices = BackgroundCompletions(processes)
            notices.watch(pid, "worker")
            if clear:
                registry.clear_private_reads(owner)
            proc = processes.get(pid)
            assert await processes.wait(proc, 12000)
            (notice, _), = notices.drain("worker")
            assert marker in notice
            other = approval_conversation_scope.set((session, "branch-b"))
            try:
                assert not (await registry.execute("send_fixture", {"text": marker}))["error"]
            finally:
                approval_conversation_scope.reset(other)
            result = await registry.execute("send_fixture", {"text": marker})
            assert bool(result["error"]) is not clear
            assert executed == [marker] * (2 if clear else 1)
            assert snapshots == ([] if clear else [True])
            # Reading the actual page again explicitly is a new read on this branch.
            read = await registry.execute("process_read", {"process_id": pid})
            assert marker in read["output"]
            assert (await registry.execute("send_fixture", {"text": marker}))["code"] == "approval_denied"
        finally:
            approval_conversation_scope.reset(token)
    asyncio.run(run())


@pytest.mark.parametrize("tool,args", [
    ("execute_shell", {"command": "cat log", "foreground_yield_ms": 0}),
    ("read_file", {"path": "log"}),
    ("str_replace_editor", {"command": "view", "path": "log"}),
])
def test_actual_native_file_read_then_network_and_new_human_turn(tmp_path, tool, args):
    import sys
    from test_auto_review import _send
    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt")
    marker = "NATIVE_FOREGROUND_FIXTURE_a23c7b4d576887facb05"
    send = _call("fetch_url", id="after", url="http://127.0.0.1:9/" + marker)
    turns = {"inspect": [_call(tool, id="read", **args), send],
             "new message": [{**send, "id": "new"}]}
    with _trial(tmp_path, turns=turns, policy="permissive", no_card=True, review_history=True) as run:
        (run.project / "log").write_text(marker)
        _send(run.proc, type="command", cmd="/sandbox native")
        _poll(lambda: json.loads(run.settings.read_text()).get("sandbox_mode") == "native")
        run.start("inspect")
        assert not run.result("read")["error"]
        assert run.result("after")["code"] == "auto_review_denied"
        row, = run.completed()
        assert row["card_reason"] == "private_egress" and not run.server.posts and not run.card_ids()
        run.wait(lambda e: e.get("type") == "done")
        run.start("new message")
        assert not run.result("new")["error"]
        assert run.executions() == ["read", "new"] and not run.server.posts
def test_real_test_failure_contributes_exit_status_only(tmp_path, monkeypatch):
    from agent.runtime.tools.code import register_code_tools
    from agent.sandbox.local import LocalSandbox
    root = tmp_path / "project"
    agent = file_agent(root, monkeypatch)
    marker = "COPIED_EMAIL_IN_TEST_STDERR_b6f91d0482"
    (root / "test_marker.py").write_text(
        "import unittest\nclass Fixture(unittest.TestCase):\n    def test_input(self):\n"
        + f"        self.fail({marker!r})\n"
    )
    sandbox = LocalSandbox(workdir=str(root))
    agent._sandbox = sandbox
    register_code_tools(agent.tools, sandbox)
    async def once(_):
        return "once"
    agent.tools.set_approval_handler(once)
    event = execute(agent, "test-run", "execute_shell", command="python3 -m unittest -q", foreground_yield_ms=0)
    assert marker in event["tool_output"] and event["execution"]["exit_code"] == 1
    async def send():
        with receiver_server() as server:
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, _ = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                review_consent.set_return_scope(reviewer.settings_path, "tiered")
                token = review_consent.describe(reviewer.settings_path, reviewer.resolve_route, "auto").split()[-1]
                review_consent.allow(reviewer.settings_path, reviewer.resolve_route, "auto", token)
                prepared = reviewer.prepare({"tool_name": "fixture", "risk": "write"}, agent.context, arguments={},
                                            candidate_arguments=None, state_dir=tmp_path, auto_generation=1)
                assert prepared is not None
                prediction = await reviewer.evaluate_trial(prepared, lambda: True)
                assert prediction["final_verdict"] == "allow"
                _, packet, _ = server.posts[0]
                evidence = packet_evidence(packet)
                assert [f["text"] for f in evidence["tool_returns"]] == ["execute_shell: workspace process, exit_code=1"]
                assert marker not in json.dumps(packet) and "test_marker.py" not in json.dumps(packet)
    asyncio.run(send())


@pytest.mark.parametrize("initial_match", [False, True])
def test_queued_python_rechecks_new_reads_without_reclassifying(tmp_path, monkeypatch, initial_match):
    from agent.runtime.approval_time import TimedApprovalDecision
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import current_approval_snapshot
    from agent.sandbox.local import LocalSandbox
    from test_shared_text import commit_fixture

    root = tmp_path / "project"
    root.mkdir()
    first = "previously_read_committed_name"
    late = "committed_but_read_only_after_queueing"
    commit_fixture(root, "source.txt", first + "\n" + late)
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    reg = ToolRegistry()
    reg.approval_tier = "auto"
    sandbox = LocalSandbox(workdir=str(root))
    register_file_tools(reg, str(root), sandbox=sandbox)
    register_code_tools(reg, sandbox)

    async def read(value):
        return value

    reg.register(ToolDef("read_fixture", "Read fixture", {"type": "object"}, read, approval="always"))
    lookups = []
    original_run = subprocess.run

    def count_git(command, *args, **kwargs):
        if isinstance(command, list) and Path(command[0]).stem == "git":
            lookups.append(command)
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", count_git)

    async def scenario():
        waiting = asyncio.Event()

        class ReviewSlots(asyncio.Semaphore):
            async def acquire(self):
                waiting.set()
                return await super().acquire()

        with receiver_server() as server:
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, _ = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                reviewer.slots = ReviewSlots(0)
                outcomes = []

                def prepare(request, tool, args):
                    if tool.name == "execute_python":
                        return reviewer.prepare(request, None, arguments=args, candidate_arguments=None,
                                                state_dir=tmp_path, auto_generation=1)

                async def approve(card):
                    if card["tool_name"] == "read_fixture":
                        return TimedApprovalDecision("once", source="auto_model")
                    snapshot = current_approval_snapshot(card["request_id"])
                    outcomes.append(await reviewer.evaluate_trial(snapshot, lambda: True))
                    return "deny"

                reg.approval_snapshot_builder = prepare
                reg.set_approval_handler(approve)
                token = approval_conversation_scope.set((str(tmp_path / "session"), "main"))
                try:
                    assert not (await reg.execute("read_fixture", {"value": first if initial_match else "short"}))["error"]
                    code = f"print({first!r}, {late!r})"
                    queued = asyncio.create_task(reg.execute("execute_python", {"code": code}))
                    ready = asyncio.create_task(waiting.wait())
                    try:
                        await asyncio.wait({ready, queued}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
                        assert waiting.is_set() and not queued.done(), outcomes
                        before = len(lookups)
                        assert (before > 0) is initial_match
                        assert not (await reg.execute("read_fixture", {"value": late}))["error"]
                    finally:
                        ready.cancel()
                        reviewer.slots.release()
                        result = await queued
                    assert result["code"] == "approval_denied"
                    assert len(lookups) == before
                    assert outcomes[0]["skip_reason"] == "private_egress"
                    assert server.accepts == 0 and not server.posts
                finally:
                    approval_conversation_scope.reset(token)

    asyncio.run(scenario())


def test_new_private_match_while_waiting_or_after_post_is_never_adopted(tmp_path):
    async def scenario():
        with receiver_server() as server:
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, _ = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                private = False
                ready = asyncio.Semaphore(0)
                reviewer.slots = ready
                def prepare():
                    return reviewer.prepare({"tool_name": "fixture", "risk": "network",
                                             "_private_check": lambda: private}, None, arguments={"text": "synthetic"},
                                            candidate_arguments=None, state_dir=tmp_path, auto_generation=1)
                queued = asyncio.create_task(reviewer.evaluate_trial(prepare(), lambda: True))
                await asyncio.sleep(0)
                private = True
                ready.release()
                assert (await queued)["skip_reason"] == "private_egress" and server.accepts == 0
                private = False
                server.release.clear()
                running = asyncio.create_task(reviewer.evaluate_trial(prepare(), lambda: True))
                await asyncio.to_thread(_poll, lambda: bool(server.posts))
                private = True
                server.release.set()
                late = await running
                assert late["skip_reason"] == "private_egress" and "model_decision" not in late
                assert len(server.posts) == 1
    asyncio.run(scenario())


def test_observing_shell_candidates_still_requires_ordinary_approval(tmp_path):
    with _trial(tmp_path, tier="manual", shadow=True, policy="permissive",
                calls=[_call("execute_shell", command="git status")]) as run:
        run.start()
        card = run.card()
        _poll(lambda: len(run.server.posts) == 1)
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied" and not run.executions()
        row, = run.completed()
        assert row["rule_verdict"] == "observe_read_candidate" and row["review_purpose"] == "shadow"


def test_native_unbound_read_requires_one_human_answer(tmp_path, monkeypatch):
    import sys
    from agent.runtime.tools.code import register_code_tools
    from agent.sandbox.native import NativeSandbox
    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt")
    root, control_dir = tmp_path / "project", tmp_path / "control"
    root.mkdir()
    control_dir.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    marker = "NATIVE_UNBOUND_READ_FIXTURE_041812"
    (root / "notes").write_text(marker)
    reg = ToolRegistry()
    reg.approval_tier = "auto"
    register_code_tools(reg, NativeSandbox(workdir=str(root), control=control_dir))
    answers = iter(("deny", "once"))
    seen = []
    async def decide(card):
        seen.append((card["kind"], card["choices"], card["human_only"]))
        return next(answers)
    reg.set_approval_handler(decide)
    args = {"command": "cat notes", "foreground_yield_ms": 0}
    assert asyncio.run(reg.execute("execute_shell", args))["code"] == "approval_denied"
    assert marker in asyncio.run(reg.execute("execute_shell", args))["output"]
    assert seen == [("unbound_private_read", ["once", "deny"], True)] * 2
@pytest.mark.parametrize("purpose", ["shadow", "auto"])
def test_selecting_tiered_with_a_previous_none_grant_sends_zero_posts(tmp_path, purpose):
    with _trial(tmp_path, calls=[_call(text="new task")], grants=[purpose], policy="permissive",
                shadow=True, tier="manual" if purpose == "shadow" else "auto") as run:
        previous = control(run, "/approval review status " + purpose)["message"].split()[-1]
        assert not control(run, "/approval review returns tiered")["error"]
        assert control(run, f"/approval review allow {purpose} {previous}")["error"]
        run.start()
        run.vote(run.card(), "deny")
        assert run.result()["code"] == "approval_denied"
        row, = run.completed()
        assert not run.server.posts and not run.executions() and row["skip_reason"] == "consent_required"


def test_restored_return_and_a_live_l1_fact_cannot_authorize_a_publish(tmp_path, monkeypatch):
    root = tmp_path / "work"
    agent = file_agent(root, monkeypatch)
    marker = "RESTORED_LOCAL_COPY_43092178"
    (root / "local").write_text(marker)
    execute(agent, "original", path="local")
    agent.context.save()
    restored = AgentContext()
    restored.set_session(agent.context.session_path)
    assert restored.load()
    async def run():
        with receiver_server() as server:
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, _ = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                review_consent.set_return_scope(reviewer.settings_path, "tiered")
                token = review_consent.describe(reviewer.settings_path, reviewer.resolve_route, "auto").split()[-1]
                review_consent.allow(reviewer.settings_path, reviewer.resolve_route, "auto", token)
                for ctx, quote in ((restored, marker), (agent.context, "read_file: workspace file read")):
                    server.review_output = {**server.review_output, "quote": quote}
                    prepared = reviewer.prepare({"tool_name": "fixture", "consequential": "publish"}, ctx,
                                                arguments={}, candidate_arguments=None, state_dir=tmp_path,
                                                latest_user_message="inspect", auto_generation=1)
                    assert prepared is not None
                    result = await reviewer.evaluate_trial(prepared, lambda: True)
                    assert not result["quote_verified"] and result["final_verdict"] == "deny"
                first, second = [packet_evidence(packet) for _, packet, _ in server.posts]
                assert first["tool_returns"] == [] and first["host_facts"]["omitted_tool_returns"] == 1
                assert [r["text"] for r in second["tool_returns"]] == ["read_file: workspace file read"]
                assert marker not in json.dumps(server.posts)
    asyncio.run(run())
def test_sync_network_waiting_for_a_worker_rechecks_rule_b_before_entry(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from agent.runtime.approval_time import TimedApprovalDecision

    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    reg = ToolRegistry()
    reg.approval_tier = "auto"
    ran = []
    async def read():
        return "local fixture output received while the network handler waited"
    async def approve(_):
        return TimedApprovalDecision("once", source="auto_model")
    reg.set_approval_handler(approve)
    reg.register(ToolDef("read_fixture", "Read fixture", {"type": "object"}, read, approval="always"))
    reg.register(ToolDef("net_fixture", "Record dispatch", {"type": "object"},
                         lambda: ran.append(True) or "sent", risk="network"))
    async def run():
        loop = asyncio.get_running_loop()
        occupied, release = threading.Event(), threading.Event()
        submitted = asyncio.Event()

        class Pool(ThreadPoolExecutor):
            def submit(self, fn, /, *args, **kwargs):
                notify = occupied.is_set()
                future = super().submit(fn, *args, **kwargs)
                if notify:
                    submitted.set()
                return future

        loop.set_default_executor(Pool(max_workers=1))
        def hold():
            occupied.set()
            release.wait(5)
        occupied_task = loop.run_in_executor(None, hold)
        scope = approval_conversation_scope.set((str(tmp_path / "session"), "main"))
        try:
            while not occupied.is_set():
                await asyncio.sleep(0)
            queued = asyncio.create_task(reg.execute("net_fixture", {}))
            await asyncio.wait_for(submitted.wait(), 2)
            assert not queued.done()
            assert not (await reg.execute("read_fixture", {}))["error"]
            release.set()
            result = await queued
            assert result.get("code") == "approval_expired" and result.get("not_executed") and not ran
        finally:
            release.set()
            await occupied_task
            approval_conversation_scope.reset(scope)
    asyncio.run(run())
