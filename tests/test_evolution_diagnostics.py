"""User-only readout. Tests use synthetic data and the actual command dispatchers."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agent.cli.memory_commands import execute_memory_command
from agent.cli.skill_commands import execute_skill_command
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.memory import MemoryStore
from agent.runtime.memory_proposals import accept_proposal
from agent.runtime.react import ReActAgent
from agent.runtime.session_recall import SessionRecall, turn_receipts
from agent.runtime.session_store import SessionStore
from agent.runtime.skill_health import note_use
from agent.runtime.skill_provenance import learning_home, skill_stamp
from agent.runtime.skills import SkillStore
from agent.runtime.task_store import TaskStore
from agent.runtime.wiki import input_coverage
from test_auto_review import _call
from test_auto_trial import _trial
from test_backend_task_protocol import _stop_protocol_backend
from test_memory_proposals import CHAT, ScriptedModel, _run, _run_auto, _world
from test_memory_wiki_commands import _start_window
from test_skill_feedback import setup_run as setup_run
from test_tool_disclosure import calls
from wiki_p2_support import msg, wiki_home as wiki_home


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key, filename in [
        ("AGENT_TASK_DB", "tasks.db"),
        ("ASTRA_APPROVAL_DB", "approvals.db"),
        ("ASTRA_SESSION_RECALL_DB", "sessions.db"),
        ("AGENT_SKILLS_PATH", "skills"),
        ("AGENT_SESSION_DIR", "sessions"),
    ]:
        monkeypatch.setenv(key, str(tmp_path / filename))


def read(store):
    out, err = execute_memory_command(store, ["diagnostics"], session_id="test")
    assert not err
    assert all(word in out for word in ("Dreaming", "Wiki", "技能读取", "自动审查"))
    assert "PRIVATE" not in out
    return out


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def test_read_only_no_sources_no_free_form_arguments(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    before = snapshot(tmp_path)
    assert "暂无" in read(store)
    assert execute_memory_command(store, ["diagnostics", "PRIVATE"], session_id="test") == (
        "",
        "Usage: /memory diagnostics",
    )
    assert snapshot(tmp_path) == before


def test_dreaming_reports_empty_retry_filtered_and_decisions(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    first = {"action": "remember", "kind": "preference", "summary": "PRIVATE preference", "evidence": [ids["u1"]]}
    _run(store, archive, ScriptedModel("invalid PRIVATE"))
    _run(store, archive, ScriptedModel({"proposals": [first, first, {}]}), force=True)
    (proposal,) = store.record_store.proposals()
    accept_proposal(store, proposal, archive=archive)
    assert not store.record_store.decide_proposal(proposal["id"], "accepted")
    _run(store, archive, ScriptedModel({"proposals": []}))
    result = read(store)
    assert "后台 · 触发 1 · 请求 1 · 重试 0 · 空提案 0 · 解析失败 1" in result
    assert "手动 · 触发 1 · 请求 1 · 重试 1 · 空提案 0 · 解析失败 0" in result
    assert "去重 1 · 其他过滤 1 · 有效提案 1" in result
    assert "自动采纳 0 · 手动采纳 1 · 当前待处理 0" in result
    assert "未达门槛 1" in result


def test_dreaming_counts_a_blocked_old_statement_on_its_own(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    old, _ = store.remember(kind="preference", summary="Uses CSV")
    store.revise(old.record_id, content="Uses JSONL")
    _run(store, archive, ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": "Uses CSV", "evidence": [ids["u1"]]}]}))
    assert "其他过滤 0 · 有效提案 0 · 拦下旧说法 1" in read(store)


def test_empty_reply_is_not_a_duplicate_or_rejected_change(tmp_path):
    store, archive, _, _ = _world(tmp_path, CHAT)
    _run(store, archive, ScriptedModel({"proposals": []}))
    assert "空提案 1 · 解析失败 0 · 去重 0 · 其他过滤 0 · 有效提案 0" in read(store)


def test_auto_applied_once(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    _run_auto(
        store,
        archive,
        ScriptedModel(
            {
                "proposals": [
                    {"action": "remember", "kind": "preference", "summary": "PRIVATE", "evidence": [ids["u1"]]},
                ]
            }
        ),
    )
    assert "自动采纳 1 · 手动采纳 0 · 当前待处理 0" in read(store)


def test_desktop_command_stays_out_of_history(wiki_home):
    h = wiki_home
    backend = h.root / "window"
    backend.mkdir()
    window = h.session("wiki-window", ws=str(backend))
    before = window.load(readonly=True)["messages"]
    proc, _, seen, wait = _start_window(h, backend)
    try:
        for command in ("/memory diagnostics", "/memory 'diagnostics'"):
            proc.stdin.write(json.dumps({"type": "command", "cmd": command}) + "\n")
            proc.stdin.flush()
            result = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "memory")
            assert not result["error"] and "Dreaming" in result["output"]
            start = len(seen)
            wait(lambda e: e.get("type") == "done")
            assert not any(e.get("type") == "working_memory" for e in seen[start:])
    finally:
        _stop_protocol_backend(proc)
    assert SessionStore(window.logical_path).load(readonly=True)["messages"] == before


def test_legacy_unknown_and_genuine_zero_are_distinct(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    assert "暂无计数凭据" in read(store)
    store.record_store.count_review(datetime.now().date() - timedelta(days=7), "background", {"triggered": 10})
    assert "后台 · 触发 0" in read(store)
    with store.record_store.core_transaction() as db:
        db.execute("DROP TABLE memory_review_counts")
    assert "Dreaming · 暂时无法核对" in read(store)
    with closing(sqlite3.connect(store.path)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_review_counts'").fetchone()


def test_dates_compare_stored_day_and_valid_sources_without_mutations(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    base = datetime(2026, 1, 12, 9)

    def claim(owner, assistant, saved, number=5):
        return {
            "session": "PRIVATE",
            "text": "PRIVATE text",
            "grade": "verified",
            "date": saved,
            "refs": [
                {"short": "u1", "grade": "verified", "ts": owner, "ref": f"archive:{number}", "excerpt": "PRIVATE"},
                {"short": "a1", "grade": "assistant", "ts": assistant, "ref": "archive:9", "excerpt": "PRIVATE"},
            ],
        }

    t = base.timestamp()
    rows = [
        claim(t, t + 1, "2026-01-12"),
        claim(t, t, "2026-01-12"),
        claim(t, t + 86400, "2026-01-13"),
        claim(t, t + 86400, "2026-01-12"),
        claim(None, t, "2026-01-12"),
        claim(t, t + 86400, "2026-01-13", 0),
        claim(t, None, "2026-01-12"),
        claim(t, t + 86400, "PRIVATE"),
    ]
    with store.record_store.core_transaction() as db:
        db.execute(
            """INSERT INTO wiki_digests(session_key,branch,start_offset,end_offset,file_identity,
                   fingerprints,claims,model,created_at,day,status)
                   VALUES('PRIVATE','main',0,1,'{}','[]',?,'test','','','merged')""",
            (json.dumps(rows),),
        )
    before = snapshot(tmp_path)
    assert "已核对 5 · 存档日期错配 1 · 低等级更晚同日 1 · 跨日 2 · 同刻并列 1 · 无法核对 3" in read(store)
    assert before == snapshot(tmp_path)


def test_coverage_only_reads_metadata_and_invalidates_changed_messages(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    directory = tmp_path / "sessions"
    directory.mkdir()
    now = time.time()
    archive = tmp_path / "sessions.db"
    ids = []
    with closing(SessionRecall(archive)) as recall:
        recall.init_db()
        for key in ("personal", "channel_weixin_private_PRIVATE", "desktop_PRIVATE"):
            path = directory / (key + ".json")
            path.write_text("PRIVATE")
            os.utime(path, (now - 4000, now - 4000))
            session = recall.get_or_create_session(key)
            ids.append(recall.log_message(session, "user", "PRIVATE", timestamp=now - 4000))
    with closing(sqlite3.connect(archive)) as db:
        proofs = turn_receipts(db, ids)
    with store.record_store.core_transaction() as db:
        input_coverage.record(
            db,
            {
                proofs[ids[0]]: (input_coverage.CITED, False),
                proofs[ids[1]]: (input_coverage.SENT, True),
                proofs[ids[2]]: (input_coverage.MISSED, False),
            },
            now,
        )
    with monkeypatch.context() as local:
        forbid_bodies(local)
        before = snapshot(tmp_path)
        report = read(store)
        assert snapshot(tmp_path) == before
    assert "个人 · 近 7 天 1/1 · 已引用 1" in report
    assert "微信 · 近 7 天 1/1 · 已引用 0 · 送达未引用 1" in report
    assert "工作 · 近 7 天 0/1 · 已引用 0 · 送达未引用 0 · 未送达 1" in report
    assert "截断 1" in report
    with closing(sqlite3.connect(archive)) as db:
        db.execute("UPDATE messages SET content='PRIVATE new' WHERE id=?", (ids[0],))
        db.commit()
        assert read(store).count("无历史凭据 1") == 1
        assert read(store).count("无法判断 0") == 3
        db.execute("UPDATE recall_meta SET value=? WHERE key='archive_id'", ("f" * 32,))
        db.commit()
        assert read(store).count("无历史凭据 1") == 3
        assert read(store).count("无法判断 0") == 3
        db.execute("DROP TABLE wiki_input_proofs")
        db.commit()
        assert read(store).count("无历史凭据 1") == 3
        assert read(store).count("无法判断 0") == 3


def forbid_bodies(monkeypatch):
    original = sqlite3.connect
    forbidden = {
        "content",
        "input_text",
        "input_json",
        "reason",
        "quote",
        "request_json",
        "title",
        "summary",
        "payload_json",
        "evidence_json",
        "error",
        "snippet_metadata",
    }

    def connect(*args, **kwargs):
        db = original(*args, **kwargs)

        def authorize(code, table, column, *unused):
            if code == sqlite3.SQLITE_READ and column in forbidden and table != "review_local_checks":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorize)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)


def test_skill_usage_direct_counts_and_deduped_receipts(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    skills = SkillStore(tmp_path / "skills")
    assert not execute_skill_command(skills, ["create", "booklet", "PRIVATE"])[1]
    assert not execute_skill_command(skills, ["show", "booklet"])[1]
    note_use(skills, "booklet", "read", file_path="references/PRIVATE.md")
    note_use(skills, "booklet", "read")  # Historical counts do not identify the file.
    other = tmp_path / "elsewhere"
    other.mkdir()
    note_use(skills, "booklet", "read", other, file_path="SKILL.md")
    tasks = TaskStore(tmp_path / "tasks.db")
    run = tasks.start_run("r1", "PRIVATE")["id"]

    def step(n, stamp=None, *, call="same", status="completed"):
        key = tasks.start_step(run, str(n), "tool", name="skill_view", input_value={"name": "PRIVATE"})["id"]
        tasks.finish_step(key, status=status, output={"id": call, "_skill_read": stamp, "output": "PRIVATE"})

    current = skill_stamp(skills.root, tmp_path, "booklet", "SKILL.md", "a" * 64)
    step(1, current)
    step(2, current)
    step(3, {**current, "version": "b" * 64})
    step(4, {**current, "file": "references/PRIVATE.md"})
    step(5, {**current, "scope": "e" * 64})
    step(6, {**current, "library": "e" * 16})
    step(7, current, call="failed", status="failed")
    step(8, call="legacy")
    step(9, call="legacy")
    step(10, {**current, "version": ""}, call="bad-version")
    monkeypatch.delenv("ASTRA_PROJECT_TRUST", raising=False)
    assert "技能读取 · 当前工作区不可用" in read(store)
    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", str(tmp_path))
    before = snapshot(tmp_path)
    forbid_bodies(monkeypatch)
    result = read(store)
    assert "可归属累计 6" in result
    assert "直接读取 · 累计 3 · 最早跟踪日 " in result
    assert "主文件 1 · 附件 1 · 旧记录未分文件 1 · 主动查看 1 · 非任务调用 1" in result
    assert "任务回执 · 累计主文件 2 · 附件 1 · 窗口内主文件 2 · 附件 1 · 全库无归属凭据 2" in result
    assert before == snapshot(tmp_path)
    path = learning_home(skills.root) / "usage.json"
    path.write_text("PRIVATE {")
    report = read(store)
    assert "来源不全，未合计" in report and "直接读取 · 暂时无法核对" in report
    assert "任务回执 · 累计主文件 2" in report


def test_only_finished_automatic_denials_are_counted(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:

        def add(code, model=None, *, sent=False, mode="auto", applied="auto_denied", finish=True, source="auto_deny"):
            row = inbox.create({"tool_name": "PRIVATE"})
            inbox.start_shadow_review(
                row.request_id,
                row.created_at,
                "PRIVATE",
                rule_verdict="card",
                hard_floor_kind=None,
                prompt_version="v",
                snippet_metadata="[]",
                redaction_counts="{}",
                input_chars=3,
                mode=mode,
            )
            if finish:
                inbox.resolve(row.request_id, "deny", source=source)
                inbox.finish_shadow_review(
                    row.request_id,
                    {
                        "applied": applied,
                        "card_reason": code,
                        "model_decision": model,
                        "reason": "PRIVATE",
                        "quote": "PRIVATE",
                        "sent_at": datetime.now(timezone.utc).isoformat() if sent else None,
                    },
                )
                inbox.finish_shadow_review(row.request_id, {"applied": "auto_denied", "card_reason": "repeat"})

        add("private_egress")
        add("unseen_code")
        add("reviewer_deny", "deny", sent=True)
        add("reviewer_unavailable", sent=True)
        add("reviewer_allow", "allow", sent=True)
        add("reviewer_unavailable")
        add("reviewer_allow", "allow")
        add("PRIVATE")
        add("unseen_code", source="human")
        add("unseen_code", mode="shadow")
        add("unseen_code", applied="card")
        add("unseen_code", finish=False)
        inbox.count_local_check("input_structure")
    before = snapshot(tmp_path)
    forbid_bodies(monkeypatch)
    result = read(store)
    assert "自动审查 · 已完成自动拒绝 8 · 其中有送审记录 3" in result
    local = next(line for line in result.splitlines() if line.startswith("本地拦截"))
    assert "reviewer_allow 1" in local and "reviewer_unavailable 1" in local
    assert "private_egress 1" in result and "unseen_code 1" in result and "其他 1" in result
    assert "模型拒绝 · reviewer_deny 1" in result and "无法裁决 · reviewer_unavailable 1" in result
    assert "模型允许后拒绝 · reviewer_allow 1" in result
    assert "本地预检 1（未计入） · input_structure 1" in result
    assert snapshot(tmp_path) == before


def test_active_wal_and_standing_review(tmp_path):
    from agent.runtime.memory_proposals import review_standing

    store = MemoryStore(tmp_path / "memory.db")
    store.remember(kind="preference", summary="PRIVATE")
    model = ScriptedModel({"proposals": []})
    asyncio.run(review_standing(store, lambda: (model, "test")))
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("UPDATE memory_review_counts SET total=total+2 WHERE metric='triggered'")
        db.commit()
        assert store.path.with_name("memory.db-wal").stat().st_size > 0
        before = snapshot(tmp_path)
        assert "常驻复查 · 触发 3 · 请求 1 · 重试 0 · 空提案 1" in read(store)
        assert before == snapshot(tmp_path)
        assert len(model.requests) == 1


def test_real_digest_receipts_match_existing_status_without_rerunning(wiki_home, monkeypatch):
    h = wiki_home
    h.on()
    t = time.time() - 7200
    h.session("personal", [msg("user", "PRIVATE user", t), msg("assistant", "PRIVATE answer", t + 1)])
    h.run()
    expected = next(line for line in h.command("status").splitlines() if "Wiki 输入覆盖 · 个人" in line)
    assert "已引用 1" in expected
    requests = len(h.sent)
    before = snapshot(h.root)
    forbid_bodies(monkeypatch)
    assert expected in read(h.memory)
    assert before == snapshot(h.root)
    assert len(h.sent) == requests


def test_frontend_tool_and_direct_show_count_once_each(setup_run, tmp_path, monkeypatch, capsys):
    from agent.cli.main import handle_slash

    skills, tasks, run_id, tools = setup_run
    monkeypatch.setenv("AGENT_TASK_DB", str(tasks.path))
    store = MemoryStore(tmp_path / "memory.db")
    agent = ReActAgent("test", SimpleNamespace(), tools, task_store=tasks, skill_store=skills, memory_store=store)
    assert not execute_skill_command(skills, ["show", "first"])[1]
    call = calls(("c1", "skill_view", {"name": "first", "file_path": "references/test.md"}))["calls"][0]
    assert asyncio.run(agent._execute_tool_call(call, task_id=run_id))["output"] == "PRIVATE_ATTACHMENT"
    assert not asyncio.run(tools.execute("skill_view", {"name": "first"}))["error"]
    capsys.readouterr()
    asyncio.run(handle_slash("/memory diagnostics", agent))
    report = capsys.readouterr().out
    assert "可归属累计 3" in report and "主动查看 1 · 非任务调用 1" in report
    assert "任务回执 · 累计主文件 0 · 附件 1" in report
    assert "PRIVATE" not in report


@pytest.mark.skipif(os.name != "posix" or not os.access("/usr/bin/python3", os.X_OK), reason="system Python")
def test_real_local_denial_does_not_become_a_model_denial(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    call = _call("execute_shell", command="/usr/bin/python3 -I rows.py", environment="posix")
    with _trial(tmp_path, calls=[call], policy="permissive", no_card=True) as run:
        (run.project / "rows.py").write_text("print('PRIVATE')")
        run.start()
        assert run.result()["code"] == "auto_review_denied"
        run.completed()
        assert not run.server.posts
        report = read(store)
        assert "本地拦截 · unseen_code 1" in report and "其中有送审记录 0" in report
        assert not run.server.posts


def test_instrumentation_failure_does_not_drop_archive_or_duplicate_acceptance(tmp_path, caplog):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    with closing(SessionRecall(archive)) as recall:
        recall.init_db()
        session = recall.get_or_create_session("personal")
        with closing(sqlite3.connect(archive)) as db:
            db.execute("""CREATE TRIGGER proof_fault BEFORE INSERT ON wiki_input_proofs BEGIN
                         SELECT RAISE(ABORT, 'PRIVATE'); END""")
        mid = recall.log_message(session, "user", "PRIVATE additional message")
        with closing(sqlite3.connect(archive)) as db:
            assert turn_receipts(db, [mid])[mid]
            assert not db.execute("SELECT 1 FROM wiki_input_proofs WHERE message_id=?", (mid,)).fetchall()
    with store.record_store.core_transaction() as db:
        db.execute("DROP TABLE memory_review_counts")
    result = _run(
        store,
        archive,
        ScriptedModel(
            {
                "proposals": [
                    {"action": "remember", "kind": "observation", "summary": "PRIVATE one", "evidence": [ids["u1"]]}
                ]
            }
        ),
    )
    assert len(result.proposed) == 1
    accept_proposal(store, store.record_store.proposals()[0], archive=archive)
    assert not store.record_store.proposals()
    assert len(store.record_store.proposals(status="accepted")) == 1
    assert "PRIVATE" not in caplog.text


@pytest.mark.parametrize(
    "reason,override",
    [
        ("user_policy", {"policy_tightened": True}),
        ("policy_denied", {"skip_reason": "policy_denied"}),
        ("private_egress", {"skip_reason": "private_egress"}),
        ("script_budget", {"skip_reason": "script_budget"}),
        ("consent_required", {"skip_reason": "consent_required"}),
    ],
)
def test_formal_allow_followed_by_policy_denial_stays_in_formal_review(tmp_path, reason, override):
    from agent.runtime.auto_authorization import review_decision
    from agent.runtime.auto_review import ReviewInput

    store = MemoryStore(tmp_path / "memory.db")
    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
        card = inbox.create({"tool_name": "execute_shell"})
        result = {"model_decision": "allow", "final_verdict": "allow", "sent_at": card.created_at, **override}
        decision = review_decision(ReviewInput({}), result, no_card=True, sample=lambda: False)
        assert (decision.action, decision.reason) == ("deny", reason)
        inbox.start_shadow_review(
            card.request_id,
            card.created_at,
            "execute_shell",
            rule_verdict="none",
            hard_floor_kind=None,
            prompt_version="v",
            snippet_metadata="[]",
            redaction_counts="{}",
            input_chars=1,
            mode="auto",
        )
        inbox.resolve(card.request_id, "deny", source="auto_deny")
        inbox.finish_shadow_review(
            card.request_id, {**result, "applied": "auto_denied", "card_reason": decision.reason}
        )

    report = read(store)
    assert "已完成自动拒绝 1 · 其中有送审记录 1" in report
    assert f"模型允许后拒绝 · {reason} 1" in report
    assert "本地拦截 · 0" in report and "影子评审 · 送审 0" in report


@pytest.mark.parametrize("predictions", [("allow",), ("allow", "deny", None)], ids=["shadow-allow", "mixed"])
def test_unseen_audit_predictions_never_decide_the_local_refusal(tmp_path, predictions):
    from agent.runtime.auto_authorization import AutoDenials, host_decision
    from agent.runtime.auto_review import ReviewInput, ShadowReviewer

    store = MemoryStore(tmp_path / "memory.db")

    async def run():
        with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
            reviewer = ShadowReviewer(inbox, tmp_path / "settings.json", lambda _: None)
            try:
                for prediction in predictions:
                    card = inbox.create({"tool_name": "execute_shell"})
                    evidence = ReviewInput({"tool": "execute_shell"}, unseen_code=True, unseen_named="latest")
                    decision = host_decision(
                        evidence, card.request, denials=AutoDenials(), scope=None, bypass_forbidden=False
                    )
                    assert decision.action == "deny" and evidence.should_shadow_unseen(decision.reason)
                    inbox.resolve(card.request_id, "deny", source="auto_deny")
                    result = {"model_decision": prediction, "sent_at": card.created_at, "reason": "PRIVATE"}
                    reviewer.record_trial(
                        card,
                        evidence,
                        {"applied": "auto_denied", "card_reason": decision.reason},
                        asyncio.create_task(asyncio.sleep(0, result=result)),
                    )
                await reviewer.wait_idle()
            finally:
                await reviewer.close()

    asyncio.run(run())
    report = read(store)
    assert f"已完成自动拒绝 {len(predictions)} · 其中有送审记录 0" in report
    assert f"本地拦截 · unseen_code {len(predictions)}" in report
    assert "模型拒绝 · 0" in report and "模型允许后拒绝 · 0" in report
    assert (
        f"影子评审 · 送审 {len(predictions)} · 预测允许 1 · 预测拒绝 {predictions.count('deny')}"
        f" · 无结论 {predictions.count(None)}"
    ) in report


def test_unavailable_route_and_revocation_do_not_trigger_review(tmp_path):
    from agent.runtime.memory_proposals import consolidate

    store, archive, _, _ = _world(tmp_path, CHAT)
    model = ScriptedModel({"proposals": []})
    for route in ((None, "PRIVATE"), (model, "test", lambda: "consent_revoked")):
        assert asyncio.run(consolidate(store, archive, lambda route=route: route)).skipped
    report = read(store)
    assert not model.requests
    assert "后台 · 触发 0 · 请求 0" in report and "未能发起 2" in report


def test_builtin_view_uses_host_args_without_counting_unattributed_reads(setup_run, tmp_path, monkeypatch):
    from agent.runtime.skills import CORE_SKILL_NAME

    skills, tasks, run_id, tools = setup_run
    store = MemoryStore(tmp_path / "memory.db")
    monkeypatch.setenv("AGENT_TASK_DB", str(tasks.path))
    agent = ReActAgent("test", SimpleNamespace(), tools, task_store=tasks, skill_store=skills, memory_store=store)
    call = calls(("built-in", "skill_view", {"name": CORE_SKILL_NAME}))["calls"][0]
    assert not asyncio.run(agent._execute_tool_call(call, task_id=run_id)).get("error")
    forbid_bodies(monkeypatch)
    result, err = execute_memory_command(store, ["diagnostics"], session_id="test", skill_store=skills)
    assert not err and "全库内置 1" in result and "全库无归属凭据 0" in result
    assert "累计主文件 0 · 附件 0" in result


def test_coverage_distinguishes_no_proof_unavailable_and_uncertain(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db")
    old = time.time() - 4000
    logs = tmp_path / "sessions"
    logs.mkdir()
    path = logs / "personal.json"
    path.write_text("PRIVATE")
    os.utime(path, (old, old))
    with closing(SessionRecall(tmp_path / "sessions.db")) as recall:
        recall.init_db()
        sid = recall.get_or_create_session("personal")
        mids = [recall.log_message(sid, "user", "PRIVATE", timestamp=old) for _ in range(4)]
        other = recall.get_or_create_session("desktop_PRIVATE")
        recall.log_message(other, "user", "PRIVATE", timestamp=old)
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as db:
        receipts = turn_receipts(db, mids)
        db.execute("DELETE FROM wiki_input_proofs WHERE message_id=?", (mids[0],))
        db.commit()
    with store.record_store.core_transaction() as db:
        input_coverage.record(
            db,
            {receipts[mids[1]]: (input_coverage.UNCERTAIN, False), receipts[mids[2]]: (input_coverage.CITED, False)},
            time.time(),
        )
    forbid_bodies(monkeypatch)
    report = read(store)
    personal = next(line for line in report.splitlines() if "覆盖 · 个人" in line)
    work = next(line for line in report.splitlines() if "覆盖 · 工作" in line)
    assert "1/4" in personal and "无法判断 1" in personal and "无历史凭据 1" in personal and "无送达回执 1" in personal
    assert "数据源不可用 1" in work and "无法判断 0" in work
    assert "滚动 168 小时" in report
    monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(tmp_path / "missing"))
    assert "Wiki 输入覆盖 · 数据源不可用" in read(store)


def test_wiki_status_excludes_null_content(wiki_home):
    h = wiki_home
    h.on()
    h.session("personal", [msg("user", "PRIVATE", h.now - 5000)])
    with closing(sqlite3.connect(h.archive)) as db:
        db.execute("UPDATE messages SET content=NULL WHERE role='user'")
        db.commit()
    line = next(line for line in h.command("status").splitlines() if "覆盖 · 个人" in line)
    assert "排除 1" in line and "无法判断 0" in line


def test_live_wal_statistics_read_committed_metadata_without_copying(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", str(tmp_path))
    store = MemoryStore(tmp_path / "memory.db")
    tasks = TaskStore(tmp_path / "tasks.db")
    paths = {tasks.path, tmp_path / "sessions.db"}
    copied = []
    copy = shutil.copyfile

    def track(src, dst, *args, **kwargs):
        if src in paths:
            copied.append(src)
        return copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", track)
    logs = tmp_path / "sessions"
    logs.mkdir()
    (logs / "personal.json").touch()
    stamp = skill_stamp(tmp_path / "skills", tmp_path, "booklet", "SKILL.md", "a" * 64)
    with closing(SessionRecall(tmp_path / "sessions.db")) as recall, tasks.keep_open():
        recall.init_db()
        sid = recall.get_or_create_session("personal")
        recall.log_message(sid, "user", "PRIVATE")
        run = tasks.start_run("r", "PRIVATE")["id"]
        step = tasks.start_step(run, "1", "tool", name="skill_view")
        tasks.finish_step(step["id"], output={"id": "real", "_skill_read": stamp, "output": "PRIVATE"})
        assert all(os.stat(str(path) + "-wal").st_size for path in paths)
        with closing(sqlite3.connect(tasks.path)) as writer:
            writer.execute("UPDATE steps SET status='failed'")

            def durable():
                return [
                    (p.stat().st_mtime_ns, p.read_bytes())
                    for p in tmp_path.iterdir()
                    if p in paths or p.name.endswith("-wal")
                ]

            before = durable()
            report = read(store)
            assert "累计主文件 1" in report and "未到期 1" in report
            assert durable() == before
            writer.commit()
            assert "累计主文件 0" in read(store)
        assert not copied


def test_missing_wal_index_fails_closed_without_creating_sidecars(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db")
    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", str(tmp_path))
    tasks = TaskStore(tmp_path / "tasks.db")
    isolated_copy = tmp_path / "incomplete.db"
    with tasks.keep_open():
        tasks.start_run("example", "PRIVATE")
        isolated_copy.write_bytes(tasks.path.read_bytes())
        (tmp_path / "incomplete.db-wal").write_bytes((tmp_path / "tasks.db-wal").read_bytes())
    monkeypatch.setenv("AGENT_TASK_DB", str(isolated_copy))
    before = snapshot(tmp_path)
    assert "任务回执 · 暂时无法核对" in read(store)
    assert snapshot(tmp_path) == before


def test_busy_log_can_advance_during_a_consistent_read(tmp_path):
    from agent.cli.memory_diagnostics import _reader

    tasks = TaskStore(tmp_path / "tasks.db")
    with tasks.keep_open():
        tasks.start_run("one", "PRIVATE")
        with _reader(tasks.path, journal=True) as db:
            assert db.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                db.execute("DELETE FROM task_runs")
            tasks.start_run("two", "PRIVATE")
            assert db.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 1
        with _reader(tasks.path, journal=True) as db:
            assert db.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 2


def test_zero_results_vs_rolling_week_and_out_of_window_messages(tmp_path):
    now = time.time()
    day = 86400
    store = MemoryStore(tmp_path / "memory.db")
    directory = tmp_path / "sessions"
    directory.mkdir()
    log = directory / "personal.json"
    log.write_text("PRIVATE")
    os.utime(log, (now - 3900, now - 3900))
    with closing(SessionRecall(tmp_path / "sessions.db")) as recall:
        recall.init_db()
        sid = recall.get_or_create_session("personal")
        for age in (day * 7 - 60, day * 7 + 60):
            recall.log_message(sid, "user", "PRIVATE", timestamp=now - age)
    line = next(line for line in read(store).splitlines() if "覆盖 · 个人" in line)
    assert "近 7 天 0/1" in line and "无送达回执 1" in line and "无历史凭据 0" in line
