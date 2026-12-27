"""The time of consent stays private and is not extended by persistence or audit."""

import asyncio
import ctypes
import json
import logging
import os
import time
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.channels.approvals import ChatApprovalOutcome, await_chat_approval
from agent.channels.base import ChannelMessage
from agent.runtime import approval_time
from agent.runtime.approval_inbox import APPROVAL_DECISIONS, TERMINAL_APPROVAL_STATES, ApprovalError, ApprovalInbox
from agent.runtime.computer_policy import ComputerApprovalRequest
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from test_backend_peer_branches import backend_functions


@pytest.mark.parametrize(("platform", "expected"), [("darwin", 12.5), ("linux", 34.5), ("win32", 56.5)])
def test_clock_uses_seconds_in_the_platform_continuous_time_domain(monkeypatch, platform, expected):
    monkeypatch.setattr(approval_time, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(approval_time, "time", SimpleNamespace(
        CLOCK_MONOTONIC_RAW=1, CLOCK_BOOTTIME=2,
        clock_gettime=lambda clock: {1: 12.5, 2: 34.5}[clock], monotonic=lambda: 56.5,
    ))
    assert approval_time.continuous_now() == expected


def _timed_request(kind="computer_foreground_takeover"):
    return ComputerApprovalRequest({"kind": kind, "choices": ["once", "session", "deny"]},
                                   private_scope="local-fixture")


def _registry(request, handler, audit, grants, *, fn=lambda: "ok"):
    registry = ToolRegistry()
    registry.register(ToolDef(
        name="timing_fixture", description="Fixture", parameters={"type": "object", "properties": {}},
        fn=fn, risk="write", permission_authoritative=True, owns_session_grants=True,
        permission_check=lambda _args: request,
        permission_grant=lambda _args, original, decision: grants.append((original, decision)),
    ))
    registry.set_approval_handler(handler)
    registry.set_approval_audit_handler(audit)
    return registry


def _backend(inbox, durable_io, send, *, channel="", chat=None):
    async def direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    ns = dict(approval_time=approval_time, asyncio=asyncio, logger=logging.getLogger(__name__), os=os, time=time,
              channel_approvals=SimpleNamespace(APPROVAL_SECONDS=300), ChatApprovalOutcome=ChatApprovalOutcome,
              ApprovalError=ApprovalError, Callable=Callable,
              TERMINAL_APPROVAL_STATES=TERMINAL_APPROVAL_STATES, APPROVAL_DECISIONS=APPROVAL_DECISIONS,
              creating_approvals=set(), approval_audits=set(), approval_deadlines={}, approval_offers={},
              pending_tool_approvals={}, pending_yolo_approvals=set(), pending_foreground_approvals=set(), pending_human_choices={},
              approval_resolutions={}, approval_inbox=inbox, shadow_reviewer=None, durable_io=durable_io or direct, _send=send,
              tools=SimpleNamespace(yolo=False), agent_holder={}, active_channel=SimpleNamespace(get=lambda: channel),
              active_task_id="fixture", approval_choices=lambda card: card["choices"], await_chat_approval=await_chat_approval,
              active_channel_message=SimpleNamespace(get=lambda: ChannelMessage(
                  channel=channel, conversation_id="fixture-peer", sender_id="fixture-peer", text="",
                  local_tools=channel == "weixin")),
              channel_manager_holder={"manager": SimpleNamespace(approver=lambda _: chat)})
    backend_functions(ns, {"request_tool_approval", "resolve_tool_approval", "reject_late_approval"})
    return ns


@pytest.mark.parametrize(("draft", "offered", "decision"), [
    ({"text": "private fixture"}, ["once", "deny"], "once"),
    ({"truncated": True}, ["deny"], "deny"),
])
def test_backend_audits_live_offer_independently_of_redacted_replay(tmp_path, monkeypatch, draft, offered, decision):
    from agent.cli.computer_commands import approval_choices
    from agent.runtime.event_stream import safe_replay_event

    inbox = ApprovalInbox(tmp_path / "approvals.db")
    monkeypatch.setattr(approval_time, "frontmost_pid_now", lambda: 42)
    async def durable_io(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def send(event):
        if event["type"] == "tool_approval_request":
            assert event["choices"] == offered
            ns["resolve_tool_approval"](event["request_id"], "once")

    ns = _backend(inbox, durable_io, send)
    ns["approval_choices"] = approval_choices
    request = {"kind": "computer_foreground_takeover", "request_id": "fixture",
               "draft": draft, "choices": ["once", "session", "deny"], "offered_choices": ["always"]}
    assert asyncio.run(ns["request_tool_approval"](request)) == decision
    record = ApprovalInbox(inbox.path).get("fixture")
    assert record.decision == decision
    assert record.offered_choices == tuple(offered)
    public = record.public()
    assert public["choices"] == ["deny"]
    assert public["draft"] == {"truncated": True}
    assert "offered_choices" not in public
    assert "private fixture" not in str(public)
    assert safe_replay_event({"type": "tool_approval_request", **public})["choices"] == ["deny"]


@pytest.mark.parametrize(("channel", "choice"), [("", "session"), ("", "once"), ("weixin", "session")],
                         ids=["local-gui", "present-once", "remote-chat"])
def test_live_decision_precedes_scheduling_database_and_audit_and_never_leaks(tmp_path, monkeypatch, channel, choice):
    now, front_pid = 3.0, 111
    monkeypatch.setenv("ASTRA_UI_SURFACE", "gui")
    monkeypatch.setattr(approval_time, "continuous_now", lambda: now)
    samples = []

    def read_front():
        nonlocal now
        samples.append((now, front_pid))
        now += 2.0  # input during this lookup must not predate the decision timestamp
        return front_pid

    monkeypatch.setattr(approval_time, "frontmost_pid_now", read_front)
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    public, audit_events, stored, grants = [], [], [], []
    request = _timed_request()
    if choice == "once":
        request.update(choices=["once", "deny"], arguments={"present_result": True})

    async def delayed_io(fn, *args, **kwargs):
        nonlocal now
        if fn == inbox.resolve:
            now = 150.0
            stored.append(args[-1])
        return fn(*args, **kwargs)

    def approve(resolve):
        nonlocal now, front_pid
        assert samples == []  # the app in front while the card was prepared is not the witness
        now, front_pid = 10.0, 27182818
        assert resolve(choice)
        now, front_pid = 45.0, 333  # already a different app before resolution runs
        assert not resolve("once")

    def send(event):
        public.append(event)
        if event["type"] == "tool_approval_request" and not channel:
            approve(lambda decision: ns["resolve_tool_approval"](event["request_id"], decision))

    class Chat:
        async def ask_approval(self, _message, _prompt, answer):
            approve(answer)

        async def end_approval(self, _message, _notice):
            pass

    ns = _backend(inbox, delayed_io, send, channel=channel, chat=Chat())

    async def audit(event):
        nonlocal now
        audit_events.append(event)
        if event["type"] == "approval_decided":
            now = 200.0

    turn = _registry(request, ns["request_tool_approval"], audit, grants).execute("timing_fixture", {})
    result = asyncio.run(asyncio.wait_for(turn, timeout=2))
    assert result["error"] == "" and now == 200.0
    (original, decision), = grants
    assert original is request and decision == choice and type(decision) is str
    assert getattr(original, "private_decided_at", None) == 10.0
    assert getattr(original, "private_frontmost_pid", None) == 27182818 and samples == [(10.0, 27182818)]
    assert not ns["pending_foreground_approvals"]
    row, = inbox.list()
    assert row.state == "approved" and row.decision == choice
    for public_decision in (stored[0], next(e["decision"] for e in public if e["type"] == "approval_resolved"), audit_events[-1]["decision"]):
        assert type(public_decision) is str and public_decision == choice
    encoded = json.dumps([public, audit_events, row.public()])
    assert "decided_at" not in encoded and "frontmost_pid" not in encoded and "27182818" not in encoded


@pytest.mark.parametrize(("source", "choice", "cancel"), [
    ("chat", "once", False), ("chat", "deny", False), ("desktop", "once", False),
    ("timeout", "deny", False), ("chat", "once", True),
])
def test_channel_cutoff_closes_voting_not_the_winning_receipt(tmp_path, monkeypatch, source, choice, cancel):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(approval_time, "continuous_now", clock)
    monkeypatch.setattr(approval_time, "frontmost_pid_now", lambda: 37)

    async def scenario():
        offered = asyncio.get_running_loop().create_future()
        saving, publish, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        events, notices = [], []
        inbox = ApprovalInbox(tmp_path / "approvals.db")
        attempts = []

        class Chat:
            async def ask_approval(self, _message, _prompt, answer):
                offered.set_result(answer)

            async def end_approval(self, _owner, notice):
                notices.append(notice)
                closed.set()

        async def durable_io(fn, *args, **kwargs):
            if fn == inbox.resolve:
                attempts.append((args, kwargs))
                saving.set()
                await publish.wait()
            return fn(*args, **kwargs)

        ns = _backend(inbox, durable_io, events.append, channel="weixin", chat=Chat())
        ns["channel_approvals"].APPROVAL_SECONDS = 0.04
        card = {"request_id": "race", "choices": ["once", "deny"], "kind": "computer_foreground_takeover"}
        waiter = asyncio.create_task(ns["request_tool_approval"](card))
        answer = await asyncio.wait_for(offered, 1)
        receipt, _ = ns["pending_tool_approvals"]["race"]
        if source == "chat":
            assert answer(choice)
        elif source == "desktop":
            assert ns["resolve_tool_approval"]("race", choice)
        await asyncio.wait_for(saving.wait(), 1)
        writer = ns["approval_resolutions"]["race"]
        clock.return_value = 99.0
        try:
            # Stop voting at the cutoff; a pending COMMIT cannot announce a timeout.
            await _until_queue(lambda: answer.closed and asyncio.get_running_loop().time() >= ns["approval_deadlines"]["race"])
            assert not answer("once") and not ns["resolve_tool_approval"]("race", "once")
            assert not any(notices)
            if cancel:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                assert receipt.cancelled()
        finally:
            publish.set()
            await asyncio.wait_for(writer, 1)

        if source == "timeout":
            with pytest.raises(ApprovalError) as caught:
                await asyncio.wait_for(waiter, 1)
            assert caught.value.code == "approval_timeout"
            assert inbox.get("race").state == "timed_out"
        elif not cancel:
            result = await asyncio.wait_for(waiter, 1)
            assert result is receipt.result() and isinstance(result, approval_time.TimedApprovalDecision)
            assert result == choice and result.private_decided_at == 10.0
            assert result.private_frontmost_pid == (37 if choice == "once" else None)
        await asyncio.wait_for(closed.wait(), 1)
        assert len(notices) == 1 and bool(notices[0]) == (source == "timeout")
        assert answer.outcome.state == inbox.get("race").state
        assert answer.outcome.unanswered == (source == "timeout" or cancel)
        assert len(attempts) == 1 and attempts[0][0][0] == "race"
        assert attempts[0][1]["timeout"] == (source == "timeout")
        expected = [] if cancel else ["" if source == "timeout" else choice]
        assert [e["decision"] for e in events if e["type"] == "approval_resolved"] == expected
        assert not ns["pending_tool_approvals"] and not ns["approval_resolutions"]

    asyncio.run(scenario())


def test_cancel_after_committed_desktop_reply_keeps_card_answered(tmp_path):
    async def scenario():
        inbox = ApprovalInbox(tmp_path / "approvals.db")
        visible = asyncio.get_running_loop().create_future()
        committed, release = asyncio.Event(), asyncio.Event()

        class Chat:
            async def ask_approval(self, _message, _prompt, owner):
                visible.set_result(owner)

            async def end_approval(self, _owner, _notice):
                pass

        async def durable_io(fn, *args, **kwargs):
            record = fn(*args, **kwargs)
            if fn == inbox.resolve:
                committed.set()
                await release.wait()  # The row is final before the waiter sees its receipt.
            return record

        ns = _backend(inbox, durable_io, lambda _event: None, channel="weixin", chat=Chat())
        waiter = asyncio.create_task(ns["request_tool_approval"]({"request_id": "r", "choices": ["once", "deny"]}))
        owner = await asyncio.wait_for(visible, 1)
        assert ns["resolve_tool_approval"]("r", "once")
        writer = ns["approval_resolutions"]["r"]
        try:
            await asyncio.wait_for(committed.wait(), 1)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert owner.outcome.state == inbox.get("r").state == "approved"
            assert not owner.outcome.unanswered
        finally:
            release.set()
            await asyncio.wait_for(writer, 1)

    asyncio.run(scenario())


@pytest.mark.parametrize(("choice", "state"), [("once", "approved"), ("deny", "denied")])
@pytest.mark.parametrize("cancel_before_receipt", [True, False])
def test_independent_card_cancelled_after_commit_reports_the_original_decision_once(
    tmp_path, choice, state, cancel_before_receipt,
):
    async def scenario():
        inbox = ApprovalInbox(tmp_path / "approvals.db")
        committed, release = asyncio.Event(), asyncio.Event()
        events = []

        async def durable_io(fn, *args, **kwargs):
            record = fn(*args, **kwargs)
            if fn == inbox.resolve and cancel_before_receipt:
                committed.set()
                await release.wait()
            return record

        def send(event):
            events.append(event)
            if event["type"] == "approval_resolved" and not cancel_before_receipt:
                waiter.cancel()  # The waiter has not resumed, but the client already has the receipt.

        ns = _backend(inbox, durable_io, send)
        waiter = asyncio.create_task(ns["request_tool_approval"]({"request_id": "r", "choices": ["once", "deny"]}))
        await _until_queue(lambda: events)
        assert events[0]["owner_task"] == ""
        assert ns["resolve_tool_approval"]("r", choice)
        writer = ns["approval_resolutions"]["r"]
        try:
            if cancel_before_receipt:
                await asyncio.wait_for(committed.wait(), 1)
                waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiter, 1)
        finally:
            release.set()
            await asyncio.wait_for(writer, 1)
        assert (inbox.get("r").state, inbox.get("r").decision) == (state, choice)
        assert [(e["type"], e["request_id"], e["state"], e["decision"]) for e in events[1:]] == [
            ("approval_resolved", "r", state, choice),
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("storage_failure", [False, True])
def test_independent_card_cancelled_during_save_has_one_terminal_event(tmp_path, storage_failure):
    async def scenario():
        inbox = ApprovalInbox(tmp_path / "approvals.db")
        saving, release = asyncio.Event(), asyncio.Event()
        events = []

        async def durable_io(fn, *args, **kwargs):
            if fn == inbox.resolve:
                saving.set()
                await release.wait()
            if storage_failure and fn in (inbox.resolve, inbox.cancel):
                raise ApprovalError("approval_storage_error")
            return fn(*args, **kwargs)

        ns = _backend(inbox, durable_io, events.append)
        waiter = asyncio.create_task(ns["request_tool_approval"]({"request_id": "r", "choices": ["once", "deny"]}))
        await _until_queue(lambda: events)
        assert ns["resolve_tool_approval"]("r", "once")
        writer = ns["approval_resolutions"]["r"]
        try:
            await asyncio.wait_for(saving.wait(), 1)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        finally:
            release.set()
            await asyncio.wait_for(writer, 1)
        assert inbox.get("r").state == ("pending" if storage_failure else "cancelled")
        terminal, = events[1:]
        if storage_failure:
            assert (terminal["type"], terminal["code"]) == ("approval_response_rejected", "approval_storage_error")
        else:
            assert (terminal["type"], terminal["state"], terminal["decision"]) == ("approval_resolved", "cancelled", "")

    asyncio.run(scenario())


def test_reply_at_exact_channel_deadline_expires_before_dispatch(tmp_path, monkeypatch):
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    events = []

    class Chat:
        async def ask_approval(self, _message, _prompt, _owner):
            return True

        async def end_approval(self, _owner, _notice):
            pass

    ns = _backend(inbox, None, events.append, channel="weixin", chat=Chat())
    async def scenario():
        waiter = asyncio.create_task(ns["request_tool_approval"]({"request_id": "boundary", "choices": ["once", "deny"]}))
        await _until_queue(lambda: "boundary" in ns["approval_deadlines"])
        loop = asyncio.get_running_loop()
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: ns["approval_deadlines"]["boundary"])
            assert not ns["resolve_tool_approval"]("boundary", "once")
        with pytest.raises(ApprovalError) as caught:
            await waiter
        assert caught.value.code == "approval_timeout"
        await asyncio.gather(*ns["approval_audits"])

    asyncio.run(scenario())
    row = inbox.get("boundary")
    assert (row.state, row.decision, row.decision_source) == ("timed_out", "", "timer")
    assert [e["state"] for e in events if e["type"] == "approval_resolved"] == ["timed_out"]


def test_plain_handler_is_stamped_on_return_before_audit_not_from_public_data(monkeypatch):
    now = 5.0
    monkeypatch.setattr(approval_time, "continuous_now", lambda: now)

    def read_front():
        nonlocal now
        assert now == 50.0
        now = 51.0
        return 804

    monkeypatch.setattr(approval_time, "frontmost_pid_now", read_front)
    request, grants = _timed_request(), []

    async def answer(card):
        nonlocal now
        now = 50.0  # reading the card before agreeing does not consume the loan
        card["private_decided_at"] = card["arguments"]["private_decided_at"] = 10_000.0
        card["private_frontmost_pid"] = card["arguments"]["private_frontmost_pid"] = 999
        return " SESSION "

    async def audit(event):
        nonlocal now
        if event["type"] == "approval_decided":
            now = 250.0

    result = asyncio.run(_registry(request, answer, audit, grants).execute("timing_fixture", {}))
    assert result["error"] == "" and now == 250.0
    assert grants[0][0] is request and grants[0][1] == "session"
    assert getattr(request, "private_decided_at", None) == 50.0 and "private_decided_at" not in request
    assert getattr(request, "private_frontmost_pid", None) == 804 and "private_frontmost_pid" not in request


@pytest.mark.parametrize("invalid", [None, "10", True, -1.0, float("nan"), float("inf"), 51.0])
def test_invalid_receipt_does_not_fall_back_to_a_new_grant(monkeypatch, invalid):
    now = invalid
    monkeypatch.setattr(approval_time, "continuous_now", lambda: now)
    monkeypatch.setattr(approval_time, "frontmost_pid_now", lambda: 415)
    request, grants = _timed_request(), []

    async def answer(_card):
        nonlocal now
        receipt = approval_time.TimedApprovalDecision("session", foreground=True)
        now = 50.0
        return receipt

    result = asyncio.run(_registry(request, answer, None, grants).execute("timing_fixture", {}))
    assert result["error_type"] == "approval_denied" and grants == []


def test_untimed_permission_still_receives_only_the_plain_decision(monkeypatch):
    read_front = Mock(side_effect=AssertionError("untimed permissions must not inspect the desktop"))
    monkeypatch.setattr(approval_time, "frontmost_pid_now", read_front)
    request, grants = {"kind": "untimed", "choices": ["once", "session", "deny"]}, []

    async def answer(_card):
        return approval_time.TimedApprovalDecision("session")

    result = asyncio.run(_registry(request, answer, None, grants).execute("timing_fixture", {}))
    assert result["error"] == ""
    (original, decision), = grants
    assert original is request and "private_decided_at" not in original
    assert decision == "session" and type(decision) is str
    read_front.assert_not_called()


@pytest.mark.parametrize(("kind", "decision"), [("computer_write", "once"), ("computer_foreground_takeover", "deny"),
                                               ("computer_foreground_takeover", "not-a-decision")])
def test_denials_and_other_requests_never_query_the_desktop(tmp_path, monkeypatch, kind, decision):
    read_front = Mock(side_effect=AssertionError("not a foreground approval"))
    monkeypatch.setattr(approval_time, "frontmost_pid_now", read_front)

    def send(event):
        if event["type"] == "tool_approval_request":
            ns["resolve_tool_approval"](event["request_id"], decision)

    async def plain(_card):
        return decision

    ns = _backend(ApprovalInbox(tmp_path / "approvals.db"), None, send)
    for handler in (plain, ns["request_tool_approval"]):
        result = asyncio.run(_registry(_timed_request(kind), handler, None, []).execute("timing_fixture", {}))
        assert (result["error"] == "") == (decision == "once")
    read_front.assert_not_called()


@pytest.mark.parametrize("pid", [None, True, 0, -1, 2**31, 3.5, "31"])
def test_missing_or_invalid_live_pid_cannot_be_replaced_by_a_later_sample(monkeypatch, pid):
    read_front = Mock(side_effect=[pid, 456])
    monkeypatch.setattr(approval_time, "frontmost_pid_now", read_front)
    request = _timed_request()
    request["arguments"] = {"frontmost_pid": 456, "private_frontmost_pid": 456}

    async def answer(_card):
        return approval_time.TimedApprovalDecision("once", foreground=True)

    result = asyncio.run(_registry(request, answer, None, []).execute("timing_fixture", {}))
    assert result.get("error_type") == "approval_denied"
    assert read_front.call_count == 1


@pytest.mark.parametrize(("choices", "reply", "expected"), [
    (["deny"], "once", "deny"), (["once", "deny"], "session", "deny"), (["once", "deny"], "once", "once"),
])
def test_pending_draft_resolves_only_an_offered_human_answer(tmp_path, choices, reply, expected):
    events = []
    ns = _backend(ApprovalInbox(tmp_path / "approvals.db"), None, events.append)

    async def scenario():
        ns["tools"].yolo = True
        card = {"request_id": "fixture", "choices": choices, "kind": "computer_write", "yolo_bypass_allowed": True,
                "draft": {"truncated": True} if choices == ["deny"] else {"text": "fixture"}}
        pending = asyncio.create_task(ns["request_tool_approval"](card))
        await asyncio.sleep(0)
        assert events[0]["choices"] == choices
        assert not ns["pending_yolo_approvals"]
        assert not ns["resolve_tool_approval"]("fixture", "once", human=False)
        assert ns["resolve_tool_approval"]("fixture", reply)
        assert await asyncio.wait_for(pending, 1) == expected
        assert events[-1]["decision"] == expected
        assert not ns["pending_human_choices"]

    asyncio.run(scenario())


@pytest.mark.parametrize("initial_yolo", [True, False])
def test_script_ui_card_waits_for_a_current_human_decision(tmp_path, initial_yolo):
    events = []
    ns = _backend(ApprovalInbox(tmp_path / "approvals.db"), None, events.append)

    async def scenario():
        ns["tools"].yolo = initial_yolo
        card = {"request_id": "script-fixture", "choices": ["once", "deny"], "kind": "script_ui_control",
                "human_only": True, "yolo_bypass_allowed": False}
        pending = asyncio.create_task(ns["request_tool_approval"](card))
        await asyncio.sleep(0)
        assert events[0]["kind"] == "script_ui_control"
        ns["tools"].yolo = True
        assert "script-fixture" not in ns["pending_yolo_approvals"]
        assert not ns["resolve_tool_approval"]("script-fixture", "once", human=False)
        assert not pending.done()
        assert ns["resolve_tool_approval"]("script-fixture", "once", human=True)
        assert await asyncio.wait_for(pending, 1) == "once"
        assert events[-1]["decision"] == "once"

    asyncio.run(scenario())


def test_automatic_answer_cannot_supply_or_refresh_a_foreground_witness(tmp_path, monkeypatch):
    read_front = Mock(return_value=456)
    monkeypatch.setattr(approval_time, "frontmost_pid_now", read_front)
    ns = _backend(ApprovalInbox(tmp_path / "approvals.db"), None, lambda _event: None)
    ns["tools"].yolo = True

    async def automatic(card):
        # Even a misconfigured caller cannot turn an automatic answer into a human decision receipt.
        return await ns["request_tool_approval"]({**card, "yolo_bypass_allowed": True})

    result = asyncio.run(_registry(_timed_request(), automatic, None, []).execute("timing_fixture", {}))
    assert result.get("error_type") == "approval_denied"
    read_front.assert_not_called()


@pytest.fixture(autouse=True)
def isolated_loader(monkeypatch):
    # A regression must not accidentally inspect the test runner's desktop.
    load = Mock(side_effect=AssertionError("unexpected framework load"))
    monkeypatch.setattr(ctypes, "CDLL", load)
    approval_time._load_process_manager.cache_clear()
    yield load
    approval_time._load_process_manager.cache_clear()


@pytest.fixture
def framework(isolated_loader, monkeypatch):
    monkeypatch.setattr(approval_time, "sys", SimpleNamespace(platform="darwin"))
    isolated_loader.side_effect = None
    return isolated_loader, isolated_loader.return_value


def test_front_pid_queries_only_the_selected_psn_and_caches_symbols_not_the_pid(framework):
    load, library = framework

    def front(psn):
        ctypes.cast(psn, ctypes.POINTER(ctypes.c_uint32))[1] = 77
        return 0

    pids = iter((101, 2**31 - 1))

    def get_pid(psn, pid):
        assert ctypes.cast(psn, ctypes.POINTER(ctypes.c_uint32))[1] == 77
        ctypes.cast(pid, ctypes.POINTER(ctypes.c_int32))[0] = next(pids)
        return 0

    library.GetFrontProcess.side_effect = front
    library.GetProcessPID.side_effect = get_pid
    assert [approval_time.frontmost_pid_now() for _ in range(2)] == [101, 2**31 - 1]
    load.assert_called_once_with("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    assert library.GetFrontProcess.restype is ctypes.c_int16 and library.GetProcessPID.restype is ctypes.c_int32
    assert ctypes.sizeof(library.GetFrontProcess.argtypes[0]._type_) == 8
    assert library.GetProcessPID.argtypes == [*library.GetFrontProcess.argtypes, ctypes.POINTER(ctypes.c_int32)]


@pytest.mark.parametrize("failure", ["platform", "framework", "symbol", "front", "pid", "zero"])
def test_unavailable_process_manager_or_pid_returns_none(framework, monkeypatch, failure):
    load, library = framework
    if failure == "platform":
        monkeypatch.setattr(approval_time, "sys", SimpleNamespace(platform="linux"))
    elif failure == "framework":
        load.side_effect = OSError("unavailable")
    elif failure == "symbol":
        del library.GetProcessPID
    library.GetFrontProcess.return_value = -1 if failure == "front" else 0
    if failure != "symbol":
        library.GetProcessPID.return_value = -1 if failure == "pid" else 0
    assert approval_time.frontmost_pid_now() is None
    if failure == "platform":
        load.assert_not_called()
    if failure == "front":
        library.GetProcessPID.assert_not_called()


def _weixin_queue_backend(tmp_path, durable_io=None, before_ack=None):
    from agent.channels.base import ChannelMessage
    from test_weixin_channel import _inert_approval_adapter
    from weixin_fixture import OWNER

    texts = []

    async def send(_client, _account, _peer, text):
        texts.append(text)
        if before_ack is not None:
            await before_ack(text)

    channel = _inert_approval_adapter(send)
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    ns = _backend(inbox, durable_io, lambda _event: None, channel="weixin", chat=channel)
    msg = ChannelMessage("weixin", OWNER, OWNER, "parallel", local_tools=True)
    ns["active_channel_message"] = SimpleNamespace(get=lambda: msg)

    def ask(name):
        return asyncio.create_task(ns["request_tool_approval"]({
            "request_id": name, "approval_title": f"候选 {name}", "choices": ["once", "deny"]}))

    return ns, inbox, texts, ask


async def _until_queue(condition):
    async with asyncio.timeout(1):
        while not condition():
            await asyncio.sleep(0.001)


def test_queued_card_gets_300_seconds_after_four_minutes_waiting(tmp_path, monkeypatch):
    async def scenario():
        in_flight, acknowledge = asyncio.Event(), asyncio.Event()

        async def before_ack(text):
            if "候选 B" in text:
                in_flight.set()
                await acknowledge.wait()

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, before_ack=before_ack)
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0.0
        monkeypatch.setattr(loop, "time", lambda: real_time() + offset)
        a = ask("A")
        await _until_queue(lambda: "A" in ns["approval_deadlines"])
        b = ask("B")
        try:
            await _until_queue(lambda: inbox.get("B") is not None)
            assert "B" not in ns["approval_deadlines"]
            offset += 240
            await asyncio.sleep(0)
            assert inbox.get("B").state == "pending" and not any("候选 B" in t for t in texts)
            assert ns["resolve_tool_approval"]("A", "once")
            assert await a == "once"
            await asyncio.wait_for(in_flight.wait(), 1)
            offset += 17  # B is on the wire, with no successful sendmessage receipt yet.
            await asyncio.sleep(0)
            assert "B" not in ns["approval_deadlines"] and inbox.get("B").state == "pending"
            sent_at = loop.time()
            acknowledge.set()
            await _until_queue(lambda: "B" in ns["approval_deadlines"])
            cutoff = ns["approval_deadlines"]["B"]
            assert sent_at + 300 <= cutoff <= loop.time() + 300
            assert sum("候选 B" in t for t in texts) == 1
            offset = cutoff - 1 - real_time()
            await asyncio.sleep(0)
            assert not b.done() and inbox.get("B").state == "pending"
            offset = cutoff - real_time()
            with pytest.raises(ApprovalError) as exc:
                await asyncio.wait_for(b, 1)
            assert exc.value.code == "approval_timeout" and inbox.get("B").state == "timed_out"
        finally:
            acknowledge.set()
            a.cancel()
            b.cancel()
            await asyncio.gather(a, b, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("withdraw", ["cancel", "desktop-before-commit"])
def test_withdrawn_weixin_follower_never_presents_and_next_card_progresses(tmp_path, withdraw):
    async def scenario():
        publishing, release = asyncio.Event(), asyncio.Event()

        async def durable(fn, *args, **kwargs):
            if fn == inbox.resolve and args[0] == "B" and withdraw == "desktop-before-commit":
                publishing.set()
                await release.wait()
            return fn(*args, **kwargs)

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, durable)
        a = ask("A")
        await _until_queue(lambda: any("候选 A" in t for t in texts))
        b = ask("B")
        await _until_queue(lambda: inbox.get("B") is not None)
        c = ask("C")
        try:
            await _until_queue(lambda: any("后面还有 2 张待批" in t for t in texts))
            if withdraw == "cancel":
                b.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await b
                assert inbox.get("B").state == "cancelled"
            else:
                assert ns["resolve_tool_approval"]("B", "once")
                await asyncio.wait_for(publishing.wait(), 1)
            assert ns["resolve_tool_approval"]("A", "once")
            assert await a == "once"
            await _until_queue(lambda: any("候选 C" in t for t in texts))
            assert not any("候选 B" in t for t in texts) and "B" not in ns["approval_deadlines"]
            assert ns["resolve_tool_approval"]("C", "deny")
            assert await c == "deny"
            release.set()
            if withdraw == "desktop-before-commit":
                assert await b == "once" and inbox.get("B").state == "approved"
            assert inbox.get("A").state == "approved" and inbox.get("C").state == "denied"
        finally:
            release.set()
            for waiter in (a, b, c):
                waiter.cancel()
            await asyncio.gather(a, b, c, return_exceptions=True)
    asyncio.run(scenario())


def test_weixin_queue_waits_for_committed_predecessor_at_deadline(tmp_path):
    async def scenario():
        writing, commit = asyncio.Event(), asyncio.Event()

        async def durable(fn, *args, **kwargs):
            if fn == inbox.resolve and args[0] == "A":
                writing.set()
                await commit.wait()
            return fn(*args, **kwargs)

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, durable)
        ns["channel_approvals"].APPROVAL_SECONDS = 0.08
        a = ask("A")
        await _until_queue(lambda: "A" in ns["approval_deadlines"])
        b = ask("B")
        try:
            await _until_queue(lambda: any("后面还有 1 张待批" in t for t in texts))
            await asyncio.wait_for(writing.wait(), 1)
            assert not any("没等到回复" in t for t in texts)
            assert inbox.get("A").state == "pending" and not any("候选 B" in t for t in texts)
            assert "B" not in ns["approval_deadlines"]
            commit.set()
            with pytest.raises(ApprovalError) as exc:
                await a
            assert exc.value.code == "approval_timeout"
            assert sum("没等到回复" in t for t in texts) == 1
            await _until_queue(lambda: "B" in ns["approval_deadlines"])
            assert inbox.get("A").state == "timed_out"
            assert ns["resolve_tool_approval"]("B", "once") and await b == "once"
        finally:
            commit.set()
            for waiter in (a, b):
                waiter.cancel()
            await asyncio.gather(a, b, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["send_error", "lost_ack", "offline_at_head"])
@pytest.mark.parametrize("desktop_answers", [False, True], ids=["timeout_at_300", "allow_at_299"])
def test_failed_weixin_delivery_starts_desktop_deadline(tmp_path, monkeypatch, failure, desktop_answers):
    import httpx

    async def scenario():
        sending, finish_send = asyncio.Event(), asyncio.Event()
        phone, executions, grants = [], [], []

        async def before_ack(text):
            if "候选 B" in text:
                sending.set()
                if failure == "lost_ack":
                    phone.append(text)  # The peer accepted the card, but its HTTP response never arrived.
                await finish_send.wait()
                if failure == "lost_ack":
                    raise httpx.ReadTimeout("lost sendmessage response")
                raise httpx.ConnectError("sendmessage connection failed")

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, before_ack=before_ack)
        channel = ns["channel_manager_holder"]["manager"].approver("weixin")
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0
        monkeypatch.setattr(loop, "time", lambda: real_time() + offset)

        def execute():
            row = ApprovalInbox(inbox.path).get("B")
            executions.append((row.state, row.decision, row.decision_source))
            return "ok"

        registry = _registry({"request_id": "B", "approval_title": "候选 B", "choices": ["once", "deny"]},
                             ns["request_tool_approval"], None, grants, fn=execute)
        a = ask("A")
        await _until_queue(lambda: "A" in ns["approval_deadlines"])
        b = asyncio.create_task(registry.execute("timing_fixture", {}, call_id="call-B"))
        await _until_queue(lambda: "后面还有 1 张待批" in texts)
        c = ask("C")
        try:
            await _until_queue(lambda: "后面还有 2 张待批" in texts)
            offset += 240
            assert "B" not in ns["approval_deadlines"] and not sending.is_set()
            if failure == "offline_at_head":
                channel._state = "expired"  # An expired login can still hold the old account and client.
            failed_at = loop.time()
            assert ns["resolve_tool_approval"]("A", "once") and await a == "once"
            if failure != "offline_at_head":
                await asyncio.wait_for(sending.wait(), 1)
                offset += 17  # The send is still in flight.
                assert "B" not in ns["approval_deadlines"]
                failed_at = loop.time()
                finish_send.set()
            else:
                assert not sending.is_set()
            await _until_queue(lambda: "B" in ns["approval_deadlines"])
            cutoff = ns["approval_deadlines"]["B"]
            assert failed_at + 300 <= cutoff <= loop.time() + 300
            assert len(phone) == (1 if failure == "lost_ack" else 0)

            await _until_queue(lambda: "C" in ns["approval_deadlines"])
            if failure == "offline_at_head":
                # C reached the head while still offline and got its own desktop window.
                assert not any("候选 C" in text for text in texts)
                channel._state = "online"
                d = ask("D")
                await _until_queue(lambda: any("候选 D" in text for text in texts))
                assert ns["resolve_tool_approval"]("D", "deny") and await d == "deny"
            else:
                assert sum("候选 C" in text for text in texts) == 1
            assert ns["resolve_tool_approval"]("C", "deny") and await c == "deny"
            offset = cutoff - 1 - real_time()
            await asyncio.sleep(0)
            assert inbox.get("B").state == "pending" and not b.done() and not executions
            if desktop_answers:
                assert ns["resolve_tool_approval"]("B", "once", source="gui")
            else:
                offset = cutoff - real_time()
            result = await asyncio.wait_for(b, 1)
            row = inbox.get("B")
            if desktop_answers:
                assert not result["error"] and executions == [("approved", "once", "gui")]
                assert (row.state, row.decision, row.decision_source) == executions[0]
            else:
                assert result["code"] == result["error_type"] == "approval_timeout"
                assert (row.state, row.decision, row.decision_source) == ("timed_out", "", "timer")
                assert executions == [] and grants == []
        finally:
            finish_send.set()
            for task in (a, b, c):
                task.cancel()
            await asyncio.gather(a, b, c, return_exceptions=True)

    asyncio.run(scenario())


def test_unconfirmed_numbered_reply_leaves_the_desktop_card_pending(tmp_path):
    from agent.channels.weixin import WeixinError
    from weixin_fixture import OWNER

    async def scenario():
        sending, fail = asyncio.Event(), asyncio.Event()

        async def before_ack(text):
            if "候选 A" in text:
                sending.set()
                await fail.wait()
                raise WeixinError("fixture: sendmessage was not acknowledged")

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, before_ack=before_ack)
        a = ask("A")
        await asyncio.wait_for(sending.wait(), 1)
        b = ask("B")
        try:
            await _until_queue(lambda: inbox.get("B") is not None)
            channel = ns["channel_manager_holder"]["manager"].approver("weixin")
            fail.set()
            await _until_queue(lambda: "B" in ns["approval_deadlines"])
            # This word was written five seconds before B started sending.
            assert not await channel._answered_approval({"from_user_id": OWNER, "message_id": "before-B",
                "create_time_ms": 1799999995000, "item_list": [{"type": 1, "text_item": {"text": "好的"}}]})
            assert inbox.get("B").state == "pending" and "before-B" not in channel._seen
            assert ns["resolve_tool_approval"]("B", "once") and await b == "once"
            assert not a.done() and "A" in ns["approval_deadlines"] and inbox.get("A").state == "pending"
            assert not any("没等到回复" in t for t in texts)
            card_number = next(text for text in texts if "候选 A" in text).split("卡号 ")[1]
            assert await channel._answered_approval({"from_user_id": OWNER, "message_id": "unconfirmed-reply",
                "item_list": [{"type": 1, "text_item": {"text": f"同意 {card_number}"}}]})
            assert "请在桌面" in texts[-1] and inbox.get("A").state == "pending"
            assert ns["resolve_tool_approval"]("A", "deny") and await a == "deny"
        finally:
            fail.set()
            for waiter in (a, b):
                waiter.cancel()
            await asyncio.gather(a, b, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["weixin", "gui"])
@pytest.mark.parametrize("commit_result", ["accepted", "other_timeout", "other_desktop", "storage_error",
                                           "other_timeout_with_io_error"])
def test_plain_words_during_human_commit_are_chat_even_if_commit_loses(tmp_path, source, commit_result):
    import sqlite3
    from weixin_fixture import OWNER

    async def scenario():
        writing, release = asyncio.Event(), asyncio.Event()

        async def durable(fn, *args, **kwargs):
            if fn == inbox.resolve:
                writing.set()
                await release.wait()
                if commit_result == "storage_error":
                    raise sqlite3.OperationalError("fixture: commit failed")
                if commit_result in {"other_timeout", "other_timeout_with_io_error"}:
                    inbox.resolve("A", "", source="timer", timeout=True)
                    if commit_result == "other_timeout_with_io_error":
                        raise sqlite3.OperationalError("fixture: competing timeout committed during failed write")
                elif commit_result == "other_desktop":
                    inbox.resolve("A", "deny", source="gui")
            return fn(*args, **kwargs)

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, durable)
        channel = ns["channel_manager_holder"]["manager"].approver("weixin")
        def word(text, identifier):
            return {"from_user_id": OWNER, "message_id": identifier, "create_time_ms": 1800000005000,
                    "item_list": [{"type": 1, "text_item": {"text": text}}]}

        card = ask("A")
        await _until_queue(lambda: "A" in ns["approval_deadlines"])
        if source == "gui":
            assert ns["resolve_tool_approval"]("A", "once", source="gui")
        else:
            assert await channel._answered_approval(word("同意", "consent"))
        try:
            await asyncio.wait_for(writing.wait(), 1)
            for text in ("好的", "不"):
                assert not await channel._answered_approval(word(text, text))
                assert text not in channel._seen
            assert not ns["approval_audits"] and not any("这张审批已经结束" in text for text in texts)
        finally:
            release.set()
        if commit_result == "accepted":
            assert await card == "once" and inbox.get("A").state == "approved"
        else:
            with pytest.raises(ApprovalError) as error:
                await card
            storage_error = commit_result in {"storage_error", "other_timeout_with_io_error"}
            assert error.value.code == ("approval_storage_error" if storage_error else "approval_already_closed")
        timed_out = inbox.get("A").state == "timed_out"
        assert await channel._answered_approval(word("好的", "after-commit")) == timed_out
        await asyncio.gather(*ns["approval_audits"])

    asyncio.run(scenario())


def test_weixin_timeout_commit_failure_never_announces_expiry(tmp_path):
    import sqlite3

    async def scenario():
        async def fail_commit(fn, *args, **kwargs):
            if fn == inbox.resolve:
                raise sqlite3.OperationalError("fixture: failed timeout COMMIT")
            return fn(*args, **kwargs)

        ns, inbox, texts, ask = _weixin_queue_backend(tmp_path, fail_commit)
        ns["channel_approvals"].APPROVAL_SECONDS = 0.04
        with pytest.raises(ApprovalError) as error:
            await asyncio.wait_for(ask("A"), 1)
        assert error.value.code == "approval_storage_error" and inbox.get("A").state == "pending"
        assert any("候选 A" in text for text in texts)
        assert not any("没等到回复" in text for text in texts)

    asyncio.run(scenario())
