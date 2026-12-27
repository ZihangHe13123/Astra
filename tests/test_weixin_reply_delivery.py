"""A failed WeChat text delivery must never interrupt the agent or replay its tools."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from agent.channels.base import ChannelMessage
from agent.channels.router import AgentChannelRouter, active_channel, channel_session_name
from agent.channels.weixin import WeixinStore, _TYPING_STOP
from agent.runtime.context import AgentContext
from agent.runtime.llm import LLMConfig
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from test_weixin_channel import adapter, client, ilink as ilink_fixture, logged_in, until
from weixin_fixture import OWNER, STRANGER

ilink = ilink_fixture
REFUSED = {"ret": -2, "errmsg": "prepare failed"}


def accepted(server, recipient=OWNER):
    return [msg["item_list"][0]["text_item"]["text"] for msg, status in server.send_results
            if not status and msg["to_user_id"] == recipient]


@pytest.mark.parametrize("stage", ["tool", "stream"])
def test_stop_during_a_real_turn_keeps_an_unfinished_notice_and_never_delivers_partial_text(
        ilink, tmp_path, monkeypatch, stage):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "full")
    calls, archive = [], []

    async def scenario():
        entered = asyncio.Event()

        async def step():
            calls.append("step")
            entered.set()
            await asyncio.Event().wait()

        class Model:
            config = LLMConfig(model="fixture", base_url="http://localhost", context_limit=128000)

            async def chat_stream(self, messages, tools, **kwargs):
                calls.append("model")
                if stage == "tool":
                    yield {"type": "tool_calls", "content": "", "calls": [
                        {"id": "call-step", "name": "step", "arguments": "{}"}]}
                else:
                    yield {"type": "chunk", "content": "half of an answer"}
                    entered.set()
                    await asyncio.Event().wait()

        async def save(_session, role, text, **kwargs):
            archive.append((role, text))

        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        tasks = TaskStore(tmp_path / "tasks.db")
        registry = ToolRegistry()
        registry.register(ToolDef("step", "Fixture task", {"type": "object", "properties": {}}, step))
        agent = ReActAgent("channel", Model(), registry, system_prompt="system", task_store=tasks,
                           query_profile_enabled=False, timing_log_enabled=False)
        agent.context.set_session(str(tmp_path / "desktop.json"))
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path, tasks=tasks, archive=save)
        first = adapter(ilink, store, router.handle)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("unfinished work"))
            await asyncio.wait_for(entered.wait(), 10)
        finally:
            await first.stop()
        [task] = TaskStore(tmp_path / "tasks.db").list_tasks()
        assert task["status"] == "cancelled"
        assert archive == [("user", "unfinished work")]
        assert not accepted(ilink)
        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), router.handle)
        await second.start()
        try:
            await until(lambda: accepted(ilink) and not store.pending(), "unfinished notice after restart")
            [notice] = accepted(ilink)
            assert "还没处理完" in notice and "half of an answer" not in notice
            assert calls == (["model", "step"] if stage == "tool" else ["model"])
        finally:
            await second.stop()

    asyncio.run(scenario())


def test_a_cancelled_model_request_does_not_stop_the_online_weixin_inbox(ilink, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []

    class Model:
        config = LLMConfig(model="fixture", base_url="http://localhost", context_limit=128000)

        async def chat_stream(self, messages, tools, **kwargs):
            calls.append("model")
            if len(calls) == 1:
                yield {"type": "chunk", "content": "half of an answer"}
                # A child request can be cancelled without stopping the channel itself.
                child = asyncio.create_task(asyncio.Event().wait())
                child.cancel()
                await child
            yield {"type": "chunk", "content": "next answer"}
            yield {"type": "done", "content": "next answer"}

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        tasks = TaskStore(tmp_path / "tasks.db")
        agent = ReActAgent("channel", Model(), ToolRegistry(), system_prompt="system", task_store=tasks,
                           query_profile_enabled=False, timing_log_enabled=False)
        desktop = agent.context
        desktop.set_session(str(tmp_path / "desktop.json"))
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path, tasks=tasks)
        channel = adapter(ilink, store, router.handle)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("cancelled work", message_id="first"))
            await until(lambda: tasks.list_tasks() and tasks.list_tasks()[0]["status"] == "cancelled", "cancelled")
            ilink.inbound.put(ilink.text_message("next task", message_id="second"))
            await until(lambda: "next answer" in accepted(ilink) and not store.pending(), "next reply")
            notice, reply = accepted(ilink)
            assert "还没处理完" in notice and "half of an answer" not in notice
            assert reply == "next answer" and calls == ["model", "model"]
            assert sorted(t["status"] for t in TaskStore(tasks.path).list_tasks()) == ["cancelled", "completed"]
            assert agent.context is desktop and not router.turn_lock.locked()
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_midturn_refusals_preserve_all_tools_and_deliver_only_missing_text_after_restart(ilink, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "full")
    steps, archived = [], []

    class Model:
        config = LLMConfig(model="fixture", base_url="http://localhost", context_limit=128000)

        async def chat_stream(self, messages, tools, **kwargs):
            n = len(steps) + 1
            if n <= 5:
                text = f"phase-{n}"
                yield {"type": "chunk", "content": text}
                yield {"type": "tool_calls", "content": text, "calls": [
                    {"id": f"call-{n}", "name": "step", "arguments": json.dumps({"number": n})}]}
            else:
                yield {"type": "chunk", "content": "all done"}
                yield {"type": "done", "content": "all done"}

    def step(number):
        steps.append(number)
        return f"receipt-{number}"

    async def archive(_session, role, text, **kwargs):
        archived.append((role, text))

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        tasks = TaskStore(tmp_path / "tasks.db")
        registry = ToolRegistry()
        registry.register(ToolDef("step", "Record a fixture step",
                                  {"type": "object", "properties": {"number": {"type": "integer"}}}, step))
        agent = ReActAgent("channel", Model(), registry, system_prompt="system", task_store=tasks,
                           query_profile_enabled=False, timing_log_enabled=False)
        agent.context.set_session(str(tmp_path / "desktop.json"))
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path, tasks=tasks, archive=archive)
        first = adapter(ilink, store, router.handle)
        for answer in ({"ret": 0}, {"ret": 0}, REFUSED, REFUSED):
            ilink.send_answers.put(answer)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("do five things", context_token="old"))
            await until(lambda: tasks.list_tasks() and tasks.list_tasks()[0]["status"] != "running", "finished")
            assert steps == [1, 2, 3, 4, 5]
            assert tasks.list_tasks()[0]["status"] == "completed"
            await until(lambda: len(ilink.sent) == 4 and not first._busy, "retry refused")
            assert accepted(ilink) == ["phase-1", "phase-2"]
            assert "all done" in ilink.replies_to(OWNER)[3]
            delivery_status = first.status()["error"]
            assert "送达" in delivery_status and "all done" not in delivery_status and OWNER not in delivery_status
            assert archived == [("user", "do five things"), ("assistant", "phase-1phase-2phase-3phase-4phase-5all done")]
            session = channel_session_name(ChannelMessage("weixin", OWNER, OWNER, "", local_tools=True))
            history = SessionStore(tmp_path / f"{session}.json").load(readonly=True)["messages"]
            assert [m["tool_call_id"] for m in history if m["role"] == "tool"] == [f"call-{n}" for n in range(1, 6)]
            assert all(f'receipt-{n}' in str(history) for n in range(1, 6))
            assert history[-1]["content"] == "all done"
        finally:
            await first.stop()

        seen = []

        async def handler(message, _reply):
            seen.append(message.text)
            return f"answer {message.text}"

        second = adapter(ilink, store, handler, allow_users=(STRANGER,))
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("contact", sender=STRANGER))
            await until(lambda: accepted(ilink, STRANGER), "other contact")
            assert accepted(ilink, STRANGER) == ["answer contact"]
            assert len(ilink.sent) == 5
            ilink.inbound.put(ilink.text_message("owner", context_token="new"))
            await until(lambda: not store.pending() and seen == ["contact", "owner"], "remaining pieces")
            assert accepted(ilink) == ["phase-1", "phase-2", "phase-3\n\nphase-4\n\nphase-5\n\nall done", "answer owner"]
            assert ilink.sent[-2]["context_token"] == "new"
            assert second.status()["error"] == ""
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["refused", "connect", "unknown"])
def test_a_partially_sent_phase_only_retries_the_known_unsent_bubbles(ilink, tmp_path, monkeypatch, failure):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(_message, reply):
            await reply("first\nsecond\nthird")
            return "last"

        channel = adapter(ilink, store, handler)
        send = channel._send_piece
        attempts = []

        async def fail_second(client, account, to, piece):
            attempts.append(piece)
            if len(attempts) == 2:
                if failure == "refused":
                    ilink.send_answers.put(REFUSED)
                elif failure == "connect":
                    raise httpx.ConnectError("connection failed")
                else:
                    await send(client, account, to, piece)
                    raise httpx.ReadTimeout("transport lost the acknowledgement")
            return await send(client, account, to, piece)

        monkeypatch.setattr(channel, "_send_piece", fail_second)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("start"))
            await until(lambda: len(attempts) >= 2 and not channel._busy and not store.pending(), "reply completed")
            delivered = "\n".join(accepted(ilink))
            assert all(delivered.count(word) == 1 for word in ["first", "second", "third", "last"]), delivered
            assert ("无法确认" in delivered) == (failure == "unknown")
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_refused_reply_cannot_follow_a_change_of_owner(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        account, *_ = await logged_in(ilink, store)

        async def handler(message, _reply):
            return "old private result" if message.local_tools else "safe response"

        first = adapter(ilink, store, handler)
        for _ in range(2):
            ilink.send_answers.put(REFUSED)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("primary"))
            await until(lambda: ilink.sent and not first._busy, "first turn")
            assert len(ilink.sent) == 2 and store.pending()
        finally:
            await first.stop()
        # A stale sync snapshot from before a login change must not restore owner's data to a contact.
        previous = (store.root / "sync.json").read_bytes()
        store.save_account(replace(account, user_id=STRANGER))
        (store.root / "sync.json").write_bytes(previous)
        other = adapter(ilink, store, handler, allow_users=(OWNER,))
        await other.start()
        try:
            ilink.inbound.put(ilink.text_message("same contact"))
            await until(lambda: accepted(ilink) and not store.pending(), "new account")
            assert accepted(ilink) == ["safe response"]
        finally:
            await other.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_router_closes_the_stream_before_restoring_the_window_on_transport_failure(cancel, tmp_path, caplog):
    closed = []

    class Agent:
        context = AgentContext()
        llm = None

        async def reply_stream(self, msg):
            try:
                self.context.add_user(msg.get_text())
                yield {"type": "chunk", "content": "first"}
                yield {"type": "tool_calls", "calls": []}
                self.context.add_assistant("last")
                yield {"type": "chunk", "content": "last"}
            finally:
                closed.append(active_channel.get())

    async def scenario():
        attempted = []

        async def fail(text):
            attempted.append(text)
            if cancel:
                raise asyncio.CancelledError
            raise OSError("private-transport-detail")

        agent = Agent()
        original = agent.context
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)
        msg = ChannelMessage("weixin", OWNER, OWNER, "request", local_tools=True)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await router.handle(msg, fail)
        else:
            await router.handle(msg, fail)
            assert attempted == ["first", "last"]
            saved = SessionStore(tmp_path / f"{channel_session_name(msg)}.json").load(readonly=True)
            assert saved["messages"][-1]["content"] == "last"
        assert agent.context is original and active_channel.get() == ""
        assert closed == ["weixin"]
        assert "private-transport-detail" not in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize("first_refused", [False, True])
@pytest.mark.parametrize("via_router", [False, True])
def test_shutdown_after_dispatch_keeps_only_a_notice_and_the_unattempted_tail(
    ilink, tmp_path, monkeypatch, first_refused, via_router,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        arrivals, dispatched = [], asyncio.Event()
        first_part, last_part = "A" * 100, "B" * 40

        def answer(text):
            arrivals.append(text)
            return first_part + last_part if text == "first" else "fresh"

        class Agent:
            context = AgentContext()
            llm = None

            async def reply_stream(self, message):
                self.context.add_user(message.get_text())
                body = answer(message.get_text())
                self.context.add_assistant(body)
                yield {"type": "chunk", "content": body}

        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path)

        async def handler(message, reply):
            if via_router:
                return await router.handle(message, reply)
            return answer(message.text)

        first = adapter(ilink, store, handler, max_output_chars=100)
        send = first._send_piece

        async def lost_ack(*args):
            receipt = await send(*args)
            dispatched.set()
            await asyncio.Event().wait()
            return receipt

        monkeypatch.setattr(first, "_send_piece", lost_ack)
        if first_refused:
            ilink.send_answers.put(REFUSED)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await asyncio.wait_for(dispatched.wait(), 4)
        finally:
            await first.stop()
        assert accepted(ilink) == [first_part]
        if via_router:
            name = channel_session_name(ChannelMessage("weixin", OWNER, OWNER, "", local_tools=True))
            history = SessionStore(tmp_path / f"{name}.json").load(readonly=True)["messages"]
            assert history[-1]["content"] == first_part + last_part
        second = adapter(ilink, store, handler, max_output_chars=100)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("second"))
            await until(lambda: arrivals == ["first", "second"] and not store.pending(), "remaining tail")
            sent = accepted(ilink)
            assert sent[0] == first_part and "无法确认" in sent[1] and sent[2:] == [last_part, "fresh"]
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["save_failed", "temporarily_unreadable", "login_changed", "channel_off"])
@pytest.mark.parametrize("retry", [False, True])
def test_deferred_text_needs_both_a_saved_claim_and_current_authority(ilink, tmp_path, monkeypatch, fault, retry):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        account, *_ = await logged_in(ilink, store)

        async def handler(message, _reply):
            return f"reply {message.text}"

        channel = adapter(ilink, store, handler)
        save = store.save_sync
        attempted = False

        def interfere(cursor, pending, *args):
            nonlocal attempted
            # Test the reservation before first dispatch and after an explicit rejection separately.
            if not attempted and (not retry or ilink.sent) and any(
                "无法确认" in str(entry.get("reply")) for entry in pending
            ):
                attempted = True
                if fault == "save_failed":
                    raise OSError("temporarily unavailable")
                ok = save(cursor, pending, *args)
                if fault == "temporarily_unreadable":
                    monkeypatch.setattr(store, "account", lambda: None)
                elif fault == "login_changed":
                    store.save_account(replace(account, account_id="another-login"))
                else:
                    channel._settings = lambda: replace(channel.config, enabled=False)
                return ok
            return save(cursor, pending, *args)

        monkeypatch.setattr(store, "save_sync", interfere)
        if retry:
            ilink.send_answers.put(REFUSED)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(lambda: attempted and not channel._busy, "delivery reservation")
            assert not accepted(ilink)
            assert len(ilink.sent) == int(retry)
            if fault in {"save_failed", "temporarily_unreadable"}:
                monkeypatch.setattr(store, "account", lambda: account)
                assert store.pending()
                ilink.inbound.put(ilink.text_message("second"))
                await until(lambda: len(accepted(ilink)) == 2 and not store.pending(), "deferred result delivered")
                assert accepted(ilink) == ["reply first", "reply second"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("refusals", [0, 2])
def test_stop_during_typing_cleanup_never_turns_a_completed_answer_into_an_unfinished_one(
    ilink, tmp_path, monkeypatch, refusals,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen = []

        async def handler(message, reply):
            seen.append(message.text)
            if message.text == "first":
                await reply("progress")
                return "final result"
            return "next answer"

        first = adapter(ilink, store, handler)
        entered, release = asyncio.Event(), asyncio.Event()
        typing = first._typing

        async def hold_stop(to, status):
            if status == _TYPING_STOP:
                entered.set()
                await release.wait()
            else:
                await typing(to, status)

        monkeypatch.setattr(first, "_typing", hold_stop)
        for _ in range(refusals):
            ilink.send_answers.put(REFUSED)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await asyncio.wait_for(entered.wait(), 4)
        finally:
            await first.stop()
            release.set()
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("next"))
            await until(lambda: not store.pending() and seen == ["first", "next"], "both handled once")
            delivered = " ".join(accepted(ilink))
            assert all(delivered.count(part) == 1 for part in ("progress", "final result", "next answer"))
            assert "还没处理完" not in delivered
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("same_adapter", [True, False])
def test_receiving_a_message_while_an_older_reply_is_owed_does_not_claim_it_early(
    ilink, tmp_path, monkeypatch, same_adapter,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen = []

        async def handler(message, _reply):
            seen.append(message.text)
            return "answer " + message.text

        first = adapter(ilink, store, handler)
        entered = asyncio.Event()
        send = first._send_piece

        async def lose_receipt(*args):
            await send(*args)
            entered.set()
            await asyncio.Event().wait()

        for _ in range(2):
            ilink.send_answers.put(REFUSED)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(lambda: len(ilink.sent) == 2 and not first._busy, "first deferred")
            monkeypatch.setattr(first, "_send_piece", lose_receipt)
            ilink.inbound.put(ilink.text_message("second"))
            await asyncio.wait_for(entered.wait(), 4)
        finally:
            await first.stop()
        assert not store.pending()[-1]["started"]
        if same_adapter:
            monkeypatch.setattr(first, "_send_piece", send)
            first._client = client(ilink)
            other = first
        else:
            other = adapter(ilink, store, handler)
        await other.start()
        try:
            ilink.inbound.put(ilink.text_message("third"))
            await until(lambda: not store.pending() and "third" in seen, "all handled")
            assert seen == ["first", "second", "third"]
            assert accepted(ilink).count("answer first") == 1
            assert accepted(ilink)[-2:] == ["answer second", "answer third"]
        finally:
            await other.stop()

    asyncio.run(scenario())


def test_a_failed_start_record_cannot_run_the_same_turn_twice_across_handover(ilink, tmp_path, monkeypatch):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        save, failed = store.save_sync, False
        seen = []

        def fail_first_start(cursor, pending, *args):
            nonlocal failed
            if not failed and any(item.get("started") for item in pending):
                failed = True
                raise OSError("temporary write failure")
            return save(cursor, pending, *args)

        monkeypatch.setattr(store, "save_sync", fail_first_start)

        async def handler(message, _reply):
            seen.append(message.text)
            if len(seen) == 1:
                await asyncio.Event().wait()
            return "ok"

        first = adapter(ilink, store, handler)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(lambda: len(seen) == 1, "work began after a transient write failure")
            assert failed
        finally:
            await first.stop()
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("second"))
            await until(lambda: "second" in seen and not store.pending(), "both requests accounted for")
            assert seen == ["first", "second"]
            assert "还没处理完" in accepted(ilink)[0]
        finally:
            await second.stop()

    asyncio.run(scenario())


def test_redelivered_input_cannot_repeat_a_completed_turn_awaiting_its_reply(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen = []

        async def handler(message, _reply):
            seen.append(message.text)
            return "answer " + message.text

        original = ilink.text_message("first", message_id="same-id")
        first = adapter(ilink, store, handler)
        for _ in range(2):
            ilink.send_answers.put(REFUSED)
        await first.start()
        try:
            ilink.inbound.put(original)
            await until(lambda: len(ilink.sent) == 2 and not first._busy, "reply waiting")
        finally:
            await first.stop()
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            ilink.inbound.put(original)
            ilink.inbound.put(ilink.text_message("second", context_token="next"))
            await until(lambda: "second" in seen and not store.pending(), "redelivery skipped")
            assert seen == ["first", "second"]
            assert accepted(ilink) == ["answer first", "answer second"]
            assert ilink.sent[-2]["context_token"] == "next"
        finally:
            await second.stop()

    asyncio.run(scenario())


def test_shutdown_while_a_start_record_is_blocked_leaves_the_request_unstarted(ilink, tmp_path, monkeypatch):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        save, failures = store.save_sync, []
        seen = []

        def hold_start(cursor, pending, *args):
            if any(item.get("started") for item in pending):
                failures.append(True)
                raise OSError("write unavailable")
            return save(cursor, pending, *args)

        async def handler(message, _reply):
            seen.append(message.text)
            return "answer " + message.text

        monkeypatch.setattr(store, "save_sync", hold_start)
        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(lambda: len(failures) >= 2, "start record retried")
            assert seen == [] and "保存" in channel.status()["error"]
        finally:
            await channel.stop()
        assert not store.pending()[0]["started"]
        monkeypatch.setattr(store, "save_sync", save)
        channel._client = client(ilink)
        await channel.start()
        try:
            await until(lambda: accepted(ilink) and not store.pending(), "resumed with working storage")
            assert seen == ["first"]
            assert accepted(ilink) == ["answer first"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("when", ["before_dispatch", "after_refusal"])
def test_a_transient_save_failure_cannot_lose_a_known_unsent_final_reply_at_handover(
    ilink, tmp_path, monkeypatch, when,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        save, failures, seen = store.save_sync, [], []

        def fail_save(cursor, pending, *args):
            if (when == "before_dispatch" or ilink.sent) and any(item.get("reply") for item in pending):
                failures.append(True)
                raise OSError("write unavailable")
            return save(cursor, pending, *args)

        async def handler(message, _reply):
            seen.append(message.text)
            return "answer " + message.text

        monkeypatch.setattr(store, "save_sync", fail_save)
        if when == "after_refusal":
            ilink.send_answers.put(REFUSED)
        first = adapter(ilink, store, handler)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(lambda: failures and not first._busy, "reply deferred during write failure")
            assert not accepted(ilink)
        finally:
            monkeypatch.setattr(store, "save_sync", save)
            await first.stop()
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("second"))
            await until(lambda: "second" in seen and not store.pending(), "both delivered")
            assert seen == ["first", "second"]
            assert accepted(ilink) == ["answer first", "answer second"]
        finally:
            await second.stop()

    asyncio.run(scenario())


def test_a_lost_progress_receipt_followed_by_repeat_refusals_keeps_one_notice(ilink, tmp_path, monkeypatch):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen = []

        async def handler(message, reply):
            seen.append(message.text)
            if message.text == "work":
                await reply("uncertain piece")
                await reply("known missing")
                return "finished"
            return message.text

        first = adapter(ilink, store, handler)
        send = first._send_piece

        async def lose_one_receipt(client, account, to, piece):
            receipt = await send(client, account, to, piece)
            if piece == "uncertain piece":
                ilink.send_answers.put(REFUSED)
                raise httpx.ReadTimeout("acknowledgement lost")
            return receipt

        monkeypatch.setattr(first, "_send_piece", lose_one_receipt)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("work"))
            await until(lambda: len(ilink.sent) == 2 and not first._busy, "first refusal")
            saved = store.pending()[0]["reply"]
            assert "".join(saved).count("无法确认") == 1
            assert "uncertain piece" not in "".join(saved)
            for n in range(4):
                ilink.send_answers.put(REFUSED)
                ilink.inbound.put(ilink.text_message(f"new {n}"))
                await until(lambda count=n + 2: len(accepted(ilink)) == count and not first._busy, "new turn completed")
                assert store.pending()[0]["reply"] == saved
        finally:
            await first.stop()
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("last"))
            await until(lambda: "last" in accepted(ilink) and not store.pending(), "old reply delivered")
            delivered = "\n".join(accepted(ilink))
            for phrase in ("uncertain piece", "无法确认", "known missing", "finished", "last"):
                assert delivered.count(phrase) == 1
            assert seen == ["work", "new 0", "new 1", "new 2", "new 3", "last"]
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["claim", "reservation"])
def test_stop_while_confirming_storage_carries_over_work_that_never_dispatched(
    ilink, tmp_path, monkeypatch, stage,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        entered = asyncio.Event()
        seen = []

        async def handler(message, _reply):
            seen.append(message.text)
            return "answer " + message.text

        first = adapter(ilink, store, handler)
        save = first._save_pending

        async def pause_before_confirmation():
            result = await save()
            if not entered.is_set() and first._pending:
                entry = first._pending[0]
                claimed = entry.get("started") and "reply" not in entry
                reserved = "无法确认" in str(entry.get("reply"))
                if (stage == "claim" and claimed) or (stage == "reservation" and reserved):
                    entered.set()
                    await asyncio.Event().wait()
            return result

        monkeypatch.setattr(first, "_save_pending", pause_before_confirmation)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await asyncio.wait_for(entered.wait(), 4)
        finally:
            await first.stop()
        assert not ilink.sent
        assert seen == ([] if stage == "claim" else ["first"])
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("second"))
            await until(lambda: "second" in seen and not store.pending(), "both delivered")
            assert seen == ["first", "second"]
            assert accepted(ilink) == ["answer first", "answer second"]
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("final", ["answer first", ""])
def test_shutdown_between_a_completed_turn_and_a_concurrent_inbox_save_preserves_both(
    ilink, tmp_path, monkeypatch, final,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        writing, completed = asyncio.Event(), asyncio.Event()
        seen = []

        async def handler(message, _reply):
            seen.append(message.text)
            if message.text == "first":
                await writing.wait()
                completed.set()
                return final
            return "answer " + message.text

        first = adapter(ilink, store, handler)
        save = first._save_pending

        async def pause_second_input():
            result = await save()
            if not writing.is_set() and len(first._pending) == 2:
                writing.set()
                await asyncio.Event().wait()
            return result

        monkeypatch.setattr(first, "_save_pending", pause_second_input)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(lambda: seen == ["first"], "first started")
            ilink.inbound.put(ilink.text_message("second"))
            await asyncio.wait_for(completed.wait(), 4)
        finally:
            await first.stop()
        assert not ilink.sent
        second = adapter(ilink, store, handler)
        await second.start()
        try:
            await until(lambda: "second" in seen and not store.pending(), "both delivered")
            assert seen == ["first", "second"]
            assert accepted(ilink) == ([final] if final else []) + ["answer second"]
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["start", "archive", "finish"])
def test_stopping_a_channel_during_a_task_write_restores_the_window_and_keeps_the_answer(
    ilink, tmp_path, stage,
):
    import threading

    from agent.channels.config import ChannelsConfig
    from agent.channels.manager import ChannelManager

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        entered, release = threading.Event(), threading.Event()
        inputs = []
        worker = None

        class Journal(TaskStore):
            def start_run(self, *args, **kwargs):
                row = super().start_run(*args, **kwargs)
                if stage == "start":
                    entered.set()
                    assert release.wait(6)
                return row

            def finish_run(self, *args, **kwargs):
                if stage == "finish":
                    entered.set()
                    assert release.wait(6)
                super().finish_run(*args, **kwargs)

        async def archive(_session, role, _text, **kwargs):
            if stage == "archive" and role == "assistant":
                entered.set()
                await asyncio.Event().wait()

        class Agent:
            context = AgentContext()
            llm = object()
            minimal_mode = True

            async def reply_stream(self, msg):
                inputs.append(msg.get_text())
                self.context.add_user(msg.get_text())
                self.context.add_assistant("saved answer")
                yield {"type": "chunk", "content": "saved answer"}

        agent = Agent()
        window, model = agent.context, agent.llm
        tasks = Journal(tmp_path / "tasks.db")
        router = AgentChannelRouter(
            agent, asyncio.Lock(), tmp_path, tasks=tasks, archive=archive,
            model_for=lambda _: object(), work_settings=lambda: {"minimal_mode": False},
        )

        async def handle(message, reply):
            nonlocal worker
            worker = asyncio.current_task()
            return await router.handle(message, reply)

        first = adapter(ilink, store, handle)
        manager = ChannelManager(ChannelsConfig(), handle, adapters=[first])
        await manager.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await until(entered.is_set, "task persistence started")
            stopping = asyncio.create_task(manager.stop())
            await until(lambda: worker.cancelling(), "delivery worker asked to stop")
            worker.cancel()
            await asyncio.sleep(0)
            worker.cancel()
            release.set()
            await asyncio.wait_for(stopping, 5)
        finally:
            release.set()
            await manager.stop()
        assert agent.context is window and agent.llm is model and agent.minimal_mode
        assert not router.borrower and not router.turn_lock.locked()
        assert not ilink.sent
        [task] = TaskStore(tasks.path).list_tasks()
        assert task["status"] == ("cancelled" if stage == "start" else "completed")
        assert inputs == ([] if stage == "start" else ["first"])
        if stage != "start":
            assert store.pending()[0]["reply"] == ["saved answer"]

        async def answer(message, _reply):
            inputs.append(message.text)
            return "next answer"

        second = adapter(ilink, store, answer)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("next"))
            await until(lambda: "next" in inputs and not store.pending(), "the next person-facing reply")
            assert inputs == (["next"] if stage == "start" else ["first", "next"])
            if stage == "start":
                assert "还没处理完" in accepted(ilink)[0]
            else:
                assert accepted(ilink) == ["saved answer", "next answer"]
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("arrival", ["batch", "during_work", "saved_inbox"])
def test_retransmission_waiting_behind_another_turn_cannot_run_after_handover(ilink, tmp_path, arrival):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen = []

        async def handle(msg, _reply):
            seen.append(msg.text)
            if msg.text == "hold":
                await asyncio.Event().wait()
            return "done " + msg.text

        first = ilink.text_message("first", message_id="same")
        hold = ilink.text_message("hold")
        batch = [first, hold, first]
        if arrival == "saved_inbox":
            epoch, _, _ = store.claim_sync()
            assert store.save_sync("cursor-0", [{"message": m, "started": False} for m in batch], epoch)
        elif arrival == "batch":
            ilink.update_answers.put({"ret": 0, "msgs": batch, "get_updates_buf": "cursor-0"})
        else:
            ilink.inbound.put(first)
            ilink.inbound.put(hold)

        channel = adapter(ilink, store, handle)
        await channel.start()
        try:
            await until(lambda: "hold" in seen, "first completed and the next task active")
            assert accepted(ilink) == ["done first"]
            if arrival == "during_work":
                ilink.inbound.put(first)
                await until(lambda: store.sync_buf() == "cursor-3", "duplicate received during another turn")
        finally:
            await channel.stop()

        resumed = adapter(ilink, store, handle)
        await resumed.start()
        try:
            ilink.inbound.put(ilink.text_message("last"))
            await until(lambda: "last" in seen and not store.pending(), "resumed and caught up")
            assert seen == ["first", "hold", "last"]
            assert accepted(ilink).count("done first") == 1
        finally:
            await resumed.stop()

    asyncio.run(scenario())


def test_reused_channel_deduplicates_only_nonempty_ids_within_the_same_login(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        account, *_ = await logged_in(ilink, store)
        seen = []

        async def handle(msg, _reply):
            seen.append(msg.text)
            return "done"

        channel = adapter(ilink, store, handle)
        first = ilink.text_message("first", message_id="same")
        blank = {**ilink.text_message("blank"), "message_id": ""}
        batch = [first, blank, first, blank]
        ilink.update_answers.put({"ret": 0, "msgs": batch, "get_updates_buf": "cursor-0"})
        await channel.start()
        try:
            await until(lambda: seen and not store.pending(), "first batch delivered")
            assert seen == ["first", "blank", "blank"]
        finally:
            await channel.stop()

        store.save_account(replace(account, account_id="another-account"))
        channel._client = client(ilink)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("other", message_id="same"))
            ilink.inbound.put(ilink.text_message("last"))
            await until(lambda: "last" in seen and not store.pending(), "new login")
            assert seen[-2:] == ["other", "last"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("stop_at", ["rate_limit_wait", "retry_in_flight", "between_bubbles"])
def test_stop_retries_only_a_piece_proven_unsent_before_the_next_attempt(
    ilink, tmp_path, monkeypatch, stop_at,
):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        prefix, tail = "A" * 100, "B" * 40
        seen = []

        async def answer(message, _reply):
            seen.append(message.text)
            return prefix + tail if message.text == "first" else "next answer"

        first = adapter(ilink, store, answer, max_output_chars=100)
        entered = asyncio.Event()
        send = first._client.send_items

        async def observe(*args, **kwargs):
            receipt = await send(*args, **kwargs)
            if stop_at == "rate_limit_wait" and receipt.get("ret") == -2:
                entered.set()
            if stop_at == "retry_in_flight" and not receipt.get("ret"):
                entered.set()
                await asyncio.Event().wait()
            return receipt

        def pause(_piece):
            entered.set()
            return 5.0

        if stop_at == "between_bubbles":
            monkeypatch.setattr(first, "_pause", pause)
        else:
            ilink.send_answers.put({"ret": -2, "errmsg": "frequency limit"})
        monkeypatch.setattr(first._client, "send_items", observe)
        await first.start()
        try:
            ilink.inbound.put(ilink.text_message("first"))
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            await first.stop()
        assert accepted(ilink) == ([] if stop_at == "rate_limit_wait" else [prefix])
        second = adapter(ilink, store, answer, max_output_chars=100)
        await second.start()
        try:
            ilink.inbound.put(ilink.text_message("next", context_token="fresh"))
            await until(lambda: "next" in seen and not store.pending(), "all confirmed or unattempted pieces")
            assert seen == ["first", "next"]
            delivered = accepted(ilink)
            assert [text for text in delivered if "无法确认" not in text] == [prefix, tail, "next answer"]
            assert sum("无法确认" in text for text in delivered) == int(stop_at == "retry_in_flight")
        finally:
            await second.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("attachment", [False, True])
def test_job_reopens_only_the_rejected_piece_after_stop_during_rate_limit_wait(
    ilink, tmp_path, monkeypatch, attachment,
):
    from unittest.mock import AsyncMock

    from agent.channels.base import FilePolicy
    from agent.runtime.jobs.store import JobStore
    from test_jobs_delivery import at, finish, reminder

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        channel = adapter(ilink, store, AsyncMock())
        jobs = JobStore(tmp_path / "jobs")
        root = tmp_path.resolve()
        note = root / "note.txt"
        note.write_text("fixture", encoding="utf-8")
        policy = FilePolicy(True, (OWNER,), (str(root),), 1024)
        now = at("2026-11-18T12:01")
        reminder(jobs, root, next_at=now, targets=["weixin"], attachments=[note.name] if attachment else [])
        run = finish(jobs, now, output="Job complete")
        rejected = asyncio.Event()
        send = channel._client.send_items

        async def observe(*args, **kwargs):
            receipt = await send(*args, **kwargs)
            if receipt.get("ret") == -2:
                rejected.set()
            return receipt

        async def deliver():
            await channel.send_job_text(OWNER, "Job complete", JobStore(jobs.home), run["id"],
                                        file_policy=lambda: policy)

        if attachment:
            ilink.send_answers.put({"ret": 0})
        ilink.send_answers.put({"ret": -2, "errmsg": "frequency limit"})
        monkeypatch.setattr(channel._client, "send_items", observe)
        await channel.start()
        try:
            await until(lambda: channel.running, "logged in")
            pending = asyncio.create_task(deliver())
            await asyncio.wait_for(rejected.wait(), 5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            await deliver()
            kinds = [msg["item_list"][0]["type"] for msg, status in ilink.send_results if not status]
            assert kinds == ([1, 4] if attachment else [1])
        finally:
            await channel.stop()

    asyncio.run(scenario())
