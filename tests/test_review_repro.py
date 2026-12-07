"""Claude's approval review reproductions, using temporary iLink, model, and backend fixtures.

Each test asserts the behaviour the person expects. A failure on abc15f029 is the reproduction.
"""

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent.channels.approvals import ChatApprovalOutcome, await_chat_approval
from agent.channels.weixin import WeixinAccount, WeixinStore
from agent.runtime.approval_inbox import ApprovalError, ApprovalInbox
from test_approval_lifecycle import BOOTSTRAP, invocations
from test_backend_task_protocol import _ApprovalOpenAIHandler, _start_question_protocol_backend, _stop_protocol_backend
from test_weixin_channel import adapter, logged_in, until
from weixin_fixture import BOT_ID, BOT_TOKEN, OWNER, FakeIlink

CLOSED = "这张审批已经结束"


@pytest.fixture
def ilink():
    fake = FakeIlink()
    try:
        with fake.host_clock():
            yield fake
    finally:
        fake.close()


class Card:
    """await_chat_approval wired the way backend.request_tool_approval wires it (commit, then state, then future)."""

    def __init__(self, channel, message, title, *, timeout, late, commit_delay=0.01):
        loop = asyncio.get_running_loop()
        self.future = loop.create_future()
        self.outcome = ChatApprovalOutcome()
        self.resolving = None

        def resolve(choice, expired=False):
            if self.future.done() or self.resolving is not None:
                return False

            async def commit():
                await asyncio.sleep(commit_delay)  # durable_io(inbox.resolve)
                if self.future.done():
                    return
                if expired:
                    self.outcome.state = "timed_out"
                    self.future.set_exception(ApprovalError("approval_timeout"))
                else:
                    self.outcome.state = "denied" if choice == "deny" else "approved"
                    self.future.set_result(choice)

            self.resolving = asyncio.create_task(commit())
            return True

        self.resolve = resolve

        async def run():
            try:
                return await await_chat_approval(
                    channel, message, {"approval_title": title}, self.future, resolve,
                    deadline=loop.time() + timeout, timeout=timeout, outcome=self.outcome,
                    expire=lambda: resolve("", expired=True), resolve_delivery=lambda c, _i: resolve(c),
                    reject_late=lambda c, i: late.append((title, c, i)))
            except asyncio.CancelledError:
                if not self.outcome.state:  # backend: inbox.cancel committed
                    self.outcome.state = "cancelled"
                raise

        self.task = asyncio.create_task(run())


def batch(fake, *messages):
    """One getupdates answer carrying several messages, as iLink does when they queue up."""
    fake.update_answers.put({"ret": 0, "msgs": list(messages), "get_updates_buf": f"cursor-{fake._cursor}",
                             "longpolling_timeout_ms": 500})


async def wait_for_card_ack(channel, ilink, title):
    def acknowledged():
        offer = channel._approvals.get(OWNER)
        return (offer and offer.owner and offer.owner.delivered
                and any(title in text for text in ilink.replies_to(OWNER)))

    await until(acknowledged, f"{title} acknowledged")


# ---------------------------------------------------------------- Problem 1 (adapter level)

@pytest.mark.parametrize("ending", ["weixin-once", "weixin-deny", "desktop-once", "weixin-once-same-batch",
                                    "timeout", "cancel"])
def test_p1_plain_reply_after_card_ends_reaches_chat(ilink, tmp_path, ending):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, late, cards = [], [], {}

        async def handle(message, _reply):
            turns.append(message.text)
            if message.text == "开始":
                card = cards["A"] = Card(channel, message, "审批 A", timeout=0.8 if ending == "timeout" else 10,
                                         late=late)
                try:
                    await card.task
                except (ApprovalError, asyncio.CancelledError):
                    pass
            return "saved"

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            ilink.inbound.put(ilink.text_message("开始"))
            await wait_for_card_ack(channel, ilink, "审批 A")
            if ending in {"weixin-once", "weixin-deny"}:
                ilink.inbound.put(ilink.text_message("同意" if ending == "weixin-once" else "拒绝"))
            elif ending == "desktop-once":
                cards["A"].resolve("once")
            elif ending == "cancel":
                cards["A"].task.cancel()
            if ending == "weixin-once-same-batch":
                batch(ilink, ilink.text_message("同意"), ilink.text_message("好的", message_id="chat-1"))
            await until(lambda: cards["A"].task.done(), "card A ended", timeout=8)
            await until(lambda: "saved" in ilink.replies_to(OWNER), "turn finished")
            if ending != "weixin-once-same-batch":
                ilink.inbound.put(ilink.text_message("好的", message_id="chat-1"))
            await until(lambda: "好的" in turns or any(CLOSED in t for t in ilink.replies_to(OWNER)),
                        "reply routed")
            await asyncio.sleep(0.3)
            return turns, late, cards["A"].outcome.state, ilink.replies_to(OWNER)
        finally:
            await channel.stop()

    turns, late, state, replies = asyncio.run(scenario())
    assert "好的" in turns and not late and not any(CLOSED in t for t in replies), (
        f"swallowed after A ended as {state!r}: late={late} replies={replies}")


def test_p1_reply_written_after_human_approval_but_before_next_card_is_swallowed(ilink, tmp_path):
    """A approved by a human; B registered; a "好的" created after A's approval but before B's send."""
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, late, cards = [], [], {}
        go_b = asyncio.Event()

        async def handle(message, _reply):
            turns.append(message.text)
            if message.text == "开始":
                a = cards["A"] = Card(channel, message, "审批 A", timeout=10, late=late)
                await a.task
                await go_b.wait()
                b = cards["B"] = Card(channel, message, "审批 B", timeout=10, late=late)
                try:
                    await b.task
                except (ApprovalError, asyncio.CancelledError):
                    pass
            return "saved"

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            ilink.inbound.put(ilink.text_message("开始"))
            await wait_for_card_ack(channel, ilink, "审批 A")
            ilink.inbound.put(ilink.text_message("同意"))
            await until(lambda: "A" in cards and cards["A"].task.done(), "A approved in WeChat")
            chat = ilink.text_message("好的", message_id="chat-after-A")  # written now ...
            ilink.clock_ms += 3000
            go_b.set()                                                     # ... B is sent later
            await until(lambda: any("审批 B" in t for t in ilink.replies_to(OWNER)), "card B visible")
            ilink.inbound.put(chat)                                        # delivered while B is pending
            # The current chat worker is waiting for B. Observe the normal chat
            # queue first, release B, then verify the actual turn and its audit.
            await until(lambda: any(e["message"].get("message_id") == "chat-after-A" for e in store.pending())
                        or any(CLOSED in t for t in ilink.replies_to(OWNER)), "routed")
            state_a = cards["A"].outcome.state
            cards["B"].resolve("deny")
            await until(lambda: "好的" in turns or any(CLOSED in t for t in ilink.replies_to(OWNER)), "turn finished")
            await asyncio.sleep(0.2)
            return turns, late, state_a, ilink.replies_to(OWNER)
        finally:
            await channel.stop()

    turns, late, state_a, replies = asyncio.run(scenario())
    assert state_a == "approved"
    assert "好的" in turns and not late, f"A was approved by a human, yet late={late} replies={replies}"


# ---------------------------------------------------------------- Problem 2 (adapter level)

@pytest.mark.parametrize("first", ["weixin-once", "desktop-once", "timeout", "concurrent"])
def test_p2_second_card_reaches_wechat(ilink, tmp_path, first):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        late, cards = [], {}

        async def handle(message, _reply):
            if message.text != "开始":
                return ""
            a = cards["A"] = Card(channel, message, "审批 A", timeout=0.8 if first == "timeout" else 10, late=late)
            if first == "concurrent":  # e.g. two overlapping calls or a delegate in the same chat
                cards["B"] = Card(channel, message, "审批 B", timeout=3, late=late)
            try:
                await a.task
            except ApprovalError:
                pass
            if first != "concurrent":
                cards["B"] = Card(channel, message, "审批 B", timeout=3, late=late)
            try:
                await cards["B"].task
            except ApprovalError:
                pass
            return "saved"

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            ilink.inbound.put(ilink.text_message("开始"))
            await wait_for_card_ack(channel, ilink, "审批 A")
            if first in {"weixin-once", "concurrent"}:
                ilink.inbound.put(ilink.text_message("同意"))
            elif first == "desktop-once":
                cards["A"].resolve("once")
            await until(lambda: cards["A"].task.done(), "A ended", timeout=8)
            try:
                await until(lambda: any("审批 B" in t for t in ilink.replies_to(OWNER)), "card B visible", timeout=4)
            except AssertionError:
                pass
            delivered = any("审批 B" in t for t in ilink.replies_to(OWNER))
            if "B" in cards and not cards["B"].task.done():
                cards["B"].resolve("deny")
            await until(lambda: ilink.replies_to(OWNER).count("saved") == 1, "turn finished", timeout=8)
            return delivered, cards["B"].outcome.state, ilink.replies_to(OWNER)
        finally:
            await channel.stop()

    delivered, state_b, replies = asyncio.run(scenario())
    assert delivered, f"card B never reached WeChat (B ended as {state_b!r}); WeChat saw {replies}"


# ---------------------------------------------------------------- real backend (SQLite, registry, router)

class _Scripted(_ApprovalOpenAIHandler):
    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        users = [m.get("content") for m in body.get("messages", []) if m.get("role") == "user"]
        self.server.user_texts.append(users[-1] if users else None)
        number = self.server.call_number = self.server.call_number + 1
        base = {"id": f"chatcmpl-review-{number}", "object": "chat.completion.chunk", "created": int(time.time()),
                "model": "Qwen3.6-35B-A3B"}
        step = self.server.script[number - 1] if number <= len(self.server.script) else ()
        if step:
            calls = []
            for i, (call_id, name, *tool) in enumerate(step):
                tool_name, args = (tool[0], tool[1]) if tool else (
                    "write_file", {"path": str(self.server.root / name), "content": "x"})
                calls.append({"index": i, "id": call_id, "type": "function",
                              "function": {"name": tool_name, "arguments": json.dumps(args)}})
            self._sse([{**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": calls},
                                             "finish_reason": None}]},
                       {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}])
        else:
            self._sse([{**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "saved"},
                                             "finish_reason": None}]},
                       {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}])


@contextmanager
def scripted_backend(root, script, *, channel_timeout=15):
    state, workspace = root / "state", root / "project"
    workspace.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Scripted)
    server.call_number, server.script, server.root, server.user_texts = 0, script, workspace, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ilink = FakeIlink()
    proc = None
    try:
        WeixinStore(state / "channels" / "weixin").save_account(WeixinAccount(BOT_ID, BOT_TOKEN, ilink.base, OWNER))
        config = root / "channels.json"
        config.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False}}))
        env = {"ASTRA_HOME": str(state), "TEST_APPROVAL_TRACE": str(root / "invocations.jsonl"),
               "AGENT_TOOL_POLICY": "locked", "TEST_APPROVAL_GRANTS": str(root / "grants.txt"),
               "ASTRA_UI_SURFACE": "gui", "ASTRA_CHANNEL_CONFIG": str(config), "ASTRA_WEIXIN_BASE_URL": ilink.base,
               "ASTRA_WEIXIN_CDN_URL": ilink.cdn, "TEST_APPROVAL_SECONDS": str(channel_timeout)}
        proc, _, seen, wait = _start_question_protocol_backend(root, server.server_port, "review_fixture",
                                                               env_overrides=env, workdir=workspace,
                                                               bootstrap_code=ilink.clock_bootstrap(root / "ilink-clock") + BOOTSTRAP)
        wait(lambda e: e.get("type") == "model_info", timeout=35)
        ilink.inbound.put(ilink.text_message("write the fixture", context_token="fixture", message_id="req"))
        yield SimpleNamespace(proc=proc, wait=wait, seen=seen, ilink=ilink, server=server, db=root / "approvals.db",
                              trace=root / "invocations.jsonl", workspace=workspace)
    finally:
        if proc:
            _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
        ilink.close()


def _wait_chat(run, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate(run.ilink.replies_to(OWNER)):
        assert time.monotonic() < deadline, f"WeChat saw {run.ilink.replies_to(OWNER)}"
        time.sleep(0.02)


def _cards(run):
    return sum("需要你批准" in text for text in run.ilink.replies_to(OWNER))


def _wait_first_card_ack(run):
    def acknowledged(event):
        return event.get("type") == "fixture_offer_delivered"

    if not any(acknowledged(event) for event in run.seen):
        run.wait(acknowledged)


def test_real_backend_p1_ok_right_after_wechat_approval_is_swallowed(tmp_path):
    with scripted_backend(tmp_path, [[("call-A", "a.txt")]]) as run:
        card = run.wait(lambda e: e.get("type") == "tool_approval_request", timeout=35)
        _wait_chat(run, lambda texts: _cards(run) == 1)
        _wait_first_card_ack(run)
        batch(run.ilink, run.ilink.text_message("同意", message_id="yes"),
              run.ilink.text_message("好的", message_id="ok-chat"))
        _wait_chat(run, lambda texts: texts.count("saved") >= 1)
        _wait_chat(run, lambda texts: texts.count("saved") == 2 or any(CLOSED in t for t in texts))
        time.sleep(0.5)
        record = ApprovalInbox(run.db).get(card["request_id"])
        audits = [json.loads(line) for f in (tmp_path / "sessions").rglob("*.approvals.jsonl")
                  for line in f.read_text().splitlines()]
        rejected = [e for e in audits if e["type"] == "approval_late_response_rejected"]
        assert (record.state, record.decision, record.decision_source) == ("approved", "once", "weixin")
        assert len(invocations(run)) == 1
        reached = any("好的" in json.dumps(t, ensure_ascii=False) for t in run.server.user_texts)
        assert reached and not rejected, (
            f"human-approved card swallowed 好的: rejected={rejected} WeChat={run.ilink.replies_to(OWNER)}")


@pytest.mark.parametrize("shape", ["two-responses-weixin", "two-responses-desktop", "one-response-two-calls"])
def test_real_backend_p2_second_card_in_same_turn_reaches_wechat(tmp_path, shape):
    script = ([[("call-A", "a.txt"), ("call-B", "b.txt")]] if shape == "one-response-two-calls"
              else [[("call-A", "a.txt")], [("call-B", "b.txt")]])
    with scripted_backend(tmp_path, script) as run:
        first = run.wait(lambda e: e.get("type") == "tool_approval_request", timeout=35)
        _wait_chat(run, lambda texts: _cards(run) == 1)
        _wait_first_card_ack(run)
        if shape == "two-responses-desktop":
            run.proc.stdin.write(json.dumps({"type": "tool_approval_response", "request_id": first["request_id"],
                                             "decision": "once"}) + "\n")
            run.proc.stdin.flush()
        else:
            run.ilink.inbound.put(run.ilink.text_message("同意", message_id="yes-A"))
        second = run.wait(lambda e: e.get("type") == "tool_approval_request"
                          and e["request_id"] != first["request_id"], timeout=20)
        try:
            _wait_chat(run, lambda texts: _cards(run) == 2, timeout=5)
        except AssertionError:
            pass
        delivered = _cards(run) == 2
        run.proc.stdin.write(json.dumps({"type": "tool_approval_response", "request_id": second["request_id"],
                                         "decision": "deny"}) + "\n")
        run.proc.stdin.flush()
        _wait_chat(run, lambda texts: "saved" in texts)
        assert delivered, f"second card not delivered; WeChat saw {run.ilink.replies_to(OWNER)}"


def test_real_backend_p2_parallel_reads_outside_workspace_second_card_reaches_wechat(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("a.txt", "b.txt"):
        (outside / name).write_text(name)
    script = [[("call-A", "", "read_file", {"path": str(outside / "a.txt")}),
               ("call-B", "", "read_file", {"path": str(outside / "b.txt")})]]
    with scripted_backend(tmp_path, script) as run:
        first = run.wait(lambda e: e.get("type") == "tool_approval_request", timeout=35)
        second = run.wait(lambda e: e.get("type") == "tool_approval_request"
                          and e["request_id"] != first["request_id"], timeout=20)
        _wait_chat(run, lambda texts: _cards(run) >= 1)
        _wait_first_card_ack(run)
        run.ilink.inbound.put(run.ilink.text_message("同意", message_id="yes-first"))
        try:
            _wait_chat(run, lambda texts: _cards(run) == 2, timeout=5)
        except AssertionError:
            pass
        delivered = _cards(run)
        states = {rid: ApprovalInbox(run.db).get(rid).state for rid in (first["request_id"], second["request_id"])}
        for rid, state in states.items():
            if state == "pending":
                run.proc.stdin.write(json.dumps({"type": "tool_approval_response", "request_id": rid,
                                                 "decision": "deny"}) + "\n")
                run.proc.stdin.flush()
        _wait_chat(run, lambda texts: "saved" in texts)
        assert delivered == 2, (f"{delivered} of 2 concurrent cards reached WeChat; states after 同意={states}; "
                                f"WeChat saw {run.ilink.replies_to(OWNER)}")


def test_p1_card_wechat_refused_to_deliver_still_swallows_plain_words(ilink, tmp_path):
    """iLink refuses the card (ret=-2, e.g. too many bot messages since the person last wrote)."""
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, late, cards = [], [], {}

        async def handle(message, _reply):
            turns.append(message.text)
            if message.text == "开始":
                ilink.send_answers.put({"ret": -2, "errmsg": "unknown error"})
                cards["A"] = Card(channel, message, "审批 A", timeout=1.0, late=late)
                try:
                    await cards["A"].task
                except ApprovalError:
                    pass
            return "saved"

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            ilink.inbound.put(ilink.text_message("开始"))
            def card_results():
                return [code for msg, code in ilink.send_results if msg["to_user_id"] == OWNER and
                        "审批 A" in msg["item_list"][0].get("text_item", {}).get("text", "")]
            await until(lambda: -2 in card_results(), "iLink refused card A")
            delivered = 0 in card_results()
            ilink.inbound.put(ilink.text_message("好的", message_id="while-pending"))
            await until(lambda: cards["A"].task.done(), "A timed out", timeout=5)
            await until(lambda: "saved" in ilink.replies_to(OWNER), "turn finished")
            ilink.inbound.put(ilink.text_message("不", message_id="after-timeout"))
            await until(lambda: len(ilink.replies_to(OWNER)) >= 3 or "不" in turns, "routed")
            await asyncio.sleep(0.3)
            return turns, cards["A"].outcome.state, ilink.replies_to(OWNER), delivered
        finally:
            await channel.stop()

    turns, state, replies, delivered = asyncio.run(scenario())
    assert delivered is False
    assert turns == ["开始", "好的", "不"], f"A ended {state!r}; turns={turns}; WeChat saw {replies}"


def test_p1_ok_polled_separately_while_human_commit_is_slow_is_swallowed(ilink, tmp_path):
    """Same root cause without batching: SQLite commit of the WeChat 同意 takes 1 s (busy writer)."""
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, late, cards = [], [], {}

        async def handle(message, _reply):
            turns.append(message.text)
            if message.text == "开始":
                cards["A"] = Card(channel, message, "审批 A", timeout=10, late=late, commit_delay=1.0)
                await cards["A"].task
            return "saved"

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            ilink.inbound.put(ilink.text_message("开始"))
            await wait_for_card_ack(channel, ilink, "审批 A")
            ilink.inbound.put(ilink.text_message("同意"))
            # The fake backend has received consent and its delayed commit is still pending.
            await until(lambda: cards["A"].resolving is not None and not cards["A"].future.done(),
                        "同意 accepted, commit pending")
            ilink.inbound.put(ilink.text_message("好的", message_id="chat-1"))
            await until(lambda: ilink.replies_to(OWNER).count("saved") >= 1, "turn finished")
            await until(lambda: "好的" in turns or any(CLOSED in t for t in ilink.replies_to(OWNER)), "routed")
            await asyncio.sleep(0.3)
            return turns, late, cards["A"].outcome.state, ilink.replies_to(OWNER)
        finally:
            await channel.stop()

    turns, late, state, replies = asyncio.run(scenario())
    assert state == "approved"
    assert "好的" in turns and not late, f"approved card swallowed 好的: late={late} replies={replies}"
