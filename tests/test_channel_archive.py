"""WeChat recall uses the same index for live turns and imported history."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent.channels.base import ChannelImage, ChannelMessage
from agent.channels.router import AgentChannelRouter, channel_session_name
from agent.runtime.context import AgentContext
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import resolve_workspace
from agent.runtime.session_recall import SessionRecall
from agent.runtime.session_store import SessionStore
from test_approval_lifecycle import answer, running_backend, wait_chat
from weixin_fixture import OWNER


class ScriptedChannelAgent:
    def __init__(self, chunks):
        self.context = AgentContext(persona_id="archive-fixture")
        self.llm = None
        self.events = chunks
        self.before_reply = None

    async def reply_stream(self, message):
        if self.before_reply is not None:
            self.before_reply(self.context, message)
        self.context.add_user(message.get_text())
        text = "".join(event["content"] for event in self.events if event["type"] == "chunk")
        if text:
            self.context.add_assistant(text)
        for event in self.events:
            yield event
        yield {"type": "done"}


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "recall.db"
    recall = SessionRecall(path)
    recall.init_db()

    async def write(session_name, role, text, *, persona, workspace):
        ws = resolve_workspace(Path(workspace))
        sid = recall.get_or_create_session(session_name, title=session_name, personality=persona,
                                           workspace_key=ws.key, workspace_root=ws.root)
        recall.log_message(sid, role, text)

    try:
        yield recall, path, write
    finally:
        recall.close()


def _contents(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT role, content FROM messages ORDER BY id").fetchall()


def test_weixin_private_turn_has_one_searchable_session(tmp_path, monkeypatch, archive):
    recall, path, write = archive
    workspace = tmp_path / "work"
    workspace.mkdir()
    monkeypatch.setenv("SANDBOX_WORKDIR", str(workspace))
    message = ChannelMessage("weixin", OWNER, OWNER, "安排荞麦早餐", attachments="附件说明", local_tools=True)
    name = channel_session_name(message)
    sessions = tmp_path / "sessions"
    previous = AgentContext(persona_id="archive-fixture")
    previous.workspace = str(workspace)
    previous.set_session(str(sessions / f"{name}.json"))
    previous.add_assistant("昨日留言")
    previous.save()
    agent = ScriptedChannelAgent([{"type": "chunk", "content": "已核对"},
                                  {"type": "tool_calls"}, {"type": "chunk", "content": "早餐安排"}])

    def before_reply(context, msg):
        assert context.workspace == str(workspace)
        assert _contents(path) == [("user", msg.get_text())]

    agent.before_reply = before_reply
    router = AgentChannelRouter(agent, asyncio.Lock(), sessions, archive=write)
    assert asyncio.run(router.handle(message)) == "已核对早餐安排"
    assert _contents(path) == [("user", "安排荞麦早餐\n附件说明"), ("assistant", "已核对早餐安排")]
    with closing(sqlite3.connect(path)) as db:
        sid, key, title, persona, ws_key, ws_root, count = db.execute(
            "SELECT id, source_session_key, title, personality, workspace_key, workspace_root, message_count FROM sessions"
        ).fetchone()
        assert db.execute("SELECT COUNT(DISTINCT session_id) FROM messages").fetchone()[0] == 1
    identity = resolve_workspace(workspace)
    assert (key, title, persona, ws_key, ws_root, count) == (
        name, name, "archive-fixture", identity.key, identity.root, 2)
    assert [hit["session_id"] for hit in recall.search("早餐安排")] == [sid]
    found = SessionRecommendationSource(path, deadline_ms=1000).recommend(
        "荞麦", identity, "some-other-session", frozenset(), time.time() + 1)
    assert not found.error_category and any(hit.locator.primary == sid for hit in found.relevance)


@pytest.mark.parametrize("message", [
    ChannelMessage("qq", "contact", "contact", "不应收录"),
    ChannelMessage("qq", "group", "owner", "不应收录", is_group=True, local_tools=True),
    ChannelMessage("weixin", "group", "owner", "不应收录", is_group=True),
], ids=["qq-restricted", "qq-group", "weixin-group"])
def test_restricted_and_group_turns_are_never_archived(tmp_path, archive, message):
    _, path, write = archive
    agent = ScriptedChannelAgent([{"type": "chunk", "content": "临时回复"}])
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions", archive=write)
    assert asyncio.run(router.handle(message)) == "临时回复"
    assert not _contents(path)


@pytest.mark.parametrize("partial", [True, False], ids=["partial-text", "no-output"])
def test_error_events_do_not_enter_assistant_archive(tmp_path, archive, partial):
    _, path, write = archive
    events = ([{"type": "chunk", "content": "已收到一段内容"}] if partial else [])
    events += [{"type": "reasoning", "content": "内部推理"},
               {"type": "error", "message": "内部错误提示"}]
    agent = ScriptedChannelAgent(events)
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions", archive=write)
    message = ChannelMessage("weixin", OWNER, OWNER, "这是一条问题", local_tools=True)
    reply = asyncio.run(router.handle(message))
    assert reply == ("已收到一段内容" if partial else "[Error: 内部错误提示]")
    expected = [("user", "这是一条问题")]
    if partial:
        expected.append(("assistant", "已收到一段内容"))
    assert _contents(path) == expected


def test_failed_archive_only_warns_and_keeps_conversation(tmp_path, caplog):
    roles = []

    async def fail(_session, role, text, **_metadata):
        roles.append(role)
        raise sqlite3.OperationalError(text)

    agent = ScriptedChannelAgent([{"type": "chunk", "content": "REPLY_BODY_MARKER"}])
    sessions = tmp_path / "sessions"
    router = AgentChannelRouter(agent, asyncio.Lock(), sessions, archive=fail)
    message = ChannelMessage("weixin", OWNER, OWNER, "USER_BODY_MARKER", local_tools=True)
    assert asyncio.run(router.handle(message)) == "REPLY_BODY_MARKER"
    history = SessionStore(sessions / f"{channel_session_name(message)}.json").load(readonly=True)
    assert [(m["role"], m["content"]) for m in history["messages"]] == [
        ("user", "USER_BODY_MARKER"), ("assistant", "REPLY_BODY_MARKER")]
    assert roles == ["user", "assistant"]
    warnings = [record for record in caplog.records if record.name == "agent.channels.router"]
    assert len(warnings) == 2 and all(record.levelname == "WARNING" for record in warnings)
    assert "USER_BODY_MARKER" not in caplog.text and "REPLY_BODY_MARKER" not in caplog.text


def test_weixin_owner_replies_in_the_session_with_the_scheduled_push(tmp_path, archive):
    _, path, write = archive
    sessions = tmp_path / "sessions"
    router = AgentChannelRouter(ScriptedChannelAgent([]), asyncio.Lock(), sessions, archive=write)
    owner = ChannelMessage("weixin", OWNER, OWNER, "说说第二条", local_tools=True)

    async def scenario():
        await router.record_outbound("weixin", OWNER, "定时简报")
        await router.handle(owner)

    asyncio.run(scenario())
    saved = SessionStore(sessions / f"{channel_session_name(owner)}.json").load(readonly=True)
    expected = [("assistant", "定时简报"), ("user", "说说第二条")]
    assert [(m["role"], m["content"]) for m in saved["messages"]] == _contents(path) == expected
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(DISTINCT session_id) FROM messages").fetchone() == (1,)


def test_outbound_and_image_only_input_use_channel_archive(tmp_path, monkeypatch, archive):
    _, path, write = archive
    workspace = tmp_path / "sandbox"
    workspace.mkdir()
    monkeypatch.setenv("SANDBOX_WORKDIR", str(workspace))
    agent = ScriptedChannelAgent([])
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions", archive=write)
    image_only = ChannelMessage(
        "weixin", OWNER, OWNER, "", images=(ChannelImage("data:image/png;base64,AA=="),), local_tools=True)

    async def scenario():
        await router.record_outbound("weixin", OWNER, "定时推送一条消息")
        await router.record_outbound("qq", "contact", "不应收录")
        await router.handle(image_only)

    asyncio.run(scenario())
    assert _contents(path) == [("assistant", "定时推送一条消息"), ("user", "(empty message)")]
    with closing(sqlite3.connect(path)) as db:
        row, = db.execute("SELECT source_session_key, workspace_root FROM sessions").fetchall()
    assert row == (channel_session_name(image_only), str(workspace))


def test_real_backend_archives_weixin_turn_under_astra_home(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTRA_SESSION_RECALL_DB")
    monkeypatch.delenv("ASTRA_CONTEXT_INDEX_SESSIONS_DB")
    with running_backend(tmp_path, channel=True, channel_timeout=12) as run:
        answer(run, "deny")
        wait_chat(run, lambda texts: "saved" in texts)
        db_path = tmp_path / "state" / "sessions.db"
        assert db_path.is_file()
        with closing(sqlite3.connect(db_path)) as db:
            deadline = time.monotonic() + 5
            while True:
                rows = db.execute("SELECT source_session_key, role, content FROM sessions s JOIN messages m "
                                  "ON s.id = m.session_id ORDER BY msg_index").fetchall()
                if len(rows) == 2 or time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
    name = channel_session_name(ChannelMessage("weixin", OWNER, OWNER, "", local_tools=True))
    assert rows == [(name, "user", "write the fixture"), (name, "assistant", "saved")]


def test_recall_log_message_preserves_explicit_timestamp(tmp_path):
    recall = SessionRecall(tmp_path / "timestamps.db")
    try:
        recall.init_db()
        sid = recall.get_or_create_session("fixture")
        recall.log_message(sid, "user", "timestamp proof", timestamp=1700000100.25)
        recall.log_message(sid, "assistant", "epoch proof", timestamp=0.0)
        start = time.time()
        recall.log_message(sid, "assistant", "current clock")
        with closing(sqlite3.connect(tmp_path / "timestamps.db")) as db:
            rows = [value for (value,) in db.execute("SELECT timestamp FROM messages ORDER BY msg_index")]
        assert rows[:2] == [1700000100.25, 0.0]
        assert start <= rows[2] <= time.time()
    finally:
        recall.close()


def _message(role, content, stamp=None, **fields):
    body = {"role": role, "content": content, **fields}
    if stamp is not None:
        body["timestamp"] = stamp
    return {"type": "message", "message": body}


def _journal(path, records):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records), encoding="utf-8")


def _run_backfill(tmp_path, source, target, *, apply=False):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
           "ASTRA_HOME": str(tmp_path / "state"), "AGENT_SESSION_DIR": str(source),
           "ASTRA_SESSION_RECALL_DB": str(target)}
    command = [sys.executable, "-m", "agent.cli.channel_archive_backfill"]
    if apply:
        command.append("--apply")
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "PRIVATE_BODY" not in result.stdout + result.stderr
    return [json.loads(line) for line in result.stdout.splitlines()]


def test_cli_backfill_matches_live_index_and_is_restart_safe(tmp_path):
    source = tmp_path / "source journals"
    source.mkdir()
    target = tmp_path / "index # % folder" / "sessions.db"
    key = channel_session_name(ChannelMessage("weixin", "peer", "peer", "", local_tools=True))
    journal = source / f"{key}.jsonl"
    t0 = 1700000100.25
    intro = _message("assistant", "已检查荞麦", t0 + 1, tool_calls=[{"id": "tool-fixture"}])
    first = _message("user", "安排荞麦早餐", t0)
    second = _message("user", [{"type": "text", "text": "保 留 这 行"}, {"type": "image_url", "image_url": {}},
                               {"type": "text", "text": "多模态说明"}], t0 + 400)
    _journal(journal, [
        {"type": "session_start", "messages": [_message("user", "PRIVATE_BODY_METADATA", t0 - 30)]},
        first, intro, _message("tool", "PRIVATE_BODY_TOOL", t0 + 2),
        _message("assistant", "早餐准备完成", t0 + 3), intro, first,
        {"type": "replace", "messages": [_message("user", "PRIVATE_BODY_SUMMARY", t0), first, intro]},
        second, _message("assistant", "已保存多模态安排", t0 + 445),
        _message("user", "PRIVATE_BODY_MISSING"), _message("assistant", "   ", t0 + 449),
    ])
    with journal.open("a", encoding="utf-8") as output:
        output.write("PRIVATE_BODY_BAD_LINE\n")
    for name in ("channel_qq_private_test.jsonl", "channel_weixin_group_test.jsonl",
                 f"{key}_chat_v1.jsonl", f"{key}.header.jsonl", f"{key}.snapshot.jsonl"):
        _journal(source / name, [_message("user", "PRIVATE_BODY_EXCLUDED", t0)])
    originals = {entry.name: entry.read_bytes() for entry in source.iterdir()}
    previous = SessionRecall(target)
    previous.init_db()
    sid = previous.get_or_create_session(key, title=key, personality="kept-persona")
    previous.log_message(sid, "user", "保留这行 多模态说明")
    previous.close()
    with closing(sqlite3.connect(target)) as db:
        db.execute("UPDATE messages SET timestamp = ?", (t0 + 440,))
        db.commit()
    before = {entry.name: entry.read_bytes() for entry in target.parent.iterdir()}

    preview, = _run_backfill(tmp_path, source, target)
    assert preview == {"file": journal.name, "records": 13, "user": 1, "assistant": 2,
                       "duplicates": 3, "missing_timestamp": 1, "bad_lines": 1}
    assert before == {entry.name: entry.read_bytes() for entry in target.parent.iterdir()}
    backup, applied = _run_backfill(tmp_path, source, target, apply=True)
    assert applied == preview
    saved = Path(backup["backup"])
    assert saved.parent == target.parent and saved.name.startswith("sessions.db.bak-channel-archive-")
    assert saved.exists() and _contents(saved) == [("user", "保留这行 多模态说明")]
    with closing(sqlite3.connect(target)) as db:
        rows = db.execute("SELECT session_id, role, content, timestamp FROM messages ORDER BY timestamp").fetchall()
        session = db.execute("SELECT started_at, message_count, personality FROM sessions WHERE id = ?", (sid,)).fetchone()
    assert rows == [(sid, "user", "安排荞麦早餐", t0),
                    (sid, "assistant", "已检查荞麦\n\n早餐准备完成", t0 + 3),
                    (sid, "user", "保留这行 多模态说明", t0 + 440),
                    (sid, "assistant", "已保存多模态安排", t0 + 445)]
    assert session == (t0, 4, "kept-persona")
    later_backup, replay = _run_backfill(tmp_path, source, target, apply=True)
    assert replay["user"] == replay["assistant"] == 0 and replay["duplicates"] == 6
    assert Path(later_backup["backup"]) != saved
    assert {entry.name: entry.read_bytes() for entry in source.iterdir()} == originals
    recall = SessionRecall(target)
    try:
        assert recall.search("荞麦早餐")[0]["session_id"] == sid
        with closing(sqlite3.connect(target)) as db:
            assert db.execute("SELECT COUNT(*) FROM messages_cjk WHERE messages_cjk MATCH '荞麦'").fetchone()[0] == 2
    finally:
        recall.close()


def test_backfill_preview_does_not_create_a_missing_database(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _journal(source / "channel_weixin_private_test.jsonl", [_message("user", "一条请求", 1700000100.25)])
    target = tmp_path / "missing" / "sessions.db"
    preview, = _run_backfill(tmp_path, source, target)
    assert preview["user"] == 1 and not target.parent.exists()
    backup, applied = _run_backfill(tmp_path, source, target, apply=True)
    assert applied == preview and _contents(target) == [("user", "一条请求")]
    with closing(sqlite3.connect(backup["backup"])) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name = 'messages'").fetchall()


def test_backfill_preview_sees_committed_wal_without_touching_its_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "recall" / "sessions.db"
    session = "channel_weixin_private_wal"
    stamp = 1700000100.25
    _journal(source / f"{session}.jsonl", [_message("user", "已经在写入日志中", stamp)])
    recall = SessionRecall(target)
    try:
        recall.init_db()
        sid = recall.get_or_create_session(session)
        recall.log_message(sid, "user", "已经在写入日志中", timestamp=stamp + 40)
        assert target.with_name("sessions.db-wal").stat().st_size > 0
        before = {path.name: path.read_bytes() for path in target.parent.iterdir()}
        preview, = _run_backfill(tmp_path, source, target)
        assert preview["user"] == 0 and preview["duplicates"] == 1
        assert before == {path.name: path.read_bytes() for path in target.parent.iterdir()}
    finally:
        recall.close()


@pytest.mark.parametrize(("stamps", "prior", "expected"), [
    ([0, 120], [], [0, 120]),
    ([0, 120], [0], [0, 120]),
    ([0, 120], [120], [0, 120]),
    ([0, 120], [119], [0, 119]),
    ([0, 300, 1800], [220, 500], [220, 500, 1800]),
    ([0, 0], [], [0]),
    ([0, 301], [], [0, 301]),
])
def test_backfill_counts_each_repeated_message_once_even_after_partial_import(tmp_path, stamps, prior, expected):
    source = tmp_path / "journals"
    source.mkdir()
    target = tmp_path / "archive.db"
    session = "channel_weixin_private_sample"
    journal = source / f"{session}.jsonl"
    start = 1700000100.25
    rows = []
    for offset in stamps:
        rows.extend([_message("user", "收到", start + offset),
                     _message("assistant", "好", start + offset + 1)])
    _journal(journal, rows)
    original = journal.read_bytes()
    if prior:
        with closing(SessionRecall(target)) as recall:
            recall.init_db()
            sid = recall.get_or_create_session(session)
            for offset in prior:
                recall.log_message(sid, "user", "收 到", timestamp=start + offset)

    preview, = _run_backfill(tmp_path, source, target)
    _, applied = _run_backfill(tmp_path, source, target, apply=True)
    _, repeated = _run_backfill(tmp_path, source, target, apply=True)
    assert journal.read_bytes() == original and preview == applied
    assert applied["user"] == len(expected) - len(prior) and applied["assistant"] == len(set(stamps))
    assert repeated["user"] == repeated["assistant"] == 0
    with closing(sqlite3.connect(target)) as db:
        times = db.execute("SELECT timestamp FROM messages WHERE role='user' ORDER BY timestamp").fetchall()
        assert [stamp - start for stamp, in times] == expected
        assert db.execute("SELECT message_count FROM sessions").fetchall() == [(len(expected) + len(set(stamps)),)]
