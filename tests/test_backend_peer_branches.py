"""Execute the actual backend closures with deterministic inbox interleavings."""
import ast
import asyncio
import logging
import os  # noqa: F401 - globals used by the executed backend closures
import threading
import time
from contextlib import suppress  # noqa: F401 - globals used by the executed backend closures
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.channels.router import AgentChannelRouter  # noqa: F401 - globals used by the executed backend closures
from agent.cli.images import build_user_message_content  # noqa: F401 - globals used by the executed backend closures
from agent.core.msg import Msg
from agent.runtime import auto_authorization  # noqa: F401 - globals used by the executed backend closures
from agent.runtime.async_io import durable_io, routine_io  # noqa: F401 - globals used by the executed backend closures
from agent.runtime.conversation_branches import ConversationBranches, branch_scope
from agent.runtime.background_completion import BackgroundCompletions
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.delegate import DelegateMailbox, DelegateMailboxStore
from agent.runtime.tools.processes import ProcessManager
from agent.runtime.peer_link import HEARTBEAT_SECONDS, PERSONAL_PEER_NAME, LostTasks, PeerError, PeerLink, default_name, fallback_name, handed_background, incoming_prompt  # noqa: F401 - globals used by the executed backend closures


def backend_functions(namespace, names):
    tree = ast.parse((Path(__file__).parents[1] / "agent/cli/backend.py").read_text())
    main = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_main")
    nodes = [node for node in main.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    # The harness supplies captured variables as globals; execute the production
    # bodies rather than copying the race-sensitive checks into this test.
    for node in nodes:
        node.body = [item for item in node.body if not isinstance(item, ast.Nonlocal)]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "backend_closures", "exec"), namespace)


def harness(tmp_path):
    receiver = PeerLink(tmp_path / "peers.db", site="test")
    receiver.join("conversation", "receiver")
    sender = PeerLink(receiver.path, site="test")
    sender.join("other", "sender")
    context = SimpleNamespace(session_scope="conversation", session_path=str(tmp_path / "conversation.json"), branch_id="main", messages=[])
    idle = {"busy": False}
    launched, events = [], []
    processes = ProcessManager(artifact_dir=tmp_path / "processes")
    delegates = DelegateMailbox(ProcessManager(artifact_dir=tmp_path / "workers"))
    ns = dict(globals(), agent=SimpleNamespace(context=context, llm=SimpleNamespace(config=SimpleNamespace(connection_required=False))),
              peer_link=receiver, peer_lock=asyncio.Lock(), peer_clock={"heartbeat": time.monotonic(), "inbox": 0.0},
              _turn_busy=lambda: idle["busy"], _response_regenerating=False, restart=SimpleNamespace(draining=False),
              active_channel=SimpleNamespace(get=lambda: None), bar_mode=SimpleNamespace(active=False),
              minimal_mode=SimpleNamespace(active=False), local_mode=SimpleNamespace(active=False),
              _first_request=lambda messages: "", _peer_event=lambda *args, **_: events.append(args),
              _start_message=lambda msg, text, **_: launched.append(msg) or True, handed_turn={}, logger=logging.getLogger(__name__),
              _send=events.append, creating_approvals=set(), pending_tool_approvals={}, approval_resolutions={},
              question_broker=SimpleNamespace(pending_count=0, queued_request_ids=[]), launching={"messages": 0},
              wakeups=SimpleNamespace(status=lambda: {"state": "idle"}), process_manager=processes,
              completions=BackgroundCompletions(processes), delegate_mailbox=delegates, delegate_statuses={},
              personal_thread=False, personal_path=tmp_path / "personal.json", channel_router_holder={},
              lost_tasks=LostTasks(receiver), work_items=None, delivery_revision=0,
              task_entry=None, current_model_key="")
    # _window is the window's own conversation; with no chat turn borrowing the agent it is agent.context.
    backend_functions(ns, {"_peer", "_peer_sync_locked", "_peer_snapshot", "_items_snapshot", "_task_model", "_peer_tick", "_response_guard",
                           "_response_head_current", "_window", "_background_turn_allowed", "_has_background_work"})
    return ns, receiver, sender, context, idle, launched


def test_claimed_mail_is_released_to_its_old_branch_before_identity_changes(tmp_path):
    async def run():
        ns, receiver, sender, context, idle, launched = harness(tmp_path)
        sender.send("mail for old branch", to=receiver.peer_id)
        claimed, resume = asyncio.Event(), asyncio.Event()
        async def gated(fn, *args, **kwargs):
            result = await durable_io(fn, *args, **kwargs)
            if fn.__name__ == "claim":
                claimed.set()
                await resume.wait()
            return result
        ns["durable_io"] = gated
        tick = asyncio.create_task(ns["_peer_tick"]())
        await asyncio.wait_for(claimed.wait(), 2)
        context.session_scope = branch_scope(context.session_path, "a" * 32)
        async def rebind():
            async with ns["peer_lock"]:
                await ns["_peer_sync_locked"]()
        changed = asyncio.create_task(rebind())
        await asyncio.sleep(0)
        assert not changed.done() and receiver.peer_id == "test:conversation"
        with pytest.raises(ValueError):
            ns["_peer"]()  # tools cannot borrow the stale peer identity
        resume.set()
        await asyncio.wait_for(asyncio.gather(tick, changed), 2)
        assert launched == []
        assert receiver.peer_id == f"test:{context.session_scope}" and not receiver.has_mail()
        old = PeerLink(receiver.path, site="test")
        old.join("conversation", "receiver")
        assert old.has_mail()
        context.session_scope = "conversation"
        ns["peer_clock"]["inbox"] = 0
        await ns["_peer_tick"]()
        assert len(launched) == 1 and not old.has_mail()
    asyncio.run(run())


def test_work_started_during_claim_prevents_admission_without_losing_mail(tmp_path):
    async def run():
        ns, receiver, sender, context, idle, launched = harness(tmp_path)
        sender.send("later", to=receiver.peer_id)
        async def changed_busy(fn, *args, **kwargs):
            result = await durable_io(fn, *args, **kwargs)
            if fn.__name__ == "claim":
                idle["busy"] = True
            return result
        ns["durable_io"] = changed_busy
        await ns["_peer_tick"]()
        assert launched == [] and receiver.has_mail()
    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["pending", "queued", "launching"])
def test_peer_mail_waits_if_the_user_needs_the_turn_during_claim(tmp_path, blocker):
    async def run():
        ns, receiver, sender, _, _, launched = harness(tmp_path)
        task = receiver.send("review", to=sender.peer_id)["task_id"]
        assert sender.claim_inbox()
        sender.update(task, "completed", "checked")
        broker = ns["question_broker"]

        async def interrupted(fn, *args, **kwargs):
            result = await durable_io(fn, *args, **kwargs)
            if fn.__name__ == "claim":
                broker.pending_count = int(blocker == "pending")
                broker.queued_request_ids = ["answer"] if blocker == "queued" else []
                ns["launching"]["messages"] = int(blocker == "launching")
            return result

        ns["durable_io"] = interrupted
        await ns["_peer_tick"]()
        assert not launched and receiver.has_mail()
        ns["durable_io"] = durable_io
        broker.pending_count, broker.queued_request_ids, ns["launching"]["messages"] = 0, [], 0
        ns["peer_clock"]["inbox"] = 0
        await ns["_peer_tick"]()
        assert len(launched) == 1 and "checked" in launched[0].get_text()
        assert not receiver.has_mail()
    asyncio.run(run())


def test_shutdown_during_review_claim_restores_just_the_unstarted_reminder(tmp_path, monkeypatch):
    async def run():
        ns, manager, worker, _, _, launched = harness(tmp_path)
        backend_functions(ns, {"_review_tick"})
        manager.leave()
        manager.join("personal", "Lyra", path=tmp_path / "personal.json", conversation="personal")
        task = manager.send("review this", to=worker.peer_id)["task_id"]
        worker.claim_inbox()
        worker.update(task, "completed", "report")
        [report] = manager.claim_inbox()
        manager.request_review(task, report["version"], "from-phone")

        loop, taken, resume = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
        take = manager.take_review

        def pause():
            result = take()
            assert result and result["operation_id"] == "from-phone"
            loop.call_soon_threadsafe(taken.set)
            assert resume.wait(10)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(manager, "take_review", pause)
            tick = asyncio.create_task(ns["_review_tick"](manager, lambda: True))
            try:
                await asyncio.wait_for(taken.wait(), 5)
                tick.cancel()
            finally:
                resume.set()
            with pytest.raises(asyncio.CancelledError):
                await tick
        assert not launched
        await ns["_review_tick"](manager, lambda: True)
        assert len(launched) == 1 and manager.take_review() is None
    asyncio.run(run())


def test_response_guard_accepts_question_property_and_rejects_open_peer_work(tmp_path):
    async def run():
        ns, receiver, sender, context, idle, launched = harness(tmp_path)
        await ns["_response_guard"]()  # [] is a property value, not callable
        task = receiver.send("work", to=sender.peer_id)
        with pytest.raises(ValueError, match="peer tasks"):
            await ns["_response_guard"]()
        sender.claim_inbox()
        sender.update(task["task_id"], "completed", "late reply")
        assert receiver.tasks() == [] and receiver.has_mail()
        with pytest.raises(ValueError, match="peer tasks"):
            await ns["_response_guard"]()
        await ns["_peer_tick"]()
        await ns["_response_guard"]()

        # An empty peer inbox does not acknowledge a worker's persistent report.
        tasks = TaskStore(tmp_path / "tasks.db")
        run = tasks.start_run("before", "prepare", session_id=context.session_scope, session_path=context.session_path)
        tasks.finish_run(run["id"], "completed")
        reports = DelegateMailboxStore(tasks.path)
        reports.upsert(run["id"], {"process_id": "worker", "session_id": context.session_scope,
                                    "status": "completed", "payload": {"result": "ready"}})
        ns["delegate_mailbox"] = DelegateMailbox(ns["delegate_mailbox"].manager, reports, scoped_recovery=True)
        with pytest.raises(ValueError, match="pending background results"):
            await ns["_response_guard"]()
        assert not reports.rows()[0]["delivered"]
        assert reports.mark_delivered(run["id"], "worker", session=context.session_scope)
        await ns["_response_guard"]()
    asyncio.run(run())


def test_direct_lifecycle_start_cannot_overwrite_regeneration_task(tmp_path):
    ns, *_ = harness(tmp_path)
    backend_functions(ns, {"_start_message"})
    marker = object()
    ns.update(_response_regenerating=True, active_task=marker, active_task_id="regenerate")
    assert ns["_start_message"](Msg(sender="peer", role="user", content=[]), "old mail") is False
    assert ns["active_task"] is marker and ns["active_task_id"] == "regenerate"


@pytest.mark.parametrize("surface", ["gui", "tui"])
def test_admission_fails_closed_when_published_head_is_unreadable_or_different(tmp_path, monkeypatch, surface):
    ns, _, _, context, _, _ = harness(tmp_path)
    monkeypatch.setenv("ASTRA_UI_SURFACE", surface)
    assert ns["_response_head_current"]()
    context.branch_id = "a" * 32
    assert not ns["_response_head_current"]()
    context.branch_id = "main"
    branches = ConversationBranches(context.session_path)
    branches.manifest_path.parent.mkdir(parents=True)
    branches.manifest_path.write_text("broken")
    assert not ns["_response_head_current"]()
    assert branches.manifest_path.read_text() == "broken"


def test_takeover_and_starting_a_claim_are_serialized(tmp_path):
    from agent.runtime.peer_link import TAKEN_OVER

    async def run():
        ns, receiver, sender, _, _, launched = harness(tmp_path)
        ns.update(TAKEN_OVER=TAKEN_OVER)
        backend_functions(ns, {"_peers_command"})
        sender.send("old task", to=receiver.peer_id)
        claimed, resume = asyncio.Event(), asyncio.Event()

        async def gated(fn, *args, **kwargs):
            result = await durable_io(fn, *args, **kwargs)
            if fn.__name__ == "claim":
                claimed.set()
                await resume.wait()
            return result

        ns["durable_io"] = gated
        tick = asyncio.create_task(ns["_peer_tick"]())
        await asyncio.wait_for(claimed.wait(), 2)
        takeover = asyncio.create_task(ns["_peers_command"]("takeover"))
        try:
            done, _ = await asyncio.wait([takeover], timeout=0.2)
            assert not done and not launched
        finally:
            resume.set()
            await asyncio.gather(tick, takeover)
        assert len(launched) == 1 and sender.claim_inbox()[0]["state"] == "canceled"
        assert ns["handed_turn"]["current"].handoff is None  # its reviewer no longer hears of the task

        sender.send("another task", to=receiver.peer_id)
        await ns["_peers_command"]("takeover")
        ns["peer_clock"]["inbox"] = 0
        await ns["_peer_tick"]()
        assert len(launched) == 1 and not receiver.has_mail()
    asyncio.run(run())


@pytest.mark.parametrize("case", ["empty", "oversize", "note", "hourly", "closed", "followup", "last_slot", "long_note"])
def test_peer_send_rejects_before_opening_an_unneeded_desktop_conversation(tmp_path, case):
    from agent.cli import backend
    from agent.runtime.conversation_opener import ConversationOpener
    from agent.runtime.peer_link import MAX_NEW_TASKS_PER_HOUR, MAX_TEXT
    from agent.runtime.tools.peers import register_peer_tools
    from agent.runtime.tools.registry import ToolRegistry
    from test_peer_link import make_pair

    manager, worker, _ = make_pair(tmp_path, personal=True)
    recipient, prior = worker.peer_id, {}
    if case in ("hourly", "closed", "followup", "last_slot"):
        for n in range(MAX_NEW_TASKS_PER_HOUR - int(case == "last_slot")):
            prior = manager.send(f"prior {n}", to=recipient)
    if case in ("closed", "followup"):
        worker.leave()

    requests = []

    def desktop(event):
        requests.append(event)
        if case in ("closed", "followup"):
            worker.join("session_b", "worker", workspace="/work/b")
        target = str(tmp_path / ("long" * 150)) if case == "long_note" else str(tmp_path)
        opener.resolve({"request_id": event["request_id"], "session": "session_b", "workspace": target,
                        "branch": "astra/fresh" if event.get("isolated") else ""})

    async def nothing(*_):
        return "[]"

    opener = ConversationOpener(desktop)
    namespace = dict(vars(backend), _peer=lambda: manager, conversations=opener, work_items=None,
                     _peer_event=lambda *_: None, _peer_snapshot=nothing, _refuse_agent=lambda _: "")
    backend_functions(namespace, {"_peer_send", "_open_conversation"})
    registry = ToolRegistry()
    register_peer_tools(registry, listing=nothing, send=namespace["_peer_send"], update=nothing, personal=True)
    text = {"empty": "  ", "oversize": "x" * (MAX_TEXT + 1), "note": "x" * MAX_TEXT,
            "long_note": "x" * (MAX_TEXT - 300)}.get(case, "review")
    if case == "closed":
        args = {"to": recipient}
    elif case == "followup":
        args = {"task_id": prior["version"]}
    else:
        args = {"workspace": "project", "isolated": case in ("hourly", "note", "long_note")}
    result = asyncio.run(registry.execute("peer_send", {"text": text, **args}))
    if case in ("last_slot", "long_note", "followup"):
        assert not result["error"] and len(requests) == 1
        if case != "long_note":
            with pytest.raises(PeerError, match="last hour"):
                manager.check_new_task()
        else:
            [delivered] = worker.claim_inbox()
            assert delivered["body"].startswith(text) and "Commit there" in delivered["body"]
    else:
        assert result["error"] and not requests
