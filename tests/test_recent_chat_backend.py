"""Real personal backend + scripted model + a local iLink: the two conversations see each other's recent chat."""

import json
import sqlite3
import threading
import time
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from agent.runtime.followups.store import FollowupStore
from agent.runtime.runtime_context_projection import RECENT_CHAT_MARKER
from agent.runtime.session_recall import SessionRecall
from test_backend_task_protocol import _SlowOpenAIHandler, _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send
from weixin_fixture import APPROVAL_DELIVERY_BOOTSTRAP, OWNER, STRANGER, FakeIlink

NOTICE = "/memory recent off"


class Model(_SlowOpenAIHandler):
    """Answers "ok"; writes the target when asked to, and holds a slow answer until released."""

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        if "messages" not in payload:
            self._json({"total_tokens": 100})
            return
        messages = payload["messages"]
        # The bar puts its state and the person's words in one message.
        said = max((i for i, m in enumerate(messages) if m["role"] == "user"
                    and not str(m["content"]).startswith("[SYSTEM-SUPPLIED")), default=len(messages) - 1)
        ask = str(messages[said]["content"])
        if not payload.get("stream"):
            self._json({"id": "f", "object": "chat.completion", "model": "Qwen3.6-35B-A3B", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]})
            return
        self.server.requests.append(messages)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if "写文件" in ask and not any(m["role"] == "tool" for m in messages[said:]):
            parts = [({"tool_calls": [{"index": 0, "id": f"call-{len(self.server.requests)}", "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": str(self.server.target), "content": "x"})}}]}, "tool_calls")]
        else:
            parts = [({"content": "好的"}, None), ({"content": "，说完了"}, "stop")]
        for index, (delta, finish) in enumerate(parts):
            if index and "慢慢说" in ask:
                self.server.release.wait(20)
            chunk = {"id": "f", "object": "chat.completion.chunk", "model": "Qwen3.6-35B-A3B",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")


class Run:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.settings = tmp_path / "shared-settings.json"
        self.settings.write_text(json.dumps({"selected_model": "Qwen3.6-35B-A3B"}))
        self.channels = tmp_path / "channels.json"
        self.channels.write_text(json.dumps({"weixin": {"keep_awake": False}}))
        (tmp_path / "conversations").mkdir()
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.model.requests, self.model.release, self.model.target = [], threading.Event(), tmp_path / "outside.txt"
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.ilink = FakeIlink()
        self.starts = 0
        self.proc = None

    def start(self, session="personal", *, local_fixture=False):
        self.starts += 1
        own = self.root / f"start-{self.starts}"
        (own / "work").mkdir(parents=True)
        self.proc, _, self.seen, self.wait = _start_question_protocol_backend(
            own, self.model.server_port, session, workdir=own / "work", env_overrides={
                "ASTRA_HOME": str(self.home), "ASTRA_SESSION_RECALL_DB": str(self.home / "sessions.db"),
                **({"ASTRA_LOCAL_MODE_FILE": str(Path(__file__).parent / "fixtures/local_mode.py")} if local_fixture else {}),
                "AGENT_SETTINGS_PATH": str(self.settings),
                "AGENT_SESSION_DIR": str(self.root / "conversations"), "ASTRA_CHANNEL_CONFIG": str(self.channels),
                "ASTRA_CHANNEL_HOST": "1", "ASTRA_PERSONAL_THREAD": "1", "ASTRA_CONTEXT_INDEX_EMBEDDING": "off",
                "ASTRA_WEIXIN_BASE_URL": self.ilink.base, "ASTRA_WEIXIN_CDN_URL": self.ilink.cdn},
            bootstrap_code=self.ilink.clock_bootstrap(own / "clock") + APPROVAL_DELIVERY_BOOTSTRAP
            + "raise SystemExit(backend.run())")
        self.wait(lambda e: e.get("type") == "model_info", timeout=40)

    def stop(self):
        if self.proc:
            _stop_protocol_backend(self.proc)

    def close(self):
        self.model.release.set()
        self.stop()
        self.model.shutdown()
        self.model.server_close()
        self.ilink.close()

    def log_in(self):
        send(self.proc, {"type": "command", "cmd": "/weixin login"})
        self.wait(lambda e: e.get("type") == "weixin_status" and e.get("state") == "online", timeout=30)

    def window(self, text):
        send(self.proc, {"type": "message", "text": text})
        self.wait(lambda e: e.get("type") == "done", timeout=30)
        return self.excerpts()

    def weixin(self, text, sender=OWNER):
        answered = len(self.ilink.replies_to(sender))
        self.ilink.inbound.put(self.ilink.text_message(text, sender=sender))
        until(lambda: len(self.ilink.replies_to(sender)) > answered)
        return self.excerpts()

    def excerpts(self):
        return [m["content"] for m in self.model.requests[-1] if str(m["content"]).startswith(RECENT_CHAT_MARKER)]

    def notices(self):
        return [e for e in self.seen if e.get("type") == "memory_notice" and NOTICE in str(e.get("message"))]


def until(check, timeout=30):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.05)


@pytest.fixture
def run(tmp_path):
    value = Run(tmp_path)
    yield value
    value.close()


def test_both_conversations_see_each_other_and_the_person_is_told_once(run):
    run.start()
    run.log_in()
    assert run.weixin("微信里先说苹果") == []
    assert not run.notices() and NOTICE not in str(run.ilink.replies_to(OWNER))  # Only the window is told.
    [shown] = run.window("个人对话里说香蕉\n")
    assert "主人：微信里先说苹果" in shown and "Lyra：好的，说完了" in shown and "香蕉" not in shown
    [notice] = run.notices()
    assert "微信" in notice["message"] and "模型" in notice["message"]
    [shown] = run.weixin("那边说了什么")
    assert "主人：个人对话里说香蕉\n" in shown and "苹果" not in shown
    assert len(run.window("再说一句")) == 2
    assert len(run.window("没有新消息")) == 2
    assert len(run.notices()) == 1
    run.stop()

    # Neither an excerpt nor the notice became part of a conversation or of the archive.
    with closing(sqlite3.connect(run.home / "sessions.db")) as db:
        kept = "\n".join(str(row[0]) for row in db.execute("SELECT content FROM messages"))
    assert "苹果" in kept and "RECENT CHAT" not in kept and NOTICE not in kept
    messages = "".join(p.read_text() for p in (run.root / "conversations").rglob("*.jsonl"))
    assert "香蕉" in messages and "RECENT CHAT" not in messages and NOTICE not in messages

    run.start()
    assert len(run.window("重启之后")) == 2
    assert not run.notices()


@pytest.mark.parametrize("mode", ["minimal", "bar", "fixture"])
def test_the_notice_waits_for_the_real_personal_conversation(run, mode):
    run.settings.write_text(json.dumps({**json.loads(run.settings.read_text()), "followups": "on"}))
    run.start(local_fixture=mode == "fixture")

    def command(text):
        send(run.proc, {"type": "command", "cmd": text})
        result = run.wait(lambda e: e.get("type") == "tool_result", timeout=30)
        assert not result.get("error"), result
        run.wait(lambda e: e.get("type") == "done", timeout=30)

    command(f"/{mode} personal")
    run.window("模式里的第一句")
    assert "模式里的第一句" in str(run.model.requests[-1])
    assert not run.notices() and "noticed" not in run.settings.read_text()
    command(f"/{mode} exit")
    run.window("回到个人对话")
    assert "模式里的第一句" not in str(run.model.requests[-1])
    assert len(run.notices()) == 1 and "noticed" in run.settings.read_text()
    run.stop()  # A clean shutdown drains accepted personal messages.
    assert run.proc.returncode == 0
    assert [(r["place"], r["text"]) for r in FollowupStore(run.home).messages(0)] == [("personal", "回到个人对话")]


def test_a_wechat_friend_and_a_project_window_get_nothing(run):
    archive = SessionRecall(run.home / "sessions.db")
    archive.init_db()
    archive.log_message(archive.get_or_create_session("personal"), "user", "私事")
    archive.close()
    config = {"weixin": {"keep_awake": False, "allow_users": [STRANGER]}}
    run.channels.write_text(json.dumps(config))
    run.start("some-project")
    run.log_in()
    assert run.window("项目里说") == [] and not run.notices()
    before = len(run.model.requests)
    run.ilink.inbound.put(run.ilink.text_message("朋友说的话", sender=STRANGER))
    until(lambda: len(run.model.requests) > before)
    assert "朋友说的话" in str(run.model.requests[-1]) and run.excerpts() == []
    assert "私事" not in str(run.model.requests)


def test_the_switch_answers_when_idle_and_during_a_reply(run):
    archive = SessionRecall(run.home / "sessions.db")
    archive.init_db()
    archive.log_message(archive.get_or_create_session("personal"), "user", "私事")
    archive.close()
    run.start()
    run.log_in()

    def idle(command):
        send(run.proc, {"type": "command", "cmd": command})
        event = run.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "memory")
        run.wait(lambda e: e.get("type") == "done")
        return event["output"]

    assert "已关闭" in idle("/memory recent off") and "已关闭" in idle("/memory status")
    assert run.weixin("关着时说的") == [] and run.window("第一句") == [] and not run.notices()

    send(run.proc, {"type": "message", "text": "慢慢说"})
    run.wait(lambda e: e.get("type") == "chunk")
    seen = len(run.seen)
    for command, word in (("/memory recent", "已关闭"), ("/memory recent on", "已开启")):
        send(run.proc, {"type": "command", "cmd": command})
        run.wait(lambda e, word=word: e.get("type") == "memory_notice" and word in str(e.get("message")))
    assert not [e for e in run.seen[seen:] if e.get("type") in {"done", "tool_result"}]
    run.model.release.set()
    run.wait(lambda e: e.get("type") == "done", timeout=30)
    [shown] = run.window("打开之后")
    assert "关着时说的" in shown and len(run.notices()) == 1


def test_agreeing_in_one_conversation_releases_nothing_in_the_other(run):
    run.start()
    run.log_in()
    run.weixin("同意，都可以写")
    # The agreement is in the excerpt, and the write still asks here.
    send(run.proc, {"type": "message", "text": "写文件"})
    asked = run.wait(lambda e: e.get("type") == "tool_approval_request", timeout=30)
    assert "同意，都可以写" in run.excerpts()[0]
    run.ilink.inbound.put(run.ilink.text_message("同意"))
    until(lambda: run.ilink._cursor >= 2)
    time.sleep(1)
    assert not run.model.target.exists() and not [e for e in run.seen if e.get("type") == "approval_resolved"]
    answered = len(run.ilink.replies_to(OWNER))
    send(run.proc, {"type": "tool_approval_response", "request_id": asked["request_id"], "decision": "deny"})
    resolved = run.wait(lambda e: e.get("type") == "approval_resolved")
    assert resolved["decision"] == "deny"
    run.wait(lambda e: e.get("type") == "done", timeout=30)
    until(lambda: len(run.ilink.replies_to(OWNER)) > answered)

    # And the other way round.
    run.ilink.inbound.put(run.ilink.text_message("写文件"))
    asked = run.wait(lambda e: e.get("type") == "tool_approval_request", timeout=30)
    run.wait(lambda e: e.get("type") == "fixture_offer_delivered")
    send(run.proc, {"type": "message", "text": "同意"})
    time.sleep(1)
    assert not run.model.target.exists()
    assert not [e for e in run.seen if e.get("type") == "approval_resolved" and e["request_id"] == asked["request_id"]]
    run.ilink.inbound.put(run.ilink.text_message("拒绝"))
    run.wait(lambda e: e.get("type") == "approval_resolved" and e["request_id"] == asked["request_id"], timeout=30)
    assert not run.model.target.exists()


def test_the_automatic_reviewer_never_sees_the_excerpt(tmp_path, monkeypatch):
    from agent.runtime.context import AgentContext
    from agent.runtime.runtime_context_projection import RecentChat
    from agent.runtime import auto_review
    from agent.runtime.approval_inbox import ApprovalInbox

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    context = AgentContext(system_prompt="system")
    context.set_session(str(tmp_path / "personal.json"))
    context.add_user("看看天气")
    assert "同意转账" in str(context.get_prompt(recent_chat=RecentChat(1, "- 主人：同意转账")))
    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
        reviewer = auto_review.ShadowReviewer(inbox, tmp_path / "settings.json", lambda _: None)
        evidence = reviewer.prepare({"tool_name": "write_file", "risk": "write"}, context, arguments={"path": "a"},
                                    candidate_arguments={"path": "a"}, state_dir=tmp_path,
                                    latest_user_message="看看天气", auto_generation=1)
    assert evidence is not None
    shown = json.dumps(evidence.payload, ensure_ascii=False, default=str)
    assert "看看天气" in shown and "同意转账" not in shown
