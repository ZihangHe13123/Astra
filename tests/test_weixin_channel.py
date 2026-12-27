"""WeChat over iLink: login, who is answered, replies, expiry, one poller, images, staying awake."""

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from agent.runtime.approval_inbox import ApprovalError
from weixin_fixture import BOT_TOKEN, LOGIN_LINK, OWNER, STRANGER, FakeIlink

from agent.channels.base import ChannelMessage
from agent.channels.config import WeixinConfig
from agent.channels.router import AgentChannelRouter
from agent.channels.weixin import CHAT_STYLE, IlinkClient, WeixinAccount, WeixinAdapter, WeixinError, WeixinStore, chat_bubbles, qr_login
from agent.runtime.context import AgentContext


class FakeAwake:
    def __init__(self) -> None:
        self.active = False
        self.starts = 0

    def start(self) -> bool:
        self.starts += 1
        self.active = True
        return True

    def stop(self) -> None:
        self.active = False


async def until(check, label: str, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out: {label}")
        await asyncio.sleep(0.02)


@pytest.fixture
def ilink():
    fake = FakeIlink()
    try:
        with fake.host_clock():
            yield fake
    finally:
        fake.close()


def client(fake: FakeIlink) -> IlinkClient:
    return IlinkClient(base_url=fake.base, cdn_url=fake.cdn)


async def logged_in(fake: FakeIlink, store: WeixinStore):
    shown, reports = [], []

    async def show(link):
        shown.append(link)

    async def report(text):
        reports.append(text)

    login = client(fake)
    try:
        account = await qr_login(login, store, show=show, report=report, interval=0.01)
    finally:
        await login.close()
    return account, shown, reports


def adapter(fake, store, handler, *, awake=None, settings=None, **config):
    return WeixinAdapter(WeixinConfig(enabled=True, **config), handler, store=store, client=client(fake),
                         keep_awake=awake or FakeAwake(), owner_retry=0.05, failure_delays=(0.01, 0.01),
                         pause=lambda _text: 0.0, settings=settings)


def test_a_scanned_login_is_kept_privately_and_the_bot_then_answers_its_owner(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        account, shown, reports = await logged_in(ilink, store)
        assert shown == [LOGIN_LINK] and reports == ["已扫码，请在微信里确认登录。"]
        assert account.user_id == OWNER and BOT_TOKEN not in repr(account)
        if os.name != "nt":
            assert (tmp_path / "weixin" / "account.json").stat().st_mode & 0o777 == 0o600

        seen = []

        async def handler(message, reply):
            seen.append(message)
            return f"收到：{message.text}"

        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            await until(lambda: channel.running, "online")
            ilink.inbound.put(ilink.text_message("你好", message_id="m-1", context_token="ctx-owner"))
            ilink.inbound.put(ilink.text_message("你是谁", sender=STRANGER, message_id="m-2"))
            ilink.inbound.put(ilink.text_message("你好", message_id="m-1", context_token="ctx-owner"))
            await until(lambda: ilink.replies_to(OWNER), "reply")
            await asyncio.sleep(0.4)
        finally:
            await channel.stop()

        # Only the person who scanned the code is answered, once per message.
        assert [(m.channel, m.sender_id, m.text) for m in seen] == [("weixin", OWNER, "你好")]
        assert ilink.replies_to(OWNER) == ["收到：你好"] and not ilink.replies_to(STRANGER)
        reply = next(m for m in ilink.sent if m["to_user_id"] == OWNER)
        assert reply["context_token"] == "ctx-owner"
        authorized = [h for h in ilink.headers if h.get("Authorization")]
        assert authorized and all(h["Authorization"] == f"Bearer {BOT_TOKEN}" and h["AuthorizationType"] == "ilink_bot_token"
                                  and h.get("X-WECHAT-UIN") for h in authorized)

        # The cursor survives: the next poller resumes after the delivered message.
        last = f"cursor-{ilink._cursor}"
        assert ilink._cursor >= 1 and store.sync_buf() == last
        again = adapter(ilink, store, handler)
        await again.start()
        try:
            await until(lambda: len(ilink.polls) and ilink.polls[-1].get("get_updates_buf") == last, "resumed")
        finally:
            await again.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("allow_users", [(OWNER, STRANGER), (STRANGER,)])
def test_allow_users_widens_who_is_answered(ilink, tmp_path, allow_users):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        seen = []

        async def handler(message, reply):
            seen.append((message.sender_id, message.local_tools))
            return "ok"

        channel = adapter(ilink, store, handler, allow_users=allow_users)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("hi", sender=OWNER))
            ilink.inbound.put(ilink.text_message("hi", sender=STRANGER))
            await until(lambda: ilink.replies_to(STRANGER), "stranger answered")
            assert ilink.replies_to(OWNER) == ilink.replies_to(STRANGER) == ["ok"]
            assert seen == [(OWNER, True), (STRANGER, False)]
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("owner", [OWNER, ""])
def test_unlisted_sender_is_ignored_even_with_a_contact_list(ilink, tmp_path, owner):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        account, *_ = await logged_in(ilink, store)
        store.save_account(WeixinAccount(account.account_id, account.token, account.base_url, owner))
        seen = []

        async def handler(message, reply):
            seen.append((message.sender_id, message.local_tools))
            return "ok"

        channel = adapter(ilink, store, handler, allow_users=(STRANGER,))
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("hi", sender="unlisted"))
            ilink.inbound.put(ilink.text_message("hi", sender=STRANGER))
            await until(lambda: ilink.replies_to(STRANGER), "contact answered")
            assert not ilink.replies_to("unlisted")
            assert seen == [(STRANGER, False)]
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_a_long_reply_is_split_and_a_rate_limited_piece_is_sent_again(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        long_answer = "\n".join(f"第 {i} 行：" + "内容" * 20 for i in range(30))

        async def handler(message, reply):
            return long_answer

        ilink.send_answers.put({"ret": -2, "errmsg": "frequency limit"})
        channel = adapter(ilink, store, handler, max_output_chars=300)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("长一点"))
            await until(lambda: "\n".join(ilink.replies_to(OWNER)[1:]) == long_answer, "all pieces", timeout=20)
        finally:
            await channel.stop()
        pieces = ilink.replies_to(OWNER)
        assert all(len(piece) <= 300 for piece in pieces)
        # The refused first piece was sent again, so nothing is missing or doubled.
        assert "\n".join(pieces[1:]) == long_answer and pieces[0] == pieces[1]

    asyncio.run(scenario())


def test_context_token_write_failure_does_not_lose_replies(ilink, tmp_path, monkeypatch):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        def fail(_tokens):
            raise OSError("no space")

        async def handler(message, _reply):
            return message.text

        monkeypatch.setattr(store, "save_context_tokens", fail)
        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            for text in ("first", "second"):
                ilink.inbound.put(ilink.text_message(text, context_token=text))
            await until(lambda: store.sync_buf() == "cursor-2" and not store.pending(), "both handled")
            assert ilink.replies_to(OWNER) == ["first", "second"]
            assert [msg["context_token"] for msg in ilink.sent] == ["first", "second"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_context_token_write_failure_during_approval_keeps_polling(ilink, tmp_path, monkeypatch):
    from agent.channels.approvals import ChatApproval

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        sent, approved = asyncio.Event(), asyncio.get_running_loop().create_future()

        async def handler(message, _reply):
            if message.text == "request":
                card = ChatApproval(message, approved.set_result)
                await channel.ask_approval(message, "需要你批准", card)
                sent.set()
                await approved
                await channel.end_approval(card)
                return "done"
            return "next"

        def fail(_tokens):
            raise OSError("no space")

        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("request"))
            await asyncio.wait_for(sent.wait(), 5)
            monkeypatch.setattr(store, "save_context_tokens", fail)
            ilink.inbound.put(ilink.text_message("同意", context_token="new"))
            await until(lambda: approved.done() or channel._task.done(), "approval answered")
            assert not channel._task.done() and approved.result() == "once"
            ilink.inbound.put(ilink.text_message("another"))
            await until(lambda: "next" in ilink.replies_to(OWNER), "next reply")
            assert ilink.replies_to(OWNER) == ["需要你批准", "done", "next"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["lock", "poll"])
def test_receiver_retries_after_unexpected_failure(ilink, tmp_path, monkeypatch, fault):
    from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, _reply):
            return "ok"

        channel = adapter(ilink, store, handler)
        channel._failure_delays = (0.01, 0.3)
        acquire, get_updates = InstanceLock.acquire, channel._client.get_updates
        failed = False

        def fail_lock(lock, **kwargs):
            nonlocal failed
            if not failed and lock.path == store.owner_lock:
                failed = True
                raise OSError("lock unavailable")
            return acquire(lock, **kwargs)

        async def fail_poll(*args):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError("poll interrupted")
            return await get_updates(*args)

        if fault == "lock":
            monkeypatch.setattr(InstanceLock, "acquire", fail_lock)
            error = "OSError"
        else:
            monkeypatch.setattr(channel._client, "get_updates", fail_poll)
            error = "RuntimeError"
        await channel.start()
        try:
            await until(lambda: channel.status()["error"] or channel._task.done(), "waiting to retry")
            status = channel.status()
            assert failed and status["state"] == "stopped"
            assert status["error"] == f"接收微信消息时出错，正在重试：{error}"
            with InstanceLock(store.owner_lock):
                assert not status["owner"]
            ilink.inbound.put(ilink.text_message("hi"))
            await until(lambda: ilink.replies_to(OWNER) and not store.pending(), "online again")
            assert channel.running and not channel.status()["error"]
            with pytest.raises(InstanceAlreadyRunning):
                InstanceLock(store.owner_lock).acquire()
            assert ilink.replies_to(OWNER) == ["ok"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_receiver_stops_during_repeated_poll_failures_and_releases_locks(ilink, tmp_path, monkeypatch):
    from agent.runtime.instance_lock import InstanceLock

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        attempts = 0

        async def handler(message, _reply):
            return "ok"

        async def fail_poll(*args):
            nonlocal attempts
            attempts += 1
            if attempts >= 2:
                channel._failure_delays = (0.01, 3.0)
            raise RuntimeError("poll interrupted")

        channel = _desktop_host(ilink, store, handler)
        monkeypatch.setattr(channel._client, "get_updates", fail_poll)
        await channel.start()
        try:
            await until(lambda: attempts >= 2 and channel.status()["error"] or channel._task.done(), "retry")
            assert attempts >= 2 and not channel._task.done()
        finally:
            await asyncio.wait_for(channel.stop(), 1)
        with InstanceLock(store.owner_lock), InstanceLock(store.host_lock):
            assert channel.status()["state"] == "stopped" and not channel.status()["owner"]

    asyncio.run(scenario())


def test_save_sync_failure_still_answers_once_without_restarting(ilink, tmp_path, monkeypatch):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        save = store.save_sync
        failed = False

        def fail_once(cursor, pending, *args):
            nonlocal failed
            if pending and not failed:
                failed = True
                raise OSError("no space")
            return save(cursor, pending, *args)

        async def handler(message, _reply):
            return "ok"

        monkeypatch.setattr(store, "save_sync", fail_once)
        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            await until(lambda: channel.running, "online")
            lock = channel._lock
            ilink.inbound.put(ilink.text_message("hi"))
            await until(lambda: ilink.replies_to(OWNER) and not store.pending(), "reply")
            assert failed and channel.running and channel._lock is lock
            assert ilink.replies_to(OWNER) == ["ok"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_an_expired_login_stops_the_channel_and_asks_for_a_new_scan(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        awake = FakeAwake()

        async def handler(message, reply):
            return "ok"

        ilink.update_answers.put({"ret": -14, "errmsg": "session expired"})
        channel = adapter(ilink, store, handler, awake=awake)
        await channel.start()
        await until(lambda: channel.status()["state"] == "expired", "expired")
        polls = len(ilink.polls)
        await asyncio.sleep(0.2)
        assert len(ilink.polls) == polls, "an expired login is not polled again"
        status = channel.status()
        assert status["error"] == "微信登录已失效，请重新扫码登录。" and not status["owner"] and not awake.active
        await channel.stop()
        assert channel.status()["state"] == "expired"

    asyncio.run(scenario())


def test_only_one_backend_polls_a_login_and_another_takes_over_when_it_stops(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return "ok"

        first_awake, second_awake = FakeAwake(), FakeAwake()
        first = adapter(ilink, store, handler, awake=first_awake)
        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), handler, awake=second_awake)
        await first.start()
        await until(lambda: first.running, "first online")
        await second.start()
        await until(lambda: second.status()["state"] == "standby", "second waits")
        assert first_awake.active and not second_awake.active
        await first.stop()
        await until(lambda: second.running, "second takes over")
        assert second_awake.active and not first_awake.active
        await second.stop()
        assert not second_awake.active

    asyncio.run(scenario())


def test_images_are_decrypted_from_the_cdn_and_other_hosts_are_not_fetched(ilink, tmp_path):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    picture = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    key = bytes(range(16))
    padded = picture + bytes([16 - len(picture) % 16]) * (16 - len(picture) % 16)
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ilink.media["img-1"] = encryptor.update(padded) + encryptor.finalize()

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen = []

        async def handler(message, reply):
            seen.append(message)
            return "看到了"

        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            hex_key = base64.b64encode(key.hex().encode()).decode()
            ilink.inbound.put({**ilink.text_message("", message_id="i-1"), "item_list": [
                {"type": 2, "image_item": {"media": {"encrypt_query_param": "img-1", "aes_key": hex_key}}},
                {"type": 2, "image_item": {"media": {"full_url": "https://example.com/x.png"}}},
                {"type": 1, "text_item": {"text": "这是什么"}},
            ]})
            await until(lambda: seen, "image message")
        finally:
            await channel.stop()
        message = seen[0]
        # A placeholder is not the person's words: it comes along beside them.
        assert (message.text, message.attachments) == ("这是什么", "[图片：没能读取]")
        assert [image.data_url for image in message.images] == [
            "data:image/png;base64," + base64.b64encode(picture).decode()]
        assert ilink.media_requests == ["img-1"]

    asyncio.run(scenario())


MEDIA_KEY = bytes(range(16))


def _sealed(data: bytes, key: bytes = MEDIA_KEY) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad = 16 - len(data) % 16
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(data + bytes([pad]) * pad) + encryptor.finalize()


def _on_cdn(fake: FakeIlink, param: str, data: bytes, key: bytes = MEDIA_KEY) -> None:
    fake.media[param] = _sealed(data, key)


def _media(param: str) -> dict:
    # WeChat's form of the key: base64 of its hex digits.
    return {"encrypt_query_param": param, "aes_key": base64.b64encode(MEDIA_KEY.hex().encode()).decode()}


def _file(param: str, name: str, size: int | None = None) -> dict:
    payload: dict = {"media": _media(param), "file_name": name}
    if size is not None:
        payload["len"] = str(size)
    return {"type": 4, "file_item": payload}


def _video(param: str, **declared) -> dict:
    return {"type": 5, "video_item": {"media": _media(param), **declared}}


def _received(fake: FakeIlink, tmp_path, messages: list[list[dict]], **config) -> list[ChannelMessage]:
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(fake, store)
        seen: list[ChannelMessage] = []

        async def handler(message, reply):
            seen.append(message)
            return "收到"

        channel = adapter(fake, store, handler, **config)
        await channel.start()
        try:
            for items in messages:
                fake.inbound.put({**fake.text_message(""), "item_list": items})
            await until(lambda: len(seen) == len(messages), "received messages")
        finally:
            await channel.stop()
        return seen

    return asyncio.run(scenario())


def _saved(inbox) -> dict[str, bytes]:
    return {str(path.relative_to(inbox)).replace(os.sep, "/"): path.read_bytes()
            for path in sorted(inbox.rglob("*")) if path.is_file()}


def test_a_received_file_is_saved_for_the_person_and_a_short_text_file_is_read_in(ilink, tmp_path):
    notes = "# 状态机\r\n第一行\r\n第二行\n".encode()
    again = "同名的另一份".encode()
    report = b"%PDF-1.7\n" + bytes(range(256))
    code = b"    first = 1\n    second = 2  "
    wide = "宽字符的笔记".encode("utf-16")
    _on_cdn(ilink, "md-1", notes)
    _on_cdn(ilink, "pdf-1", report)
    _on_cdn(ilink, "md-2", again)
    _on_cdn(ilink, "odd-1", b"plain")
    _on_cdn(ilink, "py-1", code)
    _on_cdn(ilink, "u16-1", wide)
    inbox = tmp_path / "inbox"

    first, second, third, fourth, fifth = _received(ilink, tmp_path, [
        [{"type": 1, "text_item": {"text": "看看这两个"}}, _file("md-1", "06_笔记.md", len(notes)),
         _file("pdf-1", "report.pdf")],
        [_file("md-2", "06_笔记.md")],
        [_file("odd-1", "../../.secret\n.md"), _file("py-1", "com¹.py", len(code))],
        [_file("u16-1", "宽.txt")],
        # The first file again, quoted: the copy already saved is the one named.
        [{"type": 1, "text_item": {"text": "看看这份"},
          "ref_msg": {"title": "06_笔记.md", "message_item": _file("md-1", "06_笔记.md", len(notes))}}],
    ], receive_files_dir=str(inbox), max_input_chars=4)

    day = next(inbox.iterdir()).name
    assert _saved(inbox) == {f"{day}/06_笔记.md": notes, f"{day}/06_笔记 (2).md": again,
                             f"{day}/report.pdf": report, f"{day}/secret_.md": b"plain",
                             f"{day}/_com¹.py": code, f"{day}/宽.txt": wide}
    folder = inbox / day
    notes_block = "\n".join([
        f"[文件: 06_笔记.md（{len(notes)} B），已保存到 {folder / '06_笔记.md'}]",
        "[文件内容开始: 06_笔记.md]", "# 状态机", "第一行", "第二行", "[文件内容结束: 06_笔记.md]"])
    # What the person typed keeps its limit and stays apart from what they sent.
    assert (first.text, first.attachments) == ("看看这两", "\n".join([
        notes_block, f"[文件: report.pdf（{len(report)} B），已保存到 {folder / 'report.pdf'}]"]))
    assert (second.text, second.attachments.split("\n")[0]) == (
        "", f"[文件: 06_笔记 (2).md（{len(again)} B），已保存到 {folder / '06_笔记 (2).md'}]")
    # A code file keeps its indentation and trailing spaces; only the markers are added around it.
    assert third.attachments.split("\n")[4:] == [
        f"[文件: _com¹.py（{len(code)} B），已保存到 {folder / '_com¹.py'}]",
        "[文件内容开始: _com¹.py]", "    first = 1", "    second = 2  ", "[文件内容结束: _com¹.py]"]
    assert third.attachments.startswith(f"[文件: secret_.md（5 B），已保存到 {folder / 'secret_.md'}]\n")
    assert "\n宽字符的笔记\n" in fourth.attachments
    # A quote has its own limit (max_input_chars, 4 here) and comes beside the person's words, with the file.
    assert (fifth.text, fifth.attachments) == ("看看这份", "[引用: 06_笔]\n" + notes_block)


def test_only_a_file_that_arrived_whole_is_saved_and_the_limit_is_kept(ilink, tmp_path):
    import hashlib
    import re

    clip = b"\x00\x00\x00\x18ftypmp42" + bytes(88)
    _on_cdn(ilink, "big-1", bytes(5000))
    _on_cdn(ilink, "big-2", bytes(2000))
    _on_cdn(ilink, "short-1", b"fourteen bytes")
    _on_cdn(ilink, "other-key", b"opened with another key", key=bytes(range(16, 32)))
    _on_cdn(ilink, "vid-1", clip)
    _on_cdn(ilink, "vid-2", clip)
    _on_cdn(ilink, "vid-3", clip)
    # 16 bytes encrypt to 32: a len of 32 is the encrypted size, not the file's.
    _on_cdn(ilink, "pad-1", bytes(16))
    _on_cdn(ilink, "vid-k", clip)
    ilink.media["raw-1"] = b"plain"
    inbox = tmp_path / "inbox"

    (message,) = _received(ilink, tmp_path, [[
        _file("big-1", "big.zip", 5000),
        _file("big-2", "quiet.bin"),
        _file("gone-1", "gone.txt"),
        {"type": 4, "file_item": {"file_name": "nowhere.txt", "media": {"full_url": "https://example.com/x"}}},
        _file("short-1", "short.txt", 123),
        _file("other-key", "garbled.txt"),
        _video("vid-big", video_size="9000"),
        _video("vid-2", video_md5="0" * 32),
        _file("pad-1", "padded.txt", 32),
        _video("vid-3", video_size=str(len(clip))),
        _file("never-1", "odd-size.txt", "12 KB"),
        _video("never-2", video_md5="not-an-md5"),
        _video("never-3", video_md5=False),
        _video("never-4", video_md5=0),
        {"type": 5, "video_item": {"media": {"encrypt_query_param": "vid-k", "encrypt_type": 1}}},
        {"type": 4, "file_item": {"media": {"encrypt_query_param": "raw-1"}, "file_name": "raw.txt", "len": "5"}},
        _video("vid-1", video_size=str(len(_sealed(clip))), video_md5=hashlib.md5(clip).hexdigest()),
    ]], receive_files_dir=str(inbox), max_receive_file_bytes=1024)

    lines = message.attachments.split("\n")
    assert lines[:15] == [
        "[文件: big.zip（4.9 KB），超过 1.0 KB 的上限，没有下载]",
        "[文件: quiet.bin，超过 1.0 KB 的上限，没有下载]",
        "[文件: gone.txt，没能下载]",
        "[文件: nowhere.txt，没能下载]",
        "[文件: short.txt，下载的内容不完整或解不开，没有保存]",
        "[文件: garbled.txt，下载的内容不完整或解不开，没有保存]",
        "[视频（约 8.8 KB），超过 1.0 KB 的上限，没有下载]",
        "[视频，下载的内容不完整或解不开，没有保存]",
        "[文件: padded.txt，下载的内容不完整或解不开，没有保存]",
        "[视频，下载的内容不完整或解不开，没有保存]",
        "[文件: odd-size.txt，微信给出的大小或校验值格式不对，没有下载]",
        "[视频，微信给出的大小或校验值格式不对，没有下载]",
        "[视频，微信给出的大小或校验值格式不对，没有下载]",
        "[视频，微信给出的大小或校验值格式不对，没有下载]",
        # Marked as encrypted, but no key: never kept as encrypted bytes.
        "[视频，下载的内容不完整或解不开，没有保存]",
    ]
    # Media WeChat did not encrypt is kept as it came.
    assert lines[15:19] == [f"[文件: raw.txt（5 B），已保存到 {inbox / next(inbox.iterdir()).name / 'raw.txt'}]",
                            "[文件内容开始: raw.txt]", "plain", "[文件内容结束: raw.txt]"]
    video = re.fullmatch(r"\[视频: (视频-\d{6}\.mp4)（100 B），已保存到 (.+)\]", lines[19])
    assert video is not None and len(lines) == 20 and message.text == ""
    day = next(inbox.iterdir()).name
    assert _saved(inbox) == {f"{day}/{video.group(1)}": clip, f"{day}/raw.txt": b"plain"}
    assert video.group(2) == str(inbox / day / video.group(1))
    # A declared size over the limit, a malformed size or checksum, and a missing key are never fetched;
    # no host outside WeChat's CDN is asked.
    assert ilink.media_requests == ["big-2", "gone-1", "short-1", "other-key", "vid-2", "pad-1", "vid-3",
                                    "raw-1", "vid-1"]


def test_a_saved_file_never_takes_a_name_windows_would_refuse(ilink, tmp_path):
    for param in ("dev-1", "dev-2", "dev-3", "long-1", "long-2", "long-3", "long-4"):
        _on_cdn(ilink, param, param.encode())
    inbox = tmp_path / "inbox"
    # Cut to the name limit, these would end in spaces.
    _received(ilink, tmp_path, [[_file("dev-1", "CON .txt"), _file("dev-2", "conin$.log"),
                                 _file("dev-3", "lpt².tar.gz"), _file("long-1", "a" * 175 + " " * 10 + "z"),
                                 _file("long-2", "b" * 175 + " . " * 4 + "z.txt"),
                                 # Cut and trimmed, these would be a device name.
                                 _file("long-3", "CON" + " " * 200 + "x.txt"),
                                 _file("long-4", "LPT1" + " " * 200 + "y.csv")]], receive_files_dir=str(inbox))
    day = next(inbox.iterdir()).name
    assert _saved(inbox) == {f"{day}/_CON .txt": b"dev-1", f"{day}/_conin$.log": b"dev-2",
                             f"{day}/_lpt².tar.gz": b"dev-3", f"{day}/{'a' * 175}": b"long-1",
                             f"{day}/{'b' * 175}.txt": b"long-2", f"{day}/_CON.txt": b"long-3",
                             f"{day}/_LPT1.csv": b"long-4"}


def _save(path, **settings) -> None:
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    saved.setdefault("weixin", {}).update(settings)
    path.write_text(json.dumps(saved), encoding="utf-8")


def _following(path):
    """What the backend gives a channel: the settings saved in channels.json, read when asked."""
    from agent.channels.config import load_channels_config

    return lambda: load_channels_config(path, strict=True).weixin


def test_a_running_channel_follows_channels_json_and_stops_when_switched_off(ilink, tmp_path):
    saved = tmp_path / "channels.json"
    inbox = tmp_path / "inbox"
    _save(saved, enabled=True, keep_awake=True, receive_files_dir=str(inbox), max_receive_file_bytes=2048)
    _on_cdn(ilink, "a", b"first")
    _on_cdn(ilink, "b", b"second")

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen: list[ChannelMessage] = []

        async def handler(message, reply):
            seen.append(message)
            return "收到"

        awake = FakeAwake()
        channel = adapter(ilink, store, handler, awake=awake, settings=_following(saved))
        await channel.start()
        try:
            await until(lambda: channel.running and awake.active, "online")
            ilink.inbound.put({**ilink.text_message(""), "item_list": [_file("a", "a.txt")]})
            await until(lambda: len(seen) == 1, "first file")
            # Saved while the channel runs: the next message follows it, with no restart.
            _save(saved, max_receive_file_bytes=0, keep_awake=False)
            ilink.inbound.put({**ilink.text_message(""), "item_list": [_file("b", "b.txt")]})
            await until(lambda: len(seen) == 2, "second file")
            await until(lambda: not awake.active, "sleep allowed again")
            # A file being rewritten (not JSON for a moment) leaves the settings as they were.
            saved.write_text("{", encoding="utf-8")
            await asyncio.sleep(0.5)
            assert channel.running
            saved.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False,
                                                    "receive_files_dir": str(inbox), "max_receive_file_bytes": 0}}),
                             encoding="utf-8")
            # Switched off in the file: polling stops, and nothing more is taken from WeChat.
            _save(saved, enabled=False)
            await until(lambda: channel.status()["state"] == "off", "switched off")
            polls = len(ilink.polls)
            ilink.inbound.put(ilink.text_message("还在吗"))
            await asyncio.sleep(1.0)
            assert len(ilink.polls) == polls and len(seen) == 2
            # Switched on again: the message that waited arrives.
            _save(saved, enabled=True)
            await until(lambda: len(seen) == 3, "the message that waited")
        finally:
            await channel.stop()
        return seen

    first, second, third = asyncio.run(scenario())
    assert first.attachments.startswith("[文件: a.txt（5 B），已保存到")
    assert (second.attachments, third.text) == ("[文件: b.txt]", "还在吗")
    assert ilink.media_requests == ["a"]


def test_a_channel_switched_off_is_not_taken_over_by_a_backend_that_waits(ilink, tmp_path):
    saved = tmp_path / "channels.json"
    _save(saved, enabled=True, keep_awake=False)

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return "ok"

        first = adapter(ilink, store, handler, settings=_following(saved))
        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), handler, settings=_following(saved))
        await first.start()
        await until(lambda: first.running, "first online")
        await second.start()
        try:
            await until(lambda: second.status()["state"] == "standby", "second waits")
            _save(saved, enabled=False)
            await until(lambda: [first.status()["state"], second.status()["state"]] == ["off", "off"], "both off")
            polls = len(ilink.polls)
            await asyncio.sleep(0.5)
            assert len(ilink.polls) == polls
            _save(saved, enabled=True)
            await until(lambda: first.running or second.running, "one polls again")
            await asyncio.sleep(0.3)
            assert [first.running, second.running].count(True) == 1
        finally:
            await first.stop()
            await second.stop()

    asyncio.run(scenario())


NOT_FINISHED = "「第一条」这条消息还没处理完，微信渠道就停了，没有接着处理；需要的话请再发一次。"


@pytest.mark.parametrize("allow_users", [(), (STRANGER,)])
def test_messages_taken_before_a_stop_are_answered_by_the_next_poller(ilink, tmp_path, allow_users):
    """/weixin off, an update or a crash while a turn runs and another message waits behind it: the waiting one
    is answered by whoever polls next. The one cut off is not run again (its tools may have acted); the
    person is told."""
    seen: list[str] = []

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        never = asyncio.Event()

        async def slow(message, reply):
            seen.append(message.text)
            await never.wait()
            return "好"

        first = adapter(ilink, store, slow)
        await first.start()
        await until(lambda: first.running, "online")
        ilink.inbound.put(ilink.text_message("第一条"))
        ilink.inbound.put(ilink.text_message("第二条"))
        await until(lambda: seen == ["第一条"] and len(store.pending()) == 2, "the second waits behind the first")
        await first.stop()
        assert [(entry["message"]["item_list"][0]["text_item"]["text"], entry["started"])
                for entry in store.pending()] == [("第一条", True), ("第二条", False)]
        seen.clear()

        async def quick(message, reply):
            seen.append(message.text)
            return "好"

        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), quick, allow_users=allow_users)
        await second.start()
        try:
            await until(lambda: seen == ["第二条"], "the waiting message")
            ilink.inbound.put(ilink.text_message("第三条"))
            await until(lambda: seen == ["第二条", "第三条"] and store.pending() == [], "new ones as well")
        finally:
            await second.stop()

    asyncio.run(scenario())
    assert ilink.replies_to(OWNER) == [NOT_FINISHED, "好", "好"]


def test_switched_off_with_a_long_turn_the_waiting_messages_are_kept(ilink, tmp_path, monkeypatch):
    from agent.channels import weixin

    # Switched off in the file, the channel answers what it took for up to this long, then stops.
    monkeypatch.setattr(weixin, "_HANDOVER_DRAIN_SECONDS", 0.3)
    saved = tmp_path / "channels.json"
    _save(saved, enabled=True, keep_awake=False)
    seen: list[str] = []

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        never = asyncio.Event()

        async def handler(message, reply):
            seen.append(message.text)
            if message.text == "第一条":
                await never.wait()
            return "好"

        channel = adapter(ilink, store, handler, settings=_following(saved))
        await channel.start()
        try:
            await until(lambda: channel.running, "online")
            ilink.inbound.put(ilink.text_message("第一条"))
            ilink.inbound.put(ilink.text_message("第二条"))
            await until(lambda: seen == ["第一条"] and len(store.pending()) == 2, "the second waits")
            _save(saved, enabled=False)
            await until(lambda: channel.status()["state"] == "off", "switched off")
            _save(saved, enabled=True)
            await until(lambda: seen == ["第一条", "第二条"] and store.pending() == [], "the waiting message")
        finally:
            await channel.stop()

    asyncio.run(scenario())
    assert ilink.replies_to(OWNER) == [NOT_FINISHED, "好"]


def test_files_of_one_message_go_where_the_settings_said_when_it_arrived(ilink, tmp_path, monkeypatch):
    from agent.channels import weixin

    saved = tmp_path / "channels.json"
    first, second = tmp_path / "first", tmp_path / "second"
    _save(saved, enabled=True, keep_awake=False, receive_files_dir=str(first))
    for param in ("a", "b", "c"):
        _on_cdn(ilink, param, param.encode())
    channel_box: list = []
    save = weixin._save_received

    def save_then_change(directory, name, data):
        path = save(directory, name, data)
        if name == "a.txt":
            # The folder changes while the message is handled, and the channel reads it at once (as its poll
            # loop does every couple of seconds).
            _save(saved, receive_files_dir=str(second))
            channel_box[0]._refresh()
        return path

    monkeypatch.setattr(weixin, "_save_received", save_then_change)

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        seen: list[ChannelMessage] = []

        async def handler(message, reply):
            seen.append(message)
            return "收到"

        channel = adapter(ilink, store, handler, settings=_following(saved))
        channel_box.append(channel)
        await channel.start()
        try:
            await until(lambda: channel.running, "online")
            ilink.inbound.put({**ilink.text_message(""), "item_list": [_file("a", "a.txt"), _file("b", "b.txt")]})
            await until(lambda: len(seen) == 1, "two files")
            ilink.inbound.put({**ilink.text_message(""), "item_list": [_file("c", "c.txt")]})
            await until(lambda: len(seen) == 2, "the next message")
        finally:
            await channel.stop()

    asyncio.run(scenario())
    day = time.strftime("%Y-%m-%d")
    assert _saved(first) == {f"{day}/a.txt": b"a", f"{day}/b.txt": b"b"}
    assert _saved(second) == {f"{day}/c.txt": b"c"}


def test_a_channel_setting_is_never_saved_over_a_file_that_is_not_json(tmp_path):
    from agent.channels.config import set_channel_enabled
    from agent.runtime.json_preferences import UnreadablePreferences

    path = tmp_path / "channels.json"
    broken = '{"weixin": {"enabled": false, "receive_files_dir": "~/收件",}}'
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(UnreadablePreferences):
        set_channel_enabled("weixin", True, path)
    assert path.read_text(encoding="utf-8") == broken
    # An empty file is refused too: running channels read it as unreadable and keep their settings, and a
    # setting written over it would switch them off. Only a missing file starts a new one.
    path.write_text("\n", encoding="utf-8")
    with pytest.raises(UnreadablePreferences):
        set_channel_enabled("weixin", True, path)
    assert path.read_text(encoding="utf-8") == "\n"
    path.unlink()
    set_channel_enabled("weixin", True, path)
    assert json.loads(path.read_text(encoding="utf-8")) == {"weixin": {"enabled": True}}


def test_a_save_still_on_its_way_at_a_handover_never_undoes_the_next_pollers(ilink, tmp_path, monkeypatch):
    """A save of the backend handing over lands late: it must not put back a message the next one answered."""
    import threading

    from agent.channels import weixin

    monkeypatch.setattr(weixin, "_SETTLE_SECONDS", 0.3)
    held, go = threading.Event(), threading.Event()
    answered: list[str] = []

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            answered.append(message.text)
            return "好"

        slow = WeixinStore(tmp_path / "weixin")

        def late_save(*args):
            held.set()
            go.wait(10)
            return WeixinStore.save_sync(slow, *args)

        slow.save_sync = late_save  # type: ignore[method-assign]
        first = adapter(ilink, slow, handler)
        await first.start()
        await until(lambda: first.running, "first online")
        ilink.inbound.put(ilink.text_message("第一条"))
        await until(held.is_set, "the first backend's save is on its way")
        await first.stop()
        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), handler)
        await second.start()
        try:
            await until(lambda: answered == ["第一条"] and store.pending() == [], "answered by the next poller")
        finally:
            await second.stop()
        go.set()
        await asyncio.sleep(0.3)
        third = adapter(ilink, WeixinStore(tmp_path / "weixin"), handler)
        await third.start()
        try:
            await until(lambda: third.running, "third online")
            ilink.inbound.put(ilink.text_message("第二条"))
            await until(lambda: "第二条" in answered, "a new message")
        finally:
            await third.stop()

    asyncio.run(scenario())
    assert answered == ["第一条", "第二条"]


def test_a_claim_still_on_its_way_at_a_handover_cannot_outrank_the_next_poller(ilink, tmp_path, monkeypatch):
    """The backend handing over had begun to claim the saved messages; its claim lands after the next one
    claimed them. It must not take the claim back: the next one's progress would then not be saved, and a
    third poller would answer the same message again."""
    import threading

    from agent.channels import weixin

    monkeypatch.setattr(weixin, "_SETTLE_SECONDS", 0.3)
    held, go, ran = threading.Event(), threading.Event(), threading.Event()
    answered: list[str] = []
    saved = tmp_path / "weixin" / "sync.json"

    def epoch() -> int:
        return json.loads(saved.read_text(encoding="utf-8")).get("epoch", 0) if saved.exists() else 0

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            answered.append(message.text)
            return "好"

        slow = WeixinStore(tmp_path / "weixin")

        def late_claim(*args):
            held.set()
            go.wait(10)
            try:
                return WeixinStore.claim_sync(slow, *args)
            finally:
                ran.set()

        slow.claim_sync = late_claim  # type: ignore[method-assign]
        first = adapter(ilink, slow, handler)
        await first.start()
        await until(held.is_set, "the first backend's claim is on its way")
        await first.stop()
        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), handler)
        await second.start()
        try:
            await until(lambda: second.running and epoch() == 1, "the second backend claimed")
            go.set()
            await until(ran.is_set, "the late claim got there")
            assert epoch() == 1
            ilink.inbound.put(ilink.text_message("第一条"))
            await until(lambda: answered == ["第一条"] and store.pending() == [], "answered and saved")
        finally:
            await second.stop()
        third = adapter(ilink, WeixinStore(tmp_path / "weixin"), handler)
        await third.start()
        try:
            await until(lambda: third.running, "third online")
            ilink.inbound.put(ilink.text_message("第二条"))
            await until(lambda: "第二条" in answered, "a new message")
        finally:
            await third.stop()

    asyncio.run(scenario())
    assert answered == ["第一条", "第二条"]


def test_status_and_replies_name_the_same_wechat_model(ilink, tmp_path, monkeypatch):
    """Before the first reply, after a switch, and while channels.json cannot be read: /weixin status and the
    model a reply goes to agree."""
    from types import SimpleNamespace

    from agent.channels.config import load_channels_config
    from agent.cli.channel_models import ChannelModels
    from agent.cli.weixin_commands import WeixinCommands

    path = tmp_path / "channels.json"
    monkeypatch.setenv("ASTRA_CHANNEL_CONFIG", str(path))
    path.write_text(json.dumps({"weixin": {"enabled": True, "model": "test::chat-a"}}), encoding="utf-8")
    store = WeixinStore(tmp_path / "weixin")
    channel = WeixinAdapter(load_channels_config(path).weixin, lambda *_: None, store=store, keep_awake=FakeAwake(),
                            settings=_following(path))
    manager = SimpleNamespace(weixin=lambda: channel)
    catalog = SimpleNamespace(resolve=lambda key: None, resolve_persisted=lambda key: None)
    models = ChannelModels(lambda: catalog, channels=lambda: manager)  # type: ignore[arg-type,return-value]
    commands = WeixinCommands(lambda: manager, lambda _event: None, models=models)  # type: ignore[arg-type,return-value]

    def both() -> tuple[str, str]:
        return commands.status_event()["model"], models.configured("weixin")

    # Broken before any reply: the model the channel started with, in both.
    path.write_text('{"weixin": {"enabled": true, "model": "test::chat-a",}}', encoding="utf-8")
    assert both() == ("test::chat-a", "test::chat-a")
    # Switched to B, then broken before B's first reply: B in both.
    path.write_text(json.dumps({"weixin": {"enabled": True, "model": "test::chat-b"}}), encoding="utf-8")
    assert both() == ("test::chat-b", "test::chat-b")
    path.write_text("", encoding="utf-8")
    assert both() == ("test::chat-b", "test::chat-b")
    assert commands.status_event()["error"].startswith("channels.json 不是合法的 JSON")


def test_a_note_wechat_refuses_is_sent_when_the_person_next_writes(ilink, tmp_path):
    seen: list[str] = []

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        never = asyncio.Event()

        async def slow(message, reply):
            seen.append(message.text)
            await never.wait()
            return "好"

        first = adapter(ilink, store, slow)
        await first.start()
        await until(lambda: first.running, "online")
        ilink.inbound.put(ilink.text_message("第一条"))
        await until(lambda: seen == ["第一条"], "the first is being answered")
        await first.stop()

        async def quick(message, reply):
            seen.append(message.text)
            return "好"

        # WeChat takes no message from the bot until the person writes again.
        ilink.send_answers.put({"ret": -2, "errmsg": "prepare failed"})
        second = adapter(ilink, WeixinStore(tmp_path / "weixin"), quick)
        await second.start()
        try:
            await until(lambda: second.running and len(ilink.sent) == 1, "the note was tried")
            assert [entry.get("notice") for entry in store.pending()] == [True]
            ilink.inbound.put(ilink.text_message("在吗"))
            await until(lambda: seen == ["第一条", "在吗"] and store.pending() == [], "the note, then the answer")
        finally:
            await second.stop()

    asyncio.run(scenario())
    # The first note is the one WeChat refused.
    assert ilink.replies_to(OWNER) == [NOT_FINISHED, NOT_FINISHED, "好"]


def test_while_channels_json_cannot_be_read_wechat_keeps_its_model(tmp_path, monkeypatch):
    from agent.cli.channel_models import ChannelModels

    path = tmp_path / "channels.json"
    monkeypatch.setenv("ASTRA_CHANNEL_CONFIG", str(path))
    path.write_text(json.dumps({"weixin": {"enabled": True, "model": "test::chat-small"}}), encoding="utf-8")
    models = ChannelModels(lambda: None)  # type: ignore[arg-type,return-value]
    assert models.configured("weixin") == "test::chat-small"
    path.write_text('{"weixin": {"enabled": true, "model": "test::chat-small",}}', encoding="utf-8")
    assert models.configured("weixin") == "test::chat-small"
    path.write_text("", encoding="utf-8")
    assert models.configured("weixin") == "test::chat-small"
    path.write_text(json.dumps({"weixin": {"enabled": True, "model": ""}}), encoding="utf-8")
    assert models.configured("weixin") == ""


def test_a_cached_channel_client_changed_in_place_is_built_again(tmp_path, monkeypatch):
    """Only a channel turn decides how a channel thinks: a cached client that something changed in place (as /effort
    once did while a WeChat reply had borrowed it) is not used again as it is."""
    from types import SimpleNamespace

    from agent.cli.channel_models import ChannelModels
    from agent.cli.model_catalog import CatalogEntry
    from agent.cli.models import ModelProfile

    profile = ModelProfile(base_url="http://127.0.0.1:9/v1", context_limit=32_000, provider="openai-compatible",
                           api_key_env="", model_id="deepseek-v4-unit")
    entry = CatalogEntry(key="unit::deepseek-v4-unit", model_id="deepseek-v4-unit", provider_id="unit",
                         provider_label="Unit", base_url=profile.base_url, profile=profile)
    path = tmp_path / "channels.json"
    monkeypatch.setenv("ASTRA_CHANNEL_CONFIG", str(path))
    path.write_text(json.dumps({"weixin": {"model": entry.key, "reasoning_effort": "max"}}), encoding="utf-8")
    catalog = SimpleNamespace(resolve=lambda key: entry if key == entry.key else None, resolve_persisted=lambda key: None)
    models = ChannelModels(lambda: catalog, lambda: "unit::window-model")  # type: ignore[arg-type,return-value]

    first = models.client("weixin")
    assert first is not None and first.config.reasoning_effort == "max"
    assert models.client("weixin") is first
    first.switch_model(first.config.model, reasoning_effort="high", context_limit=first.config.context_limit)
    again = models.client("weixin")
    assert again is not None and again is not first
    assert (again.config.model, again.config.reasoning_effort) == ("deepseek-v4-unit", "max")

def test_quotes_and_placeholders_never_crowd_out_or_stand_in_for_the_persons_words(ilink, tmp_path):
    quote = "这是一段很长的引用标题，比允许的输入长度还要长得多"
    (reply, picture, voice) = _received(ilink, tmp_path, [
        [{"type": 1, "text_item": {"text": "晚点提醒我喝茶"}, "ref_msg": {"title": quote}}],
        [{"type": 2, "image_item": {"media": {"full_url": "https://example.com/x.png"}}}],
        [{"type": 3, "voice_item": {}}],
    ], max_input_chars=10)
    assert (reply.text, reply.attachments) == ("晚点提醒我喝茶", f"[引用: {quote[:10]}]")
    assert (picture.text, picture.attachments) == ("", "[图片：没能读取]")
    assert (voice.text, voice.attachments) == ("", "[语音]")


def test_a_folder_that_cannot_be_used_costs_the_file_but_never_the_message(ilink, tmp_path):
    _on_cdn(ilink, "md-1", b"notes")
    blocked = tmp_path / "a-file"
    blocked.write_text("not a folder", encoding="utf-8")
    words = {"type": 1, "text_item": {"text": "十分钟后提醒我喝茶"}}
    (message,) = _received(ilink, tmp_path, [[words, _file("md-1", "议程.md")]],
                           receive_files_dir=str(blocked / "inbox"))
    assert (message.text, message.attachments) == ("十分钟后提醒我喝茶", "[文件: 议程.md（5 B），下载了但没能保存]")


@pytest.mark.skipif(sys.platform == "win32", reason="~user expansion fails only on POSIX")
def test_a_home_folder_of_nobody_is_reported_with_the_file_and_the_words_still_arrive(ilink, tmp_path):
    _on_cdn(ilink, "md-1", b"notes")
    words = {"type": 1, "text_item": {"text": "在吗"}}
    (message,) = _received(ilink, tmp_path, [[words, _file("md-1", "议程.md")]],
                           receive_files_dir="~no-such-user-for-astra-tests/inbox")
    assert (message.text, message.attachments) == ("在吗", "[文件: 议程.md（5 B），下载了但没能保存]")


def test_files_can_be_left_on_wechats_side_and_folders_are_found_from_home(ilink, tmp_path):
    from pathlib import Path

    from agent.channels.weixin import received_files_root

    _on_cdn(ilink, "md-1", b"notes")
    inbox = tmp_path / "inbox"
    (message,) = _received(ilink, tmp_path, [[_file("md-1", "notes.md"), _video("md-1")]],
                           receive_files_dir=str(inbox), max_receive_file_bytes=0)
    assert (message.text, message.attachments) == ("", "[文件: notes.md]\n[视频]")
    assert ilink.media_requests == [] and not inbox.exists()

    assert WeixinConfig.from_dict({}).max_receive_file_bytes == 50 * 1024 * 1024
    assert WeixinConfig.from_dict({"max_receive_file_bytes": 0}).max_receive_file_bytes == 0
    home = Path.home()
    assert received_files_root(WeixinConfig()) == home / "Downloads" / "Astra" / "微信"
    assert received_files_root(WeixinConfig.from_dict({"receive_files_dir": " ~/收到的 "})) == home / "收到的"
    # A relative folder is under home, whichever folder the backend started in.
    assert received_files_root(WeixinConfig.from_dict({"receive_files_dir": "收件"})) == home / "收件"
    assert received_files_root(WeixinConfig(receive_files_dir=str(inbox))) == inbox


def test_a_setting_that_is_not_a_number_is_reported_and_downloads_nothing(tmp_path):
    from agent.channels.config import load_channels_config

    path = tmp_path / "channels.json"
    stop = "收到的文件先不下载，只收文件名；写成字节数（如 52428800）后生效。"
    for written in ("50 MB", "--5", "", False, 1.5, [52428800]):
        path.write_text(json.dumps({"qq": {"port": "two thousand"}, "weixin": {
            "max_receive_file_bytes": written, "max_input_chars": " 8000 ", "max_bubbles": 3.0, "max_images": 0,
            "max_image_bytes": None}}), encoding="utf-8")
        config = load_channels_config(path)
        # Set but not a whole number, even empty: nothing is downloaded, and the setting is named.
        assert config.weixin.max_receive_file_bytes == 0, written
        assert config.weixin.problems == (
            f"weixin.max_receive_file_bytes 应为整数，现在是 {json.dumps(written, ensure_ascii=False)}；{stop}",)
        # Plain digits, a whole float, 0 where it means none, and null (not set) still read as before.
        assert (config.weixin.max_input_chars, config.weixin.max_bubbles, config.weixin.max_images,
                config.weixin.max_image_bytes) == (8000, 3, 0, 10 * 1024 * 1024)
        assert config.onebot.port == 2280
        assert config.onebot.problems == ('qq.port 应为整数，现在是 "two thousand"；暂按 2280 处理。',)
    path.write_text(json.dumps({"weixin": {}}), encoding="utf-8")
    assert load_channels_config(path).weixin.max_receive_file_bytes == 50 * 1024 * 1024


def test_a_wechat_reasoning_effort_that_is_not_a_level_is_reported_and_follows_mode(tmp_path):
    from agent.channels.config import load_channels_config
    from agent.cli.mode_preferences import REASONING_EFFORTS

    path = tmp_path / "channels.json"
    for written, read in ((" XHigh ", "xhigh"), ("", ""), (None, "")):
        path.write_text(json.dumps({"weixin": {"reasoning_effort": written}}), encoding="utf-8")
        assert load_channels_config(path).weixin.reasoning_effort == read
        assert load_channels_config(path).weixin.problems == ()
    for level in REASONING_EFFORTS:
        path.write_text(json.dumps({"weixin": {"reasoning_effort": level}}), encoding="utf-8")
        assert load_channels_config(path).weixin.reasoning_effort == level
    # A level /effort does not offer, or no text at all: followed as /effort, and named.
    for written in ("medium", "最高", 3, True, ["max"]):
        path.write_text(json.dumps({"weixin": {"reasoning_effort": written}}), encoding="utf-8")
        config = load_channels_config(path).weixin
        assert config.reasoning_effort == ""
        assert config.problems == (f"weixin.reasoning_effort 应为 {'、'.join(REASONING_EFFORTS)} 之一，现在是 "
                                   f"{json.dumps(written, ensure_ascii=False)}；暂按跟随 /effort 处理。",)


@pytest.mark.skipif(sys.platform != "darwin", reason="caffeinate is macOS")
def test_on_a_mac_the_channel_holds_off_idle_sleep_only_while_it_polls(ilink, tmp_path):
    from agent.channels.keep_awake import KeepAwake

    def holders() -> list[str]:
        listing = subprocess.run(["ps", "-ax", "-o", "command="], capture_output=True, text=True).stdout
        return [line for line in listing.splitlines() if line.startswith("/usr/bin/caffeinate -i -w ")
                and line.split()[-1] == str(os.getpid())]

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return "ok"

        channel = adapter(ilink, store, handler, awake=KeepAwake("test"))
        await channel.start()
        await until(lambda: channel.running, "online")
        assert len(holders()) == 1 and channel.status()["keep_awake"]
        await channel.stop()
        await until(lambda: not holders(), "released")

    asyncio.run(scenario())


def test_a_reply_is_split_the_way_people_text():
    assert chat_bubbles("哈哈，我在呢。\n\n今天怎么样？", 1800) == ["哈哈，我在呢。", "今天怎么样？"]
    # A few short lines read as separate texts; a list stays one message.
    assert chat_bubbles("好呀\n我刚查了一下\n明天会下雨", 1800) == ["好呀", "我刚查了一下", "明天会下雨"]
    assert chat_bubbles("要买的：\n- 牛奶\n- 面包", 1800) == ["要买的：\n- 牛奶\n- 面包"]
    # WeChat shows Markdown as written, so headings and emphasis markers go.
    assert chat_bubbles("## 结果\n\n**明天**有雨。", 1800) == ["结果", "明天有雨。"]
    # A long paragraph is cut at sentence ends; a short one stays whole.
    long = "今天天气不错，适合出去走走。你上次说想去公园看看樱花，现在正好是花期，要不要周末一起计划一下？我可以帮你查一下哪个公园人少一点。"
    assert "".join(chat_bubbles(long, 1800)) == long and len(chat_bubbles(long, 1800)) == 3
    assert chat_bubbles("嗯嗯，早点休息吧。", 1800) == ["嗯嗯，早点休息吧。"]
    assert chat_bubbles("Sure! It will rain. It costs 3.5 yuan at example.com, so take an umbrella with you today.", 1800) == [
        "Sure! It will rain.", "It costs 3.5 yuan at example.com, so take an umbrella with you today."]
    # Never more than the limit allows: neighbours join, and no message exceeds the length cap.
    many = "\n\n".join(f"第{i}条" for i in range(20))
    bubbles = chat_bubbles(many, 1800, max_bubbles=5)
    assert len(bubbles) == 5 and "\n".join(bubbles).split("\n") == [f"第{i}条" for i in range(20)]
    assert all(len(b) <= 50 for b in chat_bubbles("字" * 400, 50))


def test_the_reply_goes_out_as_short_messages_while_wechat_shows_typing(ilink, tmp_path):
    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return "哈哈，我在呢。\n\n今天怎么样？"

        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("在吗"))
            await until(lambda: ("typing", 2) in ilink.timeline, "typing stopped")
        finally:
            await channel.stop()
        texts = [value for kind, value in ilink.timeline if kind == "text"]
        assert texts == ["哈哈，我在呢。", "今天怎么样？"]
        first_text = next(i for i, (kind, _) in enumerate(ilink.timeline) if kind == "text")
        last_text = max(i for i, (kind, _) in enumerate(ilink.timeline) if kind == "text")
        assert ("typing", 1) in ilink.timeline[:first_text]
        assert ilink.timeline[-1] == ("typing", 2) and ilink.timeline.index(("typing", 2)) > last_text

    asyncio.run(scenario())


def test_only_wechat_conversations_are_told_to_talk_like_a_chat(tmp_path):
    prompts: dict[str, str] = {}

    class Agent:
        def __init__(self) -> None:
            self.context = AgentContext(system_prompt="system", max_messages=20, max_prompt_tokens=1000)
            self.context.set_stable_system_suffix("project guidance")
            self.llm = object()

        async def reply_stream(self, message):
            prompts[message.metadata["channel"]] = self.context.effective_system_prompt
            yield {"type": "chunk", "content": "ok"}
            yield {"type": "done", "content": "ok"}

    async def scenario():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path)
        await router.handle(ChannelMessage("weixin", OWNER, OWNER, "在吗", local_tools=True))
        await router.handle(ChannelMessage("qq", "peer", "peer", "hi", local_tools=True))

    asyncio.run(scenario())
    assert CHAT_STYLE in prompts["weixin"] and "project guidance" in prompts["weixin"]
    assert CHAT_STYLE not in prompts["qq"] and "project guidance" in prompts["qq"]


def test_wechat_guidance_precedes_channel_persona_and_chat_style(tmp_path):
    from agent.runtime.prompts import get_prompt_profile

    prompts = []

    class Agent:
        def __init__(self):
            profile = get_prompt_profile("lyra")
            state = profile.default_state()
            self.context = AgentContext()
            self.context.set_persona(state, profile.system_prompt(state))
            self.context.set_stable_system_suffix("PROJECT-GUIDANCE-MARKER")
            self.llm = object()

        async def reply_stream(self, message):
            prompts.append(self.context.effective_system_prompt)
            yield {"type": "chunk", "content": "ok"}
            yield {"type": "done", "content": "ok"}

    async def scenario():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path)
        await router.handle(ChannelMessage("weixin", OWNER, OWNER, "在吗", local_tools=True))

    asyncio.run(scenario())
    (prompt,) = prompts
    assert (
        prompt.index("[Identity]") < prompt.index("PROJECT-GUIDANCE-MARKER")
        < prompt.index('<persona-stable id="lyra-weixin"') < prompt.index(CHAT_STYLE)
    )
    assert prompt.endswith(CHAT_STYLE)


def test_files_go_out_encrypted_as_an_image_or_a_file_and_only_to_the_owner(ilink, tmp_path):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from agent.channels.manager import ChannelManager
    from agent.channels.router import active_channel_message
    from agent.channels.tools import register_channel_tools
    from agent.channels.config import ChannelsConfig
    from agent.runtime.tools.registry import ToolRegistry

    shared = tmp_path / "shared"
    (shared / "pictures").mkdir(parents=True)
    picture = shared / "pictures" / "cat.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(200)))
    notes = shared / "notes.txt"
    notes.write_text("买牛奶", encoding="utf-8")
    for hidden in (shared / ".astra" / "channels" / "weixin" / "account.json", shared / "Library" / "Keychains" / "login.db"):
        hidden.parent.mkdir(parents=True)
        hidden.write_text("secret", encoding="utf-8")

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return ""

        channel = adapter(ilink, store, handler, send_file_roots=(str(shared),))
        manager = ChannelManager(ChannelsConfig(weixin=channel.config), handler, adapters=[channel])
        registry = ToolRegistry()
        register_channel_tools(registry, lambda: manager)
        await channel.start()
        await until(lambda: channel.running, "online")

        async def send(path, sender=OWNER):
            token = active_channel_message.set(ChannelMessage(
                "weixin", sender, sender, "发给我", local_tools=sender == OWNER))
            try:
                return await registry.execute("channel_send_file", {"path": str(path)})
            finally:
                active_channel_message.reset(token)

        try:
            results = {name: await send(path) for name, path in
                       (("picture", picture), ("notes", notes),
                        ("login", shared / ".astra" / "channels" / "weixin" / "account.json"),
                        ("keychain", shared / "Library" / "Keychains" / "login.db"))}
            results["stranger"] = await send(picture, sender=STRANGER)
        finally:
            await channel.stop()
        return results

    results = asyncio.run(scenario())
    assert results["picture"]["error"] == "" and results["notes"]["error"] == ""
    for refused in ("login", "keychain"):
        assert "sensitive" in results[refused]["error"], refused
    assert "not allowed" in results["stranger"]["error"]

    image, document = (message["item_list"][0] for message in ilink.sent)
    assert [message["to_user_id"] for message in ilink.sent] == [OWNER, OWNER]
    assert image["type"] == 2 and document["type"] == 4
    assert document["file_item"]["file_name"] == "notes.txt" and document["file_item"]["len"] == str(len("买牛奶".encode()))
    assert [r["media_type"] for r in ilink.upload_requests] == [1, 3]
    # What reached the CDN decrypts, with the key the message carries, to the file itself.
    for item, source in ((image["image_item"], picture), (document["file_item"], notes)):
        key = bytes.fromhex(base64.b64decode(item["media"]["aes_key"]).decode())
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        plain = decryptor.update(ilink.uploads[item["media"]["encrypt_query_param"]]) + decryptor.finalize()
        assert plain[:-plain[-1]] == source.read_bytes()


def test_stopping_finishes_even_when_an_http_call_swallows_the_cancellation(ilink, tmp_path):
    import httpx

    class SwallowingClient(IlinkClient):
        """What an HTTP stack can do: turn a cancellation into an ordinary error."""

        async def send_typing(self, account, to, ticket, status):
            try:
                await asyncio.sleep(0.05)
                await super().send_typing(account, to, ticket, status)
            except asyncio.CancelledError:
                raise httpx.ReadError("connection closed") from None

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        started = asyncio.Event()

        async def handler(message, reply):
            started.set()
            while True:  # a turn still running when the desktop quits
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    raise httpx.ReadError("connection closed") from None

        channel = WeixinAdapter(WeixinConfig(enabled=True), handler, store=store,
                                client=SwallowingClient(base_url=ilink.base, cdn_url=ilink.cdn),
                                keep_awake=FakeAwake(), owner_retry=0.05, failure_delays=(0.01, 0.01),
                                pause=lambda _text: 0.0)
        await channel.start()
        await until(lambda: channel.running, "online")
        ilink.inbound.put(ilink.text_message("在吗"))
        await asyncio.wait_for(started.wait(), 5)
        loop = asyncio.get_running_loop()
        began = loop.time()
        await asyncio.wait_for(channel.stop(), 20)
        assert loop.time() - began < 12
        assert channel.status()["state"] == "stopped"

    asyncio.run(scenario())


def test_a_voice_note_is_spoken_and_sent_as_audio_and_needs_no_text(ilink, tmp_path):
    import math
    import struct

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from agent.channels.config import ChannelsConfig
    from agent.channels.manager import ChannelManager
    from agent.channels.router import active_channel_message
    from agent.channels.tools import register_channel_tools
    from agent.runtime.tools.registry import ToolRegistry

    rate = 24000
    tone = b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 330 * i / rate))) for i in range(rate // 2))
    spoken: list[str] = []

    async def speaker(text):
        spoken.append(text)
        return tone, rate

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return ""

        channel = adapter(ilink, store, handler)
        manager = ChannelManager(ChannelsConfig(weixin=channel.config), handler, adapters=[channel])
        registry = ToolRegistry()
        register_channel_tools(registry, lambda: manager, speaker=speaker)
        await channel.start()
        await until(lambda: channel.running, "online")

        async def call(arguments, channel_name="weixin", sender=OWNER):
            token = active_channel_message.set(ChannelMessage(
                channel_name, sender, sender, "用语音说", local_tools=channel_name == "weixin" and sender == OWNER))
            try:
                return await registry.execute("channel_send_file", arguments)
            finally:
                active_channel_message.reset(token)

        try:
            sent = await call({"speak": "**晚安**，早点休息 😴"})
            both = await call({"speak": "你好", "path": str(tmp_path)})
            neither = await call({})
        finally:
            await channel.stop()
        return sent, both, neither

    sent, both, neither = asyncio.run(scenario())
    assert sent["error"] == "" and spoken == ["晚安，早点休息"], "markup and emoji are not read out"
    assert "either path" in both["error"] and "either path" in neither["error"]
    note = ilink.sent[-1]["item_list"][0]
    assert note["type"] == 4 and note["file_item"]["file_name"].startswith("语音 ")
    key = bytes.fromhex(base64.b64decode(note["file_item"]["media"]["aes_key"]).decode())
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    audio = decryptor.update(ilink.uploads[note["file_item"]["media"]["encrypt_query_param"]]) + decryptor.finalize()
    audio = audio[:-audio[-1]]
    if sys.platform == "darwin":
        assert note["file_item"]["file_name"].endswith(".m4a") and audio[4:8] == b"ftyp"
    else:
        assert note["file_item"]["file_name"].endswith(".wav") and audio[:4] == b"RIFF"


def test_a_turn_that_answered_with_a_voice_note_alone_sends_no_placeholder(tmp_path):
    from agent.channels.router import channel_turn_media

    class Agent:
        def __init__(self) -> None:
            self.context = AgentContext(system_prompt="system", max_messages=20, max_prompt_tokens=1000)
            self.llm = object()

        async def reply_stream(self, message):
            channel_turn_media.get().append("voice")  # what channel_send_file records
            yield {"type": "done", "content": ""}

    async def scenario():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path)
        return await router.handle(ChannelMessage("weixin", OWNER, OWNER, "用语音说晚安", local_tools=True))

    assert asyncio.run(scenario()) == ""


def test_voice_notes_are_wechat_only(tmp_path):
    from agent.channels.config import ChannelsConfig, OneBotConfig
    from agent.channels.manager import ChannelManager
    from agent.channels.router import active_channel_message
    from agent.channels.tools import register_channel_tools
    from agent.runtime.tools.registry import ToolRegistry

    async def scenario():
        async def handler(message, reply=None):
            return ""

        manager = ChannelManager(ChannelsConfig(onebot=OneBotConfig(send_files_enabled=True, file_allow_users=("10001",),
                                                                   send_file_roots=(str(tmp_path),))), handler, adapters=[])
        registry = ToolRegistry()
        register_channel_tools(registry, lambda: manager, speaker=None)
        token = active_channel_message.set(ChannelMessage("qq", "10001", "10001", "发语音"))
        try:
            return await registry.execute("channel_send_file", {"speak": "你好"})
        finally:
            active_channel_message.reset(token)

    assert "only available in WeChat" in asyncio.run(scenario())["error"]


def test_a_wechat_turn_runs_on_the_channel_model_and_hands_the_window_its_own_back(tmp_path):
    from types import SimpleNamespace

    seen: dict[str, tuple] = {}
    window_llm = SimpleNamespace(config=SimpleNamespace(context_limit=None))
    chat_llm = SimpleNamespace(config=SimpleNamespace(context_limit=32_768, max_tokens=4096, model="small",
                                                      provider="openai-compatible", auto_compact_token_limit=None))

    class Agent:
        def __init__(self) -> None:
            self.context = AgentContext(system_prompt="system", max_messages=20, max_prompt_tokens=100_000)
            self.llm = window_llm

        async def reply_stream(self, message):
            seen[message.metadata["channel"]] = (self.llm, self.context.compressor.llm, self.context.max_prompt_tokens)
            yield {"type": "done", "content": "ok"}

    agent = Agent()
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path,
                                model_for=lambda channel: chat_llm if channel == "weixin" else None)

    async def scenario():
        await router.handle(ChannelMessage("weixin", OWNER, OWNER, "在吗", local_tools=True))
        await router.handle(ChannelMessage("qq", "peer", "peer", "hi", local_tools=True))

    asyncio.run(scenario())
    assert seen["weixin"][:2] == (chat_llm, chat_llm) and seen["weixin"][2] == 16_384
    assert seen["qq"] == (window_llm, window_llm, 100_000)
    assert agent.llm is window_llm


def test_the_wechat_model_setting_is_kept_beside_the_other_settings(tmp_path):
    from agent.channels.config import load_channels_config, set_channel_setting

    path = tmp_path / "channels.json"
    path.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False}}), encoding="utf-8")
    set_channel_setting("weixin", "model", " deepseek::deepseek-flash ", path)
    config = load_channels_config(path).weixin
    assert (config.model, config.enabled, config.keep_awake) == ("deepseek::deepseek-flash", True, False)
    set_channel_setting("weixin", "model", "", path)
    assert load_channels_config(path).weixin.model == ""


def test_a_media_upload_tries_a_passing_server_error_again_and_says_why_it_gave_up(ilink, monkeypatch):
    from agent.channels import weixin
    from agent.channels.weixin import WeixinError

    monkeypatch.setattr(weixin, "_UPLOAD_PAUSE", 0)
    url = f"{ilink.cdn}/upload?encrypted_query_param=up-1&filekey=k"

    async def scenario():
        client = IlinkClient(base_url=ilink.base, cdn_url=ilink.cdn)
        try:
            ilink.upload_failures = [(500, {}, b"<html> busy </html>")]
            assert await client.upload(url, b"x" * 16) == "enc-1"
            assert ilink.upload_attempts == 2

            ilink.upload_failures = [(500, {"x-error-message": "upload busy"}, b"")] * 3
            with pytest.raises(WeixinError, match=r"failed after 3 tries \(HTTP 500: upload busy\)"):
                await client.upload(url, b"x" * 16)
            assert ilink.upload_attempts == 5

            ilink.upload_failures = [(400, {"x-error-message": "bad filekey"}, b"")]
            with pytest.raises(WeixinError, match=r"was refused \(HTTP 400: bad filekey\)"):
                await client.upload(url, b"x" * 16)
            assert ilink.upload_attempts == 6, "a refusal is not tried again"
            assert list(ilink.uploads) == ["enc-1"]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_sending_a_file_is_not_journaled_as_changing_it(tmp_path):
    from types import SimpleNamespace

    from agent.channels.base import FilePolicy
    from agent.channels.router import active_channel_message
    from agent.channels.tools import register_channel_tools
    from agent.runtime.react import ReActAgent
    from agent.runtime.tools.registry import ToolDef, ToolRegistry

    picture = tmp_path / "cat.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(64))
    sent: list[str] = []

    class Manager:
        def file_policy(self, channel):
            return FilePolicy(enabled=True, recipients=(OWNER,), roots=(str(tmp_path),), max_bytes=1 << 20)

        async def send_file(self, message, path, name):
            sent.append(path)
            return {"status": "sent"}

    async def edit_probe(path=""):
        return path

    registry = ToolRegistry()
    register_channel_tools(registry, lambda: Manager())
    registry.register(ToolDef(name="edit_probe", description="test mutation", fn=edit_probe, risk="write", group="files",
                              parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}))
    llm = SimpleNamespace(config=SimpleNamespace(model="fake", capabilities=frozenset()))
    agent = ReActAgent("agent", llm, registry, system_prompt="base")  # type: ignore[arg-type]

    async def scenario():
        token = active_channel_message.set(ChannelMessage("weixin", OWNER, OWNER, "把图发我", local_tools=True))
        try:
            shared = await agent._execute_tool_call({"id": "send", "name": "channel_send_file",
                                                     "arguments": json.dumps({"path": str(picture)})})
            required_after_send = agent._verification_required
            edited = await agent._execute_tool_call({"id": "edit", "name": "edit_probe", "arguments": '{"path":"notes.md"}'})
        finally:
            active_channel_message.reset(token)
        return shared, required_after_send, edited

    shared, required_after_send, edited = asyncio.run(scenario())
    assert shared["error"] == "" and sent == [str(picture.resolve())]
    assert "coding_change_journal" not in shared and "Coding change journal" not in shared.get("tool_output", "")
    assert required_after_send is False
    assert edited["coding_change_journal"] == ["notes.md"], "a tool that writes its path is still journaled"


def test_while_an_approval_waits_only_the_askers_approval_word_answers_it(ilink, tmp_path):
    from agent.channels.approvals import ChatApproval, approval_reply

    answers: list[str] = []
    turns: list[str] = []
    decided = asyncio.Event()
    delivered = asyncio.Event()

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            turns.append(message.text)
            if message.text == "写文件":
                def answer(decision):
                    answers.append(decision)
                    decided.set()
                owner = ChatApproval(message, answer)
                await channel.ask_approval(message, "需要你批准：写文件", owner)
                delivered.set()
                await decided.wait()
                await channel.end_approval(owner)
            return ""

        channel = adapter(ilink, store, handler, allow_users=(OWNER, STRANGER))
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            ilink.inbound.put(ilink.text_message("写文件"))
            await asyncio.wait_for(delivered.wait(), 5)
            assert ilink.replies_to(OWNER) == ["需要你批准：写文件"]
            ilink.inbound.put(ilink.text_message("好的我看看"))
            ilink.inbound.put(ilink.text_message("同意", sender=STRANGER))
            ilink.inbound.put(ilink.text_message("同意！", context_token="ctx-yes"))
            await until(lambda: answers == ["once"], "the owner's answer")
            await until(lambda: len(turns) == 3, "the other two messages are ordinary turns")
        finally:
            await channel.stop()

    asyncio.run(scenario())
    assert turns == ["写文件", "好的我看看", "同意"], "neither the chat nor a stranger's word answered it"
    assert answers == ["once"]
    assert [approval_reply(word) for word in ("拒绝", " no ", "同意。", "同意这个吗")] == ["deny", "deny", "once", None]


@pytest.mark.parametrize(("case", "chat_once"), [
    ("complete", True), ("body-over", False), ("truncated", False), ("redacted", False),
    ("unsupported", False), ("group", False), ("wrong-peer", False), ("transport-limit", False),
    ("unsent", False), ("metadata-over", False), ("transport-bytes", False), ("secret", False),
])
def test_chat_draft_must_fit_and_reach_only_the_requester_before_approval(case, chat_once):
    from agent.channels.approvals import await_chat_approval

    envelope = {"to": "original", "cc": "copy", "bcc": "blind-private", "subject": "topic", "via": "service",
                "text": "x" * 799 + "…"}  # An actual trailing ellipsis at the body limit isn't a clipped preview.
    if case == "body-over":
        envelope["text"] += "!"
    elif case == "truncated":
        envelope["truncated"] = True
    elif case == "redacted":
        envelope = {"truncated": True}
    elif case == "unsupported":
        envelope["other"] = "NEVER-ECHO"
    elif case == "metadata-over":
        envelope["subject"] = "NEVER-ECHO" * 501
    elif case == "transport-bytes":
        envelope["text"] = "字" * 800
    message = ChannelMessage("weixin", "room" if case in {"group", "wrong-peer"} else OWNER, OWNER, "fixture",
                             is_group=case == "group", local_tools=case not in {"group", "wrong-peer"})

    async def scenario():
        decision = asyncio.get_running_loop().create_future()
        ready = asyncio.Event()
        captured = []

        def settle(value):
            decision.set_result(value)
            return True

        class Chat:
            approval_prompt_limit = 100 if case == "transport-limit" else 1_800

            async def ask_approval(self, target, prompt, answer):
                assert target is message
                captured.append((prompt, answer))
                ready.set()
                if case == "unsent":
                    raise WeixinError("fixture send failed")

            async def end_approval(self, target, notice=""):
                pass

        task = asyncio.create_task(await_chat_approval(Chat(), message, {
            "choices": ["once", "deny"], "consequential": "send", "draft": envelope,
            "risk": "secret" if case == "secret" else "write",
        }, decision, settle, timeout=1, resolve_delivery=lambda choice, _identity: settle(choice)))
        await asyncio.wait_for(ready.wait(), 1)
        prompt, answer = captured[0]
        assert "NEVER-ECHO" not in prompt
        if chat_once:
            for label, key in [("发给", "to"), ("抄送", "cc"), ("密送", "bcc"), ("主题", "subject"), ("通过", "via")]:
                assert f"{label}：{envelope[key]}" in prompt
            assert envelope["text"] in prompt and "“发送”发出" in prompt
            assert answer("session", "wire-reply") is False
            assert answer("once", "wire-reply")
        else:
            if case != "unsent":
                assert "blind-private" not in prompt and "“发送”发出" not in prompt
            assert answer("once", "wire-reply") is False and not decision.done()
            if case == "body-over":
                settle("once")  # A complete desktop disclosure can still win.
            else:
                assert answer("deny")
        assert await task == ("once" if chat_once or case == "body-over" else "deny")

    asyncio.run(scenario())


def _inert_approval_adapter(send):
    from email.utils import formatdate
    from agent.channels.weixin import _IlinkResponse, _IlinkTiming

    async def handle(_message, _reply):
        return ""

    channel = WeixinAdapter(WeixinConfig(), handle)
    channel._state = "online"
    channel._account = WeixinAccount("bot", "", "", OWNER)
    channel._client = object()
    channel._poll_second = 1800000000
    channel._poll_has_date = True

    async def no_typing(*args):
        pass

    async def deliver(*args):
        await send(*args)
        channel._poll_second = 1800000002
        channel._poll_timing = _IlinkTiming(1800000002000, 1800000005000, 3.0)
        return _IlinkResponse({"ret": 0}, formatdate(1800000000, usegmt=True),
                              _IlinkTiming(1800000000000, 1800000000000, 0.0))

    channel._typing, channel._send_piece = no_typing, deliver
    return channel


def test_shell_credential_hint_reaches_weixin_before_preview_truncation(tmp_path):
    from types import SimpleNamespace
    from agent.channels.approvals import await_chat_approval
    from agent.runtime.approval_inbox import safe_approval_request
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolRegistry

    async def scenario():
        cards = []
        channel_message = ChannelMessage("weixin", OWNER, OWNER, "合成审批", local_tools=True)

        async def send(_client, _account, sender, prompt):
            assert sender == OWNER
            cards.append(prompt)
            delivered.set()

        channel = _inert_approval_adapter(send)
        channel.store = WeixinStore(tmp_path / "weixin")
        registry = ToolRegistry()
        register_code_tools(registry, SimpleNamespace(workdir=str(tmp_path)))
        delivered = asyncio.Event()

        async def approve(request):
            decision = asyncio.get_running_loop().create_future()
            waiting = asyncio.create_task(await_chat_approval(
                channel, channel_message, safe_approval_request(request), decision, decision.set_result, timeout=1))
            await asyncio.wait_for(delivered.wait(), 1)
            decision.set_result("deny")
            return await waiting

        registry.set_approval_handler(approve)
        # The sample command has no destination and the only approval answer is deny.
        for command in ("curl " + "a" * 1100 + " --upload-file .env " + "b" * 1100,
                        "cat .env", "printf 'curl .env'", "curl --version"):
            delivered.clear()
            result = await registry.execute("execute_shell", {"command": command, "justification": "复核\u200b样本"})
            assert result["error_type"] == "approval_denied"
        assert ["可能向外发送凭证" in card for card in cards] == [True, False, False, False]
        assert all(r"复核\u{200B}样本" in card and "卡号 #" in card for card in cards)

    asyncio.run(scenario())


@pytest.mark.parametrize("allow_users", [(), (STRANGER,)])
def test_bare_approval_logs_timing_and_route_without_message_or_tokens(tmp_path, caplog, allow_users):
    from agent.channels.approvals import ChatApproval

    async def scenario():
        async def send(*_args):
            pass

        channel = _inert_approval_adapter(send)
        channel.config = WeixinConfig(allow_users=allow_users)
        channel.store = WeixinStore(tmp_path / "weixin")
        message = {"from_user_id": OWNER, "context_token": "fixture-private-token", "create_time_ms": 1800000005000,
                   "item_list": [{"type": 1, "text_item": {"text": "同意"}}]}
        assert not await channel._answered_approval({**message, "message_id": "no-card"})
        choices = []
        owner = ChatApproval(ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True), choices.append)
        assert await channel.ask_approval(owner.message, "审批", owner)
        assert await channel._answered_approval({**message, "message_id": "needs-code",
                                               "create_time_ms": "fixture-invalid-time"})
        assert await channel._answered_approval({**message, "message_id": "accepted"})
        assert choices == ["once"]
        await channel.end_approval(owner)

    with caplog.at_level("INFO", logger="agent.channels.weixin"):
        asyncio.run(scenario())
    messages = [e.getMessage() for e in caplog.records if e.name == "agent.channels.weixin"]
    assert len(messages) == 3
    for event, branch in zip(messages, ("no_card_chat", "requires_code", "accepted"), strict=True):
        assert f"branch={branch}" in event
        assert all(secret not in event for secret in ("同意", "once", "fixture-private-token", "fixture-invalid-time", OWNER))
    assert "create_time_ms=None" in messages[1]
    assert all(field in messages[2] for field in ("poll_date_second=1800000002", "create_time_ms=1800000005000",
                                                  "delivered_second=1800000000", "send_after=1800000000",
                                                  "send_after_source=registration_poll_date",
                                                  "reply_upper_ok=True", "delivered_before_reply=True",
                                                  "send_after_le_delivered=True"))


def test_bare_approval_log_captures_disagreeing_ilink_clocks(tmp_path, caplog):
    from agent.channels.approvals import ChatApproval

    async def scenario(fake):
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(fake, store)
        turns, choices = [], []

        async def handle(message, _reply):
            turns.append(message.text)
            return ""

        channel = adapter(fake, store, handle)
        await channel.start()
        try:
            fake.inbound.put(fake.text_message("开始"))
            await until(lambda: turns == ["开始"], "first poll delivered")
            fake.clock_ms += 300_000  # The iLink Date is far ahead of the adapter's wall clock.
            originated = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
            owner = ChatApproval(originated, choices.append, code="4712")
            assert await channel.ask_approval(originated, "审批", owner)
            await asyncio.sleep(2.2)
            reply = fake.text_message("同意", context_token="fixture-private-token")
            reply["create_time_ms"] = time.time_ns() // 1_000_000
            fake.inbound.put(reply)
            await until(lambda: choices == ["once"], "bare reply accepted on local timing")
            await channel.end_approval(owner)
        finally:
            await channel.stop()

    first_host_ms = int(time.time() * 1000)
    fake = FakeIlink(include_date=True, send_date_skew_seconds=-2)
    try:
        with caplog.at_level("INFO", logger="agent.channels.weixin"):
            asyncio.run(scenario(fake))
    finally:
        fake.close()
    last_host_ms = int(time.time() * 1000)
    log, = [record.getMessage() for record in caplog.records if record.getMessage().startswith("weixin bare approval ")]
    fields = dict(field.split("=", 1) for field in log.split()[3:])
    assert fields["branch"] == "accepted" and fields["send_after_source"] == "pre_send_client_server_second"
    assert fields["getupdates_has_date"] == fields["sendmessage_has_date"] == "True"
    assert fields["reply_upper_ok"] == fields["clock_guard_ok"] == "True"
    assert fields["delivered_before_reply"] == fields["send_after_le_delivered"] == "False"
    assert int(fields["reply_after_card_ms"]) == int(fields["create_time_ms"]) - int(fields["sendmessage_returned_ms"])
    for endpoint in ("getupdates", "sendmessage"):
        assert first_host_ms <= int(fields[f"{endpoint}_started_ms"]) <= int(fields[f"{endpoint}_returned_ms"]) <= last_host_ms
    assert "fixture-private-token" not in log and "同意" not in log and "#4712" not in log


@pytest.mark.parametrize(("first_draft", "second_draft"), [(True, False), (False, True), (True, True)])
def test_competing_chat_approvals_never_replace_or_close_a_blocked_sender(first_draft, second_draft):
    from agent.channels.approvals import await_chat_approval

    async def scenario():
        entered, release, owner_delivered, second_checked = (asyncio.Event() for _ in range(4))
        delivered, attempts = [], []

        async def send(_client, _account, sender, prompt):
            assert sender == OWNER
            attempts.append(prompt)
            if "FIRST" in prompt:
                entered.set()
                await release.wait()
                owner_delivered.set()
            delivered.append(prompt)

        channel = _inert_approval_adapter(send)
        ask = channel.ask_approval

        async def observed_ask(message, prompt, answer):
            if "SECOND" in prompt:
                second_checked.set()
            return await ask(message, prompt, answer)

        channel.ask_approval = observed_ask
        message = ChannelMessage("weixin", OWNER, OWNER, "same turn", local_tools=True)

        def start(title, draft):
            decision = asyncio.get_running_loop().create_future()
            request = {"approval_title": title, **({"draft": {"text": title}} if draft else {})}
            return decision, asyncio.create_task(await_chat_approval(channel, message, request, decision, decision.set_result, timeout=1))

        first, a = start("FIRST", first_draft)
        await asyncio.wait_for(entered.wait(), 0.5)
        second, b = start("SECOND", second_draft)
        await asyncio.wait_for(second_checked.wait(), 0.5)
        try:
            second.set_result("once")  # desktop can settle B without waiting behind A's send
            assert await asyncio.wait_for(b, 0.5) == "once"
            assert len(attempts) == 1 and delivered == [] and OWNER in channel._typing_paused
            release.set()
            await asyncio.wait_for(owner_delivered.wait(), 0.5)
            assert await channel._answered_approval({"from_user_id": OWNER, "message_id": "deny-first", "create_time_ms": 1800000005000,
                                                    "item_list": [{"type": 1, "text_item": {"text": "拒绝"}}]})
            assert await a == "deny" and first.result() == "deny"
            assert channel._approvals == {} and not channel._typing_paused
        finally:
            release.set()
            if not first.done():
                first.set_result("deny")
            await a

    asyncio.run(scenario())


@pytest.mark.parametrize("finish", ["timeout", "desktop", "cancel"])
def test_chat_approval_releases_only_its_own_registration_on_blocked_delivery(finish):
    from agent.channels.approvals import await_chat_approval

    async def scenario():
        entered, allow_delivery = asyncio.Event(), asyncio.Event()

        async def send(_client, _account, _sender, prompt):
            if "BLOCKED" in prompt:
                entered.set()
                await allow_delivery.wait()

        channel = _inert_approval_adapter(send)
        decision = asyncio.get_running_loop().create_future()
        message = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
        task = asyncio.create_task(await_chat_approval(
            channel, message, {"approval_title": "BLOCKED"}, decision, decision.set_result, timeout=0.05 if finish == "timeout" else 2))
        await asyncio.wait_for(entered.wait(), 0.5)
        if finish == "timeout":
            await asyncio.sleep(0.08)
            assert not decision.done() and not task.done()
            allow_delivery.set()
        if finish == "desktop":
            decision.set_result("once")
        if finish == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif finish == "timeout":
            with pytest.raises(ApprovalError) as caught:
                await asyncio.wait_for(task, 0.5)
            assert caught.value.code == "approval_timeout"
        else:
            assert await asyncio.wait_for(task, 0.5) == "once"
        assert not channel._approvals and not channel._typing_paused

    asyncio.run(scenario())


def test_stale_chat_denial_and_cleanup_do_not_touch_next_registration():
    from agent.channels.approvals import ChatApproval

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        sent, answers = [], []

        async def send(_client, _account, _sender, prompt):
            sent.append(prompt)

        async def remember(_sender, _message):
            started.set()
            await release.wait()

        channel = _inert_approval_adapter(send)
        channel._remember_token = remember
        message = ChannelMessage("weixin", OWNER, OWNER, "same turn", local_tools=True)
        a, b = ChatApproval(message, answers.append), ChatApproval(message, answers.append)
        assert await channel.ask_approval(message, "A", a)
        stale = asyncio.create_task(channel._answered_approval({"from_user_id": OWNER, "message_id": "old",
            "create_time_ms": 1800000005000, "item_list": [{"type": 1, "text_item": {"text": "拒绝"}}]}))
        await asyncio.wait_for(started.wait(), 0.5)
        await channel.end_approval(a)
        assert await channel.ask_approval(message, "B", b)
        await channel.end_approval(a, "stale notice")
        release.set()
        assert await stale and not answers and channel._approvals[OWNER].owner is b
        await channel.end_approval(b)
        assert not await channel.ask_approval(message, "stale prompt", a)
        assert sent[:2] == ["A", "B"] and "这张审批已经结束" in sent[2] and not channel._typing_paused

    asyncio.run(scenario())


def test_weixin_rejected_chat_answer_keeps_listening_for_denial():
    from agent.channels.approvals import ChatApproval

    # Only the pending-answer lookup is exercised, with no iLink client/transport.
    async def send(*_args):
        pass

    adapter = _inert_approval_adapter(send)
    seen = []

    def answer(choice):
        seen.append(choice)
        return choice == "deny"

    owner = ChatApproval(ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True), answer, delivered=True)
    assert asyncio.run(adapter.ask_approval(owner.message, "审批", owner))
    for index, text in enumerate(("发送", "丢弃")):
        message = {"from_user_id": OWNER, "message_id": str(index), "create_time_ms": 1800000005000,
                   "item_list": [{"type": 1, "text_item": {"text": text}}]}
        assert asyncio.run(adapter._answered_approval(message))
    assert seen == ["once", "deny"] and owner.closed and adapter._approvals[OWNER].owner is owner


def test_no_answer_in_time_expires_the_person_hears_about_it_and_keys_stay_hidden():
    from agent.channels.approvals import await_chat_approval

    said: list[tuple[str, str]] = []

    class Chat:
        async def ask_approval(self, message, prompt, answer):
            said.append(("ask", prompt))

        async def end_approval(self, message, notice=""):
            said.append(("end", notice))

    async def scenario():
        decision = asyncio.get_running_loop().create_future()

        def resolve(value):
            if decision.done():
                return False
            decision.set_result(value)
            return True

        request = {"approval_title": "在受保护主机上运行 shell 命令", "reason": "该命令将在宿主机运行",
                   "target": "curl -H 'Authorization: Bearer abcdefgh12345678' https://example.com; "
                             "OPENAI=sk-proj1234abcdEFGHijklMNOP5678 GITHUB_TOKEN=ghp_zyxw9876 "
                             "git clone https://me:hunter22@example.com/r.git"}
        message = ChannelMessage("weixin", OWNER, OWNER, "查一下", local_tools=True)
        return await await_chat_approval(Chat(), message, request, decision, resolve, timeout=0.05)

    with pytest.raises(ApprovalError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "approval_timeout"
    (ask, prompt), (end, notice) = said
    assert (ask, end) == ("ask", "end") and prompt.startswith("需要你批准：在受保护主机上运行 shell 命令")
    for secret in ("abcdefgh12345678", "EFGHijklMNOP5678", "ghp_zyxw9876", "hunter22"):
        assert secret not in prompt, secret
    # What the command does stays readable.
    for kept in ("curl -H 'Authorization: Bearer …' https://example.com", "OPENAI=sk-proj1…", "GITHUB_TOKEN=…",
                 "git clone https://me:…@example.com/r.git"):
        assert kept in prompt, (kept, prompt)
    assert "没有执行" in notice


@pytest.mark.parametrize("failure", ["send_error", "not_sent", "no_adapter"])
def test_unavailable_weixin_presentation_expires_without_a_chat_vote(failure):
    from agent.channels.approvals import await_chat_approval

    async def scenario():
        notices = []

        class Chat:
            async def ask_approval(self, _message, _prompt, _answer):
                if failure == "not_sent":
                    return False
                raise WeixinError("fixture send failed")

            async def end_approval(self, _owner, notice=""):
                notices.append(notice)

        decision = asyncio.get_running_loop().create_future()
        chat = None if failure == "no_adapter" else Chat()
        waiting = await_chat_approval(chat, ChannelMessage("weixin", OWNER, OWNER, "查一下", local_tools=True),
                                      {"target": "ls"}, decision, decision.set_result, timeout=0.04)
        with pytest.raises(ApprovalError) as exc:
            await asyncio.wait_for(waiting, 0.5)
        assert exc.value.code == "approval_timeout"
        assert notices == ([] if chat is None else [""])

    asyncio.run(scenario())


def test_wechat_conversations_use_the_wechat_version_of_the_persona_and_keep_it(tmp_path, monkeypatch):
    from agent.cli import persona_preferences
    from agent.runtime.prompts import prompt_profiles, selectable_prompt_profiles

    variant = next(profile for profile in prompt_profiles().values() if profile.channel == "weixin")
    persona = prompt_profiles()[variant.name.removesuffix("-weixin")]
    prompts: dict[str, list[str]] = {"weixin": [], "qq": []}

    class Agent:
        def __init__(self) -> None:
            state = persona.default_state()
            self.context = AgentContext(system_prompt="", max_messages=20, max_prompt_tokens=100_000)
            self.context.set_persona(state, persona.system_prompt(state))
            self.llm = object()

        async def reply_stream(self, message):
            prompts[message.metadata["channel"]].append(self.context.system_prompt)
            self.context.add_user(message.get_text())
            self.context.add_assistant("ok")
            yield {"type": "done", "content": "ok"}

    async def talk(router):
        await router.handle(ChannelMessage("weixin", OWNER, OWNER, "在吗", local_tools=True))
        await router.handle(ChannelMessage("qq", "peer", "peer", "hi", local_tools=True))

    window = Agent()
    asyncio.run(talk(AgentChannelRouter(window, asyncio.Lock(), tmp_path)))
    # Opened again later (a restart): the conversation is already on the WeChat version and stays byte-identical.
    asyncio.run(talk(AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path)))

    first, again = prompts["weixin"]
    assert first == again == variant.system_prompt(variant.default_state())
    assert prompts["qq"] == [window.context.system_prompt] * 2, "other channels keep the selected persona"
    assert variant.name not in selectable_prompt_profiles() and persona.name in selectable_prompt_profiles()
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    with pytest.raises(ValueError):
        persona_preferences.save_selected_persona(variant.name)


def test_a_kaomoji_is_never_split_across_messages():
    reply = "先别想任何事了，喝口水，靠一会儿。好消息之后还压着一整天的会，你这情绪都被榨干了吧 (´;ω;`) 晚饭吃了没？没吃的话我盯着你去吃！！"
    bubbles = chat_bubbles(reply, limit=1800)
    assert any("(´;ω;`)" in bubble for bubble in bubbles), bubbles
    assert "".join(bubbles).replace(" ", "") == reply.replace(" ", "")
    assert any(bubble.endswith("盯着你去吃！！") for bubble in bubbles), "a run of marks stays with its sentence"
    assert chat_bubbles("Version 3.14 is out. It runs on Python 3.11 and fixes the parser; try it now please.", limit=1800)[0].startswith("Version 3.14 is out.")


def _desktop_host(fake, store, handler):
    return WeixinAdapter(WeixinConfig(enabled=True), handler, store=store, client=client(fake), keep_awake=FakeAwake(),
                         owner_retry=0.05, failure_delays=(0.01, 0.01), pause=lambda _text: 0.0, priority=True)


def test_the_desktop_channel_host_takes_wechat_over_and_gives_it_back_when_it_stops(ilink, tmp_path, monkeypatch):
    from agent.channels import weixin

    monkeypatch.setattr(weixin, "_HOST_CHECK_SECONDS", 0.05)
    answered: list[tuple[str, str]] = []

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        def handler_for(name):
            async def handler(message, reply):
                answered.append((name, message.text))
                return f"{name}:{message.text}"
            return handler

        terminal = adapter(ilink, store, handler_for("terminal"))
        await terminal.start()
        await until(lambda: terminal.running, "an old terminal backend polls WeChat")
        ilink.inbound.put(ilink.text_message("before"))
        await until(lambda: ("terminal", "before") in answered, "the terminal answers")

        host = _desktop_host(ilink, WeixinStore(tmp_path / "weixin"), handler_for("host"))
        await host.start()
        await until(lambda: host.running, "the desktop's host takes over")
        assert terminal.status()["state"] == "standby"
        ilink.inbound.put(ilink.text_message("after"))
        await until(lambda: ("host", "after") in answered, "the host answers")
        await asyncio.sleep(0.3)
        assert terminal.status()["state"] == "standby", "it does not take WeChat back while the host runs"

        await host.stop()
        await until(lambda: terminal.running, "the terminal takes over again once the host is gone")
        await terminal.stop()

    asyncio.run(scenario())
    assert answered == [("terminal", "before"), ("host", "after")]


def test_a_turn_in_progress_is_answered_before_the_channel_is_handed_over(ilink, tmp_path, monkeypatch):
    from agent.channels import weixin

    monkeypatch.setattr(weixin, "_HOST_CHECK_SECONDS", 0.05)
    answered: list[tuple[str, str]] = []
    release = asyncio.Event()

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def slow(message, reply):
            await release.wait()
            answered.append(("terminal", message.text))
            return "done"

        async def fast(message, reply):
            answered.append(("host", message.text))
            return "ok"

        terminal = adapter(ilink, store, slow)
        await terminal.start()
        await until(lambda: terminal.running, "online")
        ilink.inbound.put(ilink.text_message("一个长任务"))
        await until(lambda: terminal._busy, "the turn started")

        host = _desktop_host(ilink, WeixinStore(tmp_path / "weixin"), fast)
        await host.start()
        await asyncio.sleep(0.3)
        assert not host.running, "the host waits for the turn in progress"
        release.set()
        await until(lambda: host.running, "then it takes over")
        assert ilink.replies_to(OWNER) == ["done"]
        ilink.inbound.put(ilink.text_message("下一条"))
        await until(lambda: ("host", "下一条") in answered, "the host answers the next one")
        await host.stop()
        await terminal.stop()

    asyncio.run(scenario())
    assert answered == [("terminal", "一个长任务"), ("host", "下一条")], "each message answered once"


def test_wire_creation_time_and_card_bound_retry(ilink, tmp_path):
    from agent.channels.approvals import ChatApproval

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, choices = [], []

        async def handle(message, _reply):
            turns.append(message.text)
            return ""

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            fixture = Path(__file__).with_name("fixtures") / "weixin-getupdates-text.json"
            plain, quoted = json.loads(fixture.read_text())["msgs"]
            ilink.clock_ms = plain["create_time_ms"] - 5000
            message = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
            a = ChatApproval(message, choices.append)
            assert await channel.ask_approval(message, "审批 A", a)
            ilink.clock_ms = plain["create_time_ms"]
            ilink.inbound.put({**plain, "group_id": "fixture-room", "message_id": 91})
            ilink.inbound.put(quoted)
            await until(lambda: turns == ["同意"], "quoted text stays a conversation turn")
            ilink.inbound.put(plain)
            await until(lambda: choices == ["once"], "unquoted wire-shaped reply routes by creation time")
            await channel.end_approval(a)
            b = ChatApproval(message, choices.append)
            assert await channel.ask_approval(message, "审批 B", b)
            for index, stamp in enumerate((None, "1800000008000", 1800000004, True, ilink.clock_ms, ilink.clock_ms + 90000)):
                reply = ilink.text_message("本会话", message_id=f"ambiguous-{index}")
                if stamp is None:
                    del reply["create_time_ms"]
                else:
                    reply["create_time_ms"] = stamp
                # Newer item/update times are never authority for the outer bare word.
                reply.update(update_time_ms=ilink.clock_ms)
                reply["item_list"][0]["create_time_ms"] = ilink.clock_ms
                ilink.inbound.put(reply)
                await until(lambda expected=index + 1: sum("重新回复" in t for t in ilink.replies_to(OWNER)) == expected,
                            "ambiguous reply stays pending and gets a retry instruction")
            assert choices == ["once"] and not b.closed
            code = re.search(r"#[0-9]{4}\b", ilink.replies_to(OWNER)[-1]).group()
            await channel.end_approval(b)
            c = ChatApproval(message, choices.append)
            assert await channel.ask_approval(message, "审批 C", c)
            ilink.inbound.put(ilink.text_message(f"同意 {code}"))
            await until(lambda: any("这张审批已经结束" in text for text in ilink.replies_to(OWNER)), "old card code refused")
            missing_time = ilink.text_message("同意")
            del missing_time["create_time_ms"]
            ilink.inbound.put(missing_time)
            await until(lambda: "重新回复" in ilink.replies_to(OWNER)[-1], "retry for C")
            current = re.search(r"#[0-9]{4}\b", ilink.replies_to(OWNER)[-1]).group()
            assert current != code and choices == ["once"]
            bound = ilink.text_message(f"同意 {current}")
            del bound["create_time_ms"]
            ilink.inbound.put(bound)
            await until(lambda: choices == ["once", "once"], "explicit fresh code approves C once")
            await channel.end_approval(c)

            # Replay the fuller capture as a standalone text: remove its quotation
            # and give the envelope a fresh delivery id/time. Keep the older item
            # and update timestamps, neither of which should decide this card.
            d = ChatApproval(message, choices.append)
            assert await channel.ask_approval(message, "审批 D", d)
            stamp = ilink.text_message("同意")["create_time_ms"]
            standalone = {**quoted, "message_id": 9000000000000000103, "create_time_ms": stamp,
                          "item_list": [{k: v for k, v in quoted["item_list"][0].items() if k != "ref_msg"}]}
            ilink.inbound.put(standalone)
            await until(lambda: choices == ["once", "once", "once"], "outer creation time in captured envelope")
            await channel.end_approval(d)
            assert turns == ["同意"]
        finally:
            await channel.stop()

    asyncio.run(scenario())


def test_chat_word_remains_available_while_answered_registration_is_being_removed():
    from agent.channels.approvals import await_chat_approval

    async def scenario():
        sent, cleaning, release = (asyncio.Event() for _ in range(3))
        notices, late = [], []

        async def send(_client, _account, _sender, text):
            notices.append(text)
            sent.set()

        channel = _inert_approval_adapter(send)

        async def typing(_sender, _status):
            if sent.is_set():  # Final typing notification in end_approval keeps the slot occupied.
                cleaning.set()
                await release.wait()

        channel._typing = typing
        decision = asyncio.get_running_loop().create_future()
        waiter = asyncio.create_task(await_chat_approval(
            channel, ChannelMessage("weixin", OWNER, OWNER, "", local_tools=True), {"approval_title": "审批"}, decision,
            decision.set_result, reject_late=lambda *reply: late.append(reply)))
        try:
            await asyncio.wait_for(sent.wait(), 1)
            decision.set_result("deny")
            await asyncio.wait_for(cleaning.wait(), 1)
            word = {"from_user_id": OWNER, "message_id": "ordinary",
                    "create_time_ms": 1800000001000, "item_list": [{"type": 1, "text_item": {"text": "好的"}}]}
            assert not await channel._answered_approval(word)
            assert "ordinary" not in channel._seen and not late and len(notices) == 1
        finally:
            release.set()
            assert await asyncio.wait_for(waiter, 1) == "deny"

    asyncio.run(scenario())


def test_recently_closed_word_has_bounded_audit_window(ilink, tmp_path, monkeypatch):
    from agent.channels import weixin
    from agent.channels.approvals import await_chat_approval
    monkeypatch.setattr(weixin, "_LATE_APPROVAL_SECONDS", 0.6, raising=False)

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, late = [], []

        async def handle(message, _reply):
            turns.append(message.text)
            return ""

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            msg = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
            decision = asyncio.get_running_loop().create_future()
            waiting = asyncio.create_task(await_chat_approval(
                channel, msg, {"approval_title": "审批 A"}, decision, decision.set_result,
                reject_late=lambda choice, identity: late.append((choice, identity))))
            await until(lambda: any("审批 A" in text for text in ilink.replies_to(OWNER)), "visible card")
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            reply = ilink.text_message("同意", message_id="delayed")
            ilink.inbound.put(reply)
            ilink.inbound.put(reply)
            await until(lambda: any("这张审批已经结束" in text for text in ilink.replies_to(OWNER)), "closed notice")
            assert turns == [] and late == [("once", "delayed")]
            ilink.inbound.put(ilink.text_message("同意这个方案"))
            await until(lambda: turns == ["同意这个方案"], "normal messages during grace")
            await asyncio.sleep(0.65)
            ilink.inbound.put(ilink.text_message("好的"))
            await until(lambda: turns == ["同意这个方案", "好的"], "plain conversation after grace")
            assert len(late) == 1 and sum("这张审批已经结束" in text for text in ilink.replies_to(OWNER)) == 1
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("offset_ms, guard_ok", [
    (-8000, True), (-3000, True), (2000, True), (5000, False),
], ids=["early-boundary", "during-send", "late-boundary", "future-stamp"])
def test_ambiguous_bare_consent_without_date_requires_a_card_bound_answer(ilink, tmp_path, caplog, offset_ms, guard_ok):
    import threading
    from agent.channels.approvals import ChatApproval

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        choices = []

        async def handle(_message, _reply):
            pytest.fail("an approval reply must not become a model turn")

        channel = adapter(ilink, store, handle)
        await channel.start()
        await until(lambda: channel.running, "online")
        try:
            msg = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
            a = ChatApproval(msg, choices.append)
            ilink.hold_approval_ack = threading.Event()
            sending = asyncio.create_task(channel.ask_approval(msg, "需要你批准：审批", a))
            try:
                await until(lambda: ilink.replies_to(OWNER) == ["需要你批准：审批"], "sendmessage in flight")
                ilink.clock_ms += 6000
            finally:
                ilink.hold_approval_ack.set()
            assert await sending
            reply = ilink.text_message("同意", advance_ms=0)
            reply["create_time_ms"] += offset_ms
            ilink.inbound.put(reply)
            await until(lambda: any("重新回复" in text for text in ilink.replies_to(OWNER)), "card-bound retry")
            assert not a.closed and choices == []
            assert "空格可省略，也可以用全角＃" in ilink.replies_to(OWNER)[-1]
            code = re.search(r"#[0-9]{4}\b", ilink.replies_to(OWNER)[-1]).group()
            ilink.inbound.put(ilink.text_message(f"同意 {code}"))
            await until(lambda: choices == ["once"], "card-bound fresh approval")
            await channel.end_approval(a)
        finally:
            await channel.stop()

    with caplog.at_level("INFO", logger="agent.channels.weixin"):
        asyncio.run(scenario())
    log, = [record.getMessage() for record in caplog.records if record.message.startswith("weixin bare approval ")]
    assert "getupdates_has_date=False" in log and "sendmessage_has_date=False" in log
    assert f"reply_after_card_ms={offset_ms}" in log and f"clock_guard_ok={guard_ok}" in log
    assert "branch=requires_code" in log


def test_weixin_queue_fifo_and_counts_are_private_to_each_sender():
    from agent.channels.approvals import ChatApproval

    async def scenario():
        sent = []

        async def send(_client, _account, sender, text):
            sent.append((sender, text))

        channel = _inert_approval_adapter(send)
        owner_msg = ChannelMessage("weixin", OWNER, OWNER, "", local_tools=True)
        other_msg = ChannelMessage("weixin", STRANGER, STRANGER, "")
        a, b, c = (ChatApproval(owner_msg, lambda _: True) for _ in range(3))
        other = ChatApproval(other_msg, lambda _: True)
        assert await channel.ask_approval(owner_msg, "A", a)
        offer_b = asyncio.create_task(channel.ask_approval(owner_msg, "B", b))
        await until(lambda: (OWNER, "后面还有 1 张待批") in sent, "one queued")
        offer_c = asyncio.create_task(channel.ask_approval(owner_msg, "C", c))
        await until(lambda: (OWNER, "后面还有 2 张待批") in sent, "two queued")
        assert await asyncio.wait_for(channel.ask_approval(other_msg, "X", other), 1)
        assert [text for peer, text in sent if peer == STRANGER] == ["X"]
        assert not offer_b.done() and not offer_c.done()

        await channel.end_approval(a)
        assert await asyncio.wait_for(offer_b, 1) and not offer_c.done()
        await channel.end_approval(b)
        assert await asyncio.wait_for(offer_c, 1)
        await channel.end_approval(c)
        await channel.end_approval(other)
        assert [text for peer, text in sent if peer == OWNER] == [
            "A", "后面还有 1 张待批", "后面还有 2 张待批", "B", "后面还有 1 张待批", "C"]
        assert not channel._approval_queues and not channel._approvals

    asyncio.run(scenario())


@pytest.mark.parametrize("prefix, hash_mark, upper", [("", "#", False), ("", "＃", True), (" ", "#", True)])
@pytest.mark.parametrize("card_code", ["0123", "abcdef123abc", "012345678901"])
def test_numbered_reply_accepts_phone_keyboards(prefix, hash_mark, upper, card_code):
    from agent.channels.approvals import ChatApproval

    async def scenario():
        choices = []
        async def send(*args):
            pass
        channel = _inert_approval_adapter(send)
        origin = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
        card = ChatApproval(origin, choices.append, code=card_code)
        assert await channel.ask_approval(origin, "审批", card)
        code = card.code.upper() if upper else card.code
        tagged = {"from_user_id": OWNER, "message_id": "tag", "item_list": [
            {"type": 1, "text_item": {"text": f"同意{prefix}{hash_mark}{code}"}}]}
        assert await channel._answered_approval(tagged) and choices == ["once"]
        await channel.end_approval(card)

    asyncio.run(scenario())


def test_four_digit_codes_avoid_queued_and_recent_collisions(monkeypatch):
    from agent.channels import weixin
    from agent.channels.approvals import await_chat_approval

    monkeypatch.setattr(weixin.secrets, "randbelow", lambda _space: 7)
    monkeypatch.setattr(weixin, "_SEEN_LIMIT", 1)  # Evict A's reply record before showing C.

    async def scenario():
        sent, pending = [], []

        async def send(_client, _account, sender, prompt):
            sent.append((sender, prompt))

        channel = _inert_approval_adapter(send)

        def start(title, sender=OWNER):
            decision = asyncio.get_running_loop().create_future()
            message = ChannelMessage("weixin", sender, sender, "fixture", local_tools=sender == OWNER)
            task = asyncio.create_task(await_chat_approval(
                channel, message, {"approval_title": title}, decision, decision.set_result, timeout=5))
            pending.append(task)
            return decision, task

        def printed(sender, title):
            return [text.splitlines()[-1] for to, text in sent if to == sender and text.startswith(f"需要你批准：{title}")]

        try:
            first, a = start("候选 A")
            await until(lambda: printed(OWNER, "候选 A"), "first code was sent")
            second, b = start("候选 B")
            await until(lambda: (OWNER, "后面还有 1 张待批") in sent, "B queued")
            third, c = start("候选 C")
            await until(lambda: (OWNER, "后面还有 2 张待批") in sent, "C queued")
            other, separate = start("另一人", STRANGER)
            await until(lambda: printed(STRANGER, "另一人"), "other sender gets a card")
            assert printed(OWNER, "候选 A") == printed(STRANGER, "另一人") == ["卡号 #0007"]
            for choice, task, title, code in ((first, a, "候选 B", "0008"), (second, b, "候选 C", "0009")):
                choice.set_result("deny")
                assert await task == "deny"
                await until(lambda title=title: printed(OWNER, title), f"{title} promoted")
                assert printed(OWNER, title) == [f"卡号 #{code}"]

            fourth, d = start("候选 D")
            third.set_result("deny")
            assert await c == "deny"
            await until(lambda: printed(OWNER, "候选 D"), "fourth code was sent")
            assert printed(OWNER, "候选 D") == ["卡号 #0010"]
            replay = {"from_user_id": OWNER, "message_id": "evicted-code",
                      "item_list": [{"type": 1, "text_item": {"text": "同意#0007"}}]}
            assert await channel._answered_approval(replay) and not fourth.done()
            fourth.set_result("deny")
            other.set_result("deny")
            assert await d == await separate == "deny"
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(scenario())


def test_four_digit_code_is_reserved_for_a_day_after_the_offer_ends(monkeypatch):
    from agent.channels import weixin
    from agent.channels.approvals import ChatApproval

    monkeypatch.setattr(weixin.secrets, "randbelow", lambda _: 7)

    async def send(*_args):
        pass

    channel = _inert_approval_adapter(send)
    origin = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)

    async def complete():
        card = ChatApproval(origin, lambda _choice: None)
        assert await channel.ask_approval(origin, "审批", card)
        await channel.end_approval(card)
        return card.code

    original = asyncio.run(complete())
    closed_by = time.monotonic()
    monkeypatch.setattr(weixin.time, "monotonic", lambda: closed_by + 301)
    after_five_minutes = channel.allocate_approval_code(origin)
    monkeypatch.setattr(weixin.time, "monotonic", lambda: closed_by + 86_401)
    after_one_day = channel.allocate_approval_code(origin)
    assert original == after_one_day == "0007"
    assert after_five_minutes == "0008"


@pytest.mark.parametrize("message_kind", ["reply", "next_card", "scheduled"])
def test_late_window_uses_first_new_message_in_the_same_chat_and_composition_time(ilink, tmp_path, message_kind):
    from unittest.mock import Mock
    from agent.channels.approvals import ChatApproval

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)
        turns, late = [], []
        async def handle(message, _reply):
            turns.append(message.text)
            return ""
        channel = adapter(ilink, store, handle)
        await channel.start()
        try:
            await until(lambda: channel.running, "online")
            origin = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
            a = ChatApproval(origin, lambda _: False, reject_late=lambda _, ident: late.append(ident))
            assert await channel.ask_approval(origin, "审批 A", a)
            a.outcome.state = "cancelled"
            await channel.end_approval(a)
            await channel.send_text(STRANGER, "other chat")
            await channel._approval_notice(OWNER, "后面还有 1 张待批")
            ilink.send_answers.put({"ret": -2, "errmsg": "unknown error"})
            with pytest.raises(WeixinError):
                await channel.send_text(OWNER, "未送达的新消息")
            without_time = ilink.text_message("同意", message_id="no-time-before")
            del without_time["create_time_ms"]
            ilink.inbound.put(without_time)
            await until(lambda: late == ["no-time-before"], "unrelated peer and queue notice kept the window")
            old = ilink.text_message("好", message_id="written-before")
            ilink.clock_ms += 3000
            if message_kind == "next_card":
                b = ChatApproval(origin, lambda _: False)
                assert await channel.ask_approval(origin, "审批 B", b)
                b.outcome.state = "denied"
                await channel.end_approval(b)
            elif message_kind == "scheduled":
                await channel.send_job_text(OWNER, "明日安排", Mock(), "job")
            else:
                await channel.send_text(OWNER, "接下来做什么？")
            after = ilink.text_message("好的", message_id="written-after")
            unknown = ilink.text_message("不", message_id="no-time-after")
            del unknown["create_time_ms"]
            for msg in (old, after, unknown):
                ilink.inbound.put(msg)
            await until(lambda: turns == ["好的", "不"], "newer and undated words went to chat")
            assert late == ["no-time-before", "written-before"]
            tagged = ilink.text_message(f"同意＃{a.code.upper()}", message_id="tagged-after")
            ilink.inbound.put(tagged)
            await until(lambda: late[-1:] == ["tagged-after"], "old number still names the old card")
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("stamp", [None, 1800000005000], ids=["missing", "same-ms"])
def test_late_cutoff_uses_poll_arrival_only_without_creation_time(stamp):
    from agent.channels.approvals import ChatApproval
    from agent.channels.weixin import _IlinkResponse, _IlinkTiming

    async def scenario():
        late = []
        async def send(*args):
            pass
        channel = _inert_approval_adapter(send)
        origin = ChannelMessage("weixin", OWNER, OWNER, "fixture", local_tools=True)
        card = ChatApproval(origin, lambda _: False, reject_late=lambda _, ident: late.append(ident))
        assert await channel.ask_approval(origin, "审批", card)
        card.outcome.state = "orphaned"
        await channel.end_approval(card)
        async def later_send(*args):
            return _IlinkResponse({"ret": 0}, None, _IlinkTiming(1800000005000, 1800000005000, 0.0))
        channel._send_piece = later_send
        first_poll = time.monotonic() - 1
        await channel.send_text(OWNER, "新回复")
        second_poll = time.monotonic() + 1
        word = {"from_user_id": OWNER, "item_list": [{"type": 1, "text_item": {"text": "好的"}}]}
        if stamp is not None:
            word["create_time_ms"] = stamp
        assert await channel._answered_approval({**word, "message_id": "before"}, first_poll) == (stamp is None)
        assert not await channel._answered_approval({**word, "message_id": "after"}, second_poll)
        assert late == (["before"] if stamp is None else []) and "after" not in channel._seen

    asyncio.run(scenario())


def test_qq_port_in_use_keeps_wechat_online_and_retry_does_not_restart_it(ilink, tmp_path, caplog):
    import logging
    import socket

    from agent.channels.config import ChannelsConfig, OneBotConfig
    from agent.channels.manager import ChannelManager
    from agent.channels.onebot import OneBotAdapter
    from agent.cli.backend import _start_channel_manager
    from agent.cli.weixin_commands import WeixinCommands

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, _reply):
            return "received " + message.text

        wx = adapter(ilink, store, handler)
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            qq = OneBotAdapter(OneBotConfig(port=occupied.getsockname()[1], allow_users=("123",)), handler)
            manager = ChannelManager(ChannelsConfig(), handler, adapters=[qq, wx])
            commands = WeixinCommands(lambda: manager, lambda _: None)
            try:
                with caplog.at_level(logging.WARNING, logger="agent.channels.manager"):
                    await _start_channel_manager(manager)
                assert wx._task is not None
                await until(lambda: wx.running, "WeChat independently online")
                assert manager.statuses() == [
                    {"name": "qq", "running": False, "error": "port_in_use"},
                    {"name": "weixin", "running": True},
                ]
                assert "port already in use" in caplog.text and "name=qq" in caplog.text
                status = commands.status_event()
                assert status["state"] == "online" and not status.get("error")
                ilink.inbound.put(ilink.text_message("hello"))
                await until(lambda: ilink.replies_to(OWNER) == ["received hello"], "the live receiver answers")
                previous = wx._task
                occupied.close()
                await manager.start()
                assert manager.statuses() == [
                    {"name": "qq", "running": True}, {"name": "weixin", "running": True},
                ]
                assert wx._task is previous
            finally:
                await manager.stop()
            assert not qq.running and wx._task is None

    asyncio.run(scenario())


def test_wechat_start_failure_reports_only_its_reason_and_keeps_qq(ilink, tmp_path, monkeypatch, caplog):
    from agent.channels.config import ChannelsConfig, OneBotConfig
    from agent.channels.manager import ChannelManager
    from agent.channels.onebot import OneBotAdapter
    from agent.cli.backend import _start_channel_manager
    from agent.cli.weixin_commands import WeixinCommands

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, _reply):
            return "ok"

        qq = OneBotAdapter(OneBotConfig(port=0, allow_users=("123",)), handler)
        wx = adapter(ilink, store, handler)
        start = wx.start

        async def fail():
            await start()
            raise RuntimeError("secret-fixture")

        monkeypatch.setattr(wx, "start", fail)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[qq, wx])
        events = []
        commands = WeixinCommands(lambda: manager, events.append)
        try:
            await _start_channel_manager(manager)
            assert qq.running and wx._task is None
            assert manager.statuses()[1] == {"name": "weixin", "running": False, "error": "RuntimeError"}
            commands.send_status()
            assert events[-1]["state"] == "stopped" and "RuntimeError" in events[-1]["error"]
            assert "secret-fixture" not in caplog.text + str(events) + str(manager.statuses())
            listener = qq._server
            monkeypatch.setattr(wx, "start", start)
            await manager.start()
            await until(lambda: wx.running, "WeChat available after retry")
            commands.tick()
            assert events[-1]["state"] == "online" and not events[-1].get("error")
            assert qq._server is listener
        finally:
            await manager.stop()
        assert not qq.running and wx._task is None

    asyncio.run(scenario())


@pytest.mark.parametrize(("intro", "ending"), [
    ('她说：“先把代码保存好。”', "下一步再打开文件。"),
    ('She said, “Save the code first.” ', "Then open the file."),
])
def test_wechat_quoted_sentences_paths_and_url_queries_are_intact(intro, ending):
    path = "~/src/package/__init__.py"
    url = "https://example.test/docs?name=__code__&file=~/a;b!c"
    text = intro + ending + " " + url + " " + path
    parts = chat_bubbles(text, 1800, long_paragraph=1, sentences_up_to=5)
    assert parts[0] == intro.rstrip()
    assert all(any(literal in part for part in parts) for literal in (url, path))
    assert all(not part.startswith(("”", "’", '"')) for part in parts)


@pytest.mark.parametrize("fence", ["```python", "~~~python"])
def test_wechat_fenced_code_keeps_indentation_and_blank_lines_through_delivery(ilink, tmp_path, fence):
    code = '    def __init__(self):\n        self.path = "__init__.py"\n\n        # **keep**\n        return 1'
    answer = f"## 例子\n{fence}\n{code}\n{fence[:3]}\n__完成__。"
    assert chat_bubbles(answer, 1800) == ["例子", code, "完成。"]
    assert WeixinAdapter._reply_pieces(answer, WeixinConfig(enabled=True), bubbles=False) == [
        "例子\n" + code + "\n完成。"]

    async def scenario():
        store = WeixinStore(tmp_path / "weixin")
        await logged_in(ilink, store)

        async def handler(message, reply):
            return answer

        channel = adapter(ilink, store, handler)
        await channel.start()
        try:
            ilink.inbound.put(ilink.text_message("给我一个例子"))
            await until(lambda: ("typing", 2) in ilink.timeline, "typing stopped")
        finally:
            await channel.stop()
        assert ilink.replies_to(OWNER) == ["例子", code, "完成。"]

    asyncio.run(scenario())


def test_wechat_preserves_underscores_and_indentation_even_when_capped():
    from agent.channels.weixin import plain_text

    assert plain_text("__bold__ and __init__.py, `__name__`, **done**") == "bold and __init__.py, `__name__`, done"
    lines = [f"    print({i})" for i in range(6)]
    text = "```\n" + "\n".join(lines) + "\n```"
    pieces = chat_bubbles(text, 30)
    assert "\n".join(pieces) == "\n".join(lines)
    assert all(len(piece) <= 30 for piece in pieces)


@pytest.mark.parametrize("phrase", [
    "src/**/a.py 和 src/**/b.py", "src/**/apps/**/*.ts", "src/** 和 docs/**", "**/a.py 或 **/b.py",
    r"C:\demo\**\a.py 和 C:\demo\**\b.py",
    "https://example.test/x?raw=__keep__。", "~/docs/report.md。",
])
def test_wechat_preserves_path_patterns_beside_real_emphasis(phrase):
    from agent.channels.weixin import plain_text

    source = f"**请看** {phrase}请**跟进**并检查 __结果__。"
    assert plain_text(source) == f"请看 {phrase}请跟进并检查 结果。"


def test_wechat_distinguishes_bold_paths_from_globstars():
    from agent.channels.weixin import plain_text

    for path in ("/usr/local/bin", "/tmp/测试 目录", "/tmp/users/*.png"):
        assert plain_text(f"**{path}** 这里") == f"{path} 这里"


@pytest.mark.parametrize("token", [
    "https://example.test:8123/a?raw=__keep__&b=2", "https://example.test/", "https://example.test/wiki/A_(B)",
    "~/src/app.py", "~/src/**/a.py", "/tmp/项目/", r"C:\src\app.py",
])
@pytest.mark.parametrize("joiner", ["", "：", ":", "）", ")", "—"])
def test_wechat_formats_emphasis_right_after_links_and_paths(token, joiner):
    from agent.channels.weixin import plain_text

    source = f"{token}{joiner}**请查看**。"
    expected = f"{token}{joiner}请查看。"
    assert plain_text(source) == expected
    assert chat_bubbles(source, limit=1800) == [expected]
    assert plain_text(f"`{source}`") == f"`{source}`"
    assert plain_text(f"```\n{source}\n```") == source


@pytest.mark.parametrize("address", [
    "https://example.test:8080/?q=**raw**&size=4",
    "https://example.test/list?q=file**part**&lang=en",
    "https://example.test/list?q=file**part**name",
    "https://example.test/list?pattern=lib**v2**.py",
    "https://example.test/list?name=__keep__&pattern=**.py&other=**.js",
    "https://example.test/list?path=src/**/test.py&ext=**.ts",
    "https://example.test/list?pattern=**/*.py&tag=__keep__",
    "https://example.test/list?q=**raw**",
])
def test_wechat_keeps_literal_query_stars_before_adjacent_emphasis(address):
    from agent.channels.weixin import plain_text, split_reply

    for joiner in ("", " ", "：", ")"):
        source = f"{address}{joiner}**请查看**。"
        expected = f"{address}{joiner}请查看。"
        assert plain_text(source) == expected
        assert chat_bubbles(source, limit=1800) == [expected]
        assert WeixinAdapter._reply_pieces(source, WeixinConfig(enabled=True), bubbles=False) == [expected]
    assert plain_text(address) == address
    assert plain_text(f"`{address}**keep**`") == f"`{address}**keep**`"
    parts = split_reply("Here is " + address + " now", len(address) + 2)
    assert any(address in part for part in parts)


@pytest.mark.parametrize("token", [
    "https://example.test/", "https://example.test/?q=**literal**&view=1",
    "~/src/**/folder/", "/tmp/项目/", "C:\\demo\\", "src/**/tests/**/*.py",
    "https://example.test/a**b**c/part", "https://example.test/test**token**part", "~/src/lib**v2**.py",
])
def test_wechat_two_emphasis_spans_next_to_a_path_or_url(token):
    from agent.channels.weixin import plain_text

    for suffix, plain in (("**请看**和**保存**。", "请看和保存。"),
                          ("**请看**和**保存 文件**。", "请看和保存 文件。"),
                          ("**Read**and**save**.", "Readandsave."),
                          ("**Read** and **save**.", "Read and save.")):
        source = token + suffix
        assert plain_text(source) == token + plain
        assert chat_bubbles(source, limit=1800) == [token + plain]
        assert plain_text(f"```txt\n{source}\n```") == source


@pytest.mark.parametrize("token", [
    "https://example.test/document?x=1&y=2", "~/some/project/agent/__init__.py",
    "/tmp/报告/final/summary.md", r"C:\workspace\project\data\report.md",
])
def test_wechat_does_not_break_a_fitting_link_or_path_at_the_transport_limit(token):
    from agent.channels.weixin import split_reply

    limit = len(token) + 3
    text = "这份结果放在 " + token + " 请查收"
    for parts in [split_reply(text, limit), chat_bubbles(text, limit)]:
        assert all(0 < len(p) <= limit for p in parts)
        assert "".join(parts) == text
        assert any(token in p for p in parts)
    parts = split_reply("这份结果放在：" + token + "。请查收", limit)
    assert any(token in p for p in parts)
    oversized = "https://example.test/" + "x" * (limit * 3)
    parts = split_reply(oversized, limit)
    assert "".join(parts) == oversized and all(0 < len(p) <= limit for p in parts)
