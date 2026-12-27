"""A retry, compaction or snapshot must not lose or reassign Wiki evidence."""

from contextlib import closing

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.background_completion import wake_prompt
from agent.runtime.context import AgentContext
from agent.runtime.context_compressor import SUMMARY_PREFIX
from agent.runtime.session_recall import SessionRecall
from agent.runtime.session_store import SessionStore
from test_wiki_input_coverage import change_source
from wiki_p2_support import call, msg, wiki_home as wiki_home

KEYS = ["personal", "desktop", "channel_weixin_private_demo"]


def user(t, label):
    return [msg("user", label, t), msg("assistant", "reply-for-" + label, t + 1)]


def completion(t):
    return [
        msg("user", wake_prompt(["REPORT_ONLY"]), t, provenance="background_completion"),
        msg("assistant", "CONFIRM_ONLY", t + 1),
    ]


def take(h, manual=False):
    n = len(h.sent)
    h.run(manual=manual)
    return "\n".join(x for _, x, _ in h.sent[n:] if x.startswith("Session:"))


def start(h):
    h.on()
    h.handler = lambda *_: {"claims": []}
    return h.now - 4000


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("kind", ["late", "completion"])
@pytest.mark.parametrize("change", ["control", "retry_alone", "retry_and_next"])
def test_requeue_vs_newer_evidence(wiki_home, key, kind, change):
    h = wiki_home
    t = start(h)
    h.session(key, user(t, "OLD_FAILURE"))
    h.handler = lambda *_: {"wrong": []}
    take(h)
    h.now += 86400
    take(h, manual=True)
    assert h.rows("SELECT id FROM wiki_digests WHERE status='skipped_invalid'")
    h.handler = lambda *_: {"claims": []}
    t = h.now - 4600
    opening = user(t, "STABLE")
    if kind == "late":
        opening[1] = msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "c1")])
    h.session(key, opening, append=True)
    assert "STABLE" in take(h)
    if kind == "completion":
        h.session(key, completion(t + 5), append=True)
        assert not take(h)
    if change != "control":
        h.command("model", "digest", "local::other")
        assert h.rows("SELECT id FROM wiki_digests WHERE status='digest_retry'")
        h.writer = h.new_writer()
        if change == "retry_alone":
            p = take(h, manual=True)
            assert "OLD_FAILURE" in p and "REPORT_ONLY" not in p
    if kind == "late":
        h.session(
            key,
            [msg("tool", "REPORT_ONLY", t + 7, tool_call_id="c1"), msg("assistant", "CONFIRM_ONLY", t + 8)],
            append=True,
        )
    h.session(key, user(t + 10, "CURRENT"), append=True)
    payload = take(h, manual=True)
    assert "CURRENT" in payload and "STABLE" not in payload
    assert not take(h, manual=True)
    h.writer = h.new_writer()
    h.session(key, user(t + 12, "FINAL_CONTROL"), append=True)
    extra = take(h, manual=True)
    assert "FINAL_CONTROL" in extra
    assert "REPORT_ONLY" not in extra and "CONFIRM_ONLY" not in extra
    assert payload.count("REPORT_ONLY") == payload.count("CONFIRM_ONLY") == 1, payload


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("compact", [False, True])
def test_active_notice_survives_owner_compaction(wiki_home, key, compact):
    h = wiki_home
    t = start(h)
    owner = user(t, "OWNER")
    notice = completion(t + 10)
    store = h.session(key, owner + notice)
    if compact:
        # Only the old opening has been compacted. The task result is still on the active head.
        current = [{"role": "user", "content": SUMMARY_PREFIX + " SUMMARY"}] + notice
        store.save({"messages": current})
    h.session(key, user(t + 20, "CURRENT"), append=True)
    active = store.load(readonly=True)["messages"]
    assert any("REPORT_ONLY" in m.get("content", "") for m in active)
    payload = take(h)
    assert "OWNER" in payload and "CURRENT" in payload and "SUMMARY" not in payload
    assert payload.count("REPORT_ONLY") == payload.count("CONFIRM_ONLY") == 1, payload


@pytest.mark.parametrize("snapshot", [False, True])
def test_held_notification_across_snapshot(wiki_home, snapshot):
    h = wiki_home
    t = start(h)
    first = user(t, "OWNER")
    store = h.session(messages=first)
    assert "OWNER" in take(h)
    notice = completion(t + 4)
    h.session(messages=notice, append=True)
    assert not take(h)
    fresh = user(t + 10, "CURRENT")
    store.save({"messages": first + notice + fresh}, append_from=len(first + notice), snapshot=snapshot)
    h.archive_messages("desktop", fresh)
    payload = take(h)
    assert "CURRENT" in payload and "OWNER" not in payload
    assert payload.count("REPORT_ONLY") == payload.count("CONFIRM_ONLY") == 1, payload


@pytest.mark.parametrize("source", ["peer_message", "delegate", "session_wakeup"])
def test_snapshot_does_not_resurrect_an_unrelated_suppressed_turn(wiki_home, source):
    h = wiki_home
    t = start(h)
    first = user(t, "OWNER")
    store = h.session(messages=first)
    take(h)
    notice = [msg("user", "SKIPPED_NOTICE", t + 2, provenance=source), msg("assistant", "SKIPPED_REPLY", t + 3)]
    h.session(messages=notice, append=True)
    assert not take(h)
    fresh = user(t + 10, "CURRENT")
    store.save({"messages": first + notice + fresh}, append_from=4, snapshot=True)
    h.archive_messages("desktop", fresh)
    payload = take(h)
    assert "CURRENT" in payload and "SKIPPED_" not in payload


@pytest.mark.parametrize("clock", ["same", "ms", "actual"])
def test_background_is_not_an_owner(wiki_home, clock):
    h = wiki_home
    t = start(h)
    first = user(t, "OWNER")
    store = h.session(messages=first)
    text = wake_prompt(["REPORT_ONLY"])
    item = Msg(
        sender="scheduler", role="user", content=[ContentBlock.text(text)], metadata={"source": "background_completion"}
    )
    if clock == "actual":
        with closing(SessionRecall(h.archive)) as sr:
            sr.init_db()
            sid = sr.get_or_create_session("desktop")
            sr.log_message(sid, "user", item.get_text())
        ctx = AgentContext()
        ctx.add_user(item.to_chat_content(), provenance=item.metadata["source"], skill_source=False)
        notice = ctx.messages[-1]
    else:
        notice = msg("user", text, t + 10, provenance=item.metadata["source"])
        h.archive_messages("desktop", [dict(notice, timestamp=notice["timestamp"] - (0.001 if clock == "ms" else 0))])
    store.save({"messages": first + [notice, msg("assistant", "CONFIRM_ONLY", notice["timestamp"] + 1)]}, append_from=2)
    payload = take(h)
    assert "OWNER" in payload and "REPORT_ONLY" in payload
    line = next(l for l in h.command().splitlines() if "Wiki 输入覆盖 · 工作" in l)
    assert "1/1" in line and "排除 1" in line and "未送达 0" in line, line


def test_undo_before_scan_is_out_of_scope(wiki_home):
    h = wiki_home
    t = start(h)
    a = user(t, "RETAIN")
    store = h.session(messages=a + user(t + 10, "UNDONE"))
    store.save({"messages": a})
    payload = take(h)
    line = next(l for l in h.command().splitlines() if "Wiki 输入覆盖 · 工作" in l)
    assert "RETAIN" in payload and "UNDONE" not in payload
    assert "1/1" in line and "排除 1" in line and "未送达 0" in line, line


@pytest.mark.parametrize("reason", ["delivery", "undo"])
@pytest.mark.parametrize("mode", ["unique", "multiple", "outside"])
def test_exclusion_needs_unambiguous_archive_evidence(wiki_home, reason, mode):
    h = wiki_home
    t = start(h)
    keep = user(t, "KEEP")
    store = h.session(messages=keep)
    hidden = msg("user", "same text", t + 12)
    if reason == "delivery":
        hidden["provenance"] = "background_completion"
    store.save({"messages": keep + [hidden]}, append_from=len(keep))
    if reason == "undo":
        store.save({"messages": keep})
    copies = [dict(hidden, timestamp=t + 11.99)]
    if mode == "multiple":
        copies.append(dict(hidden, timestamp=t + 11.98))
    if mode == "outside":
        copies[0]["timestamp"] -= 86400
    h.archive_messages("desktop", copies + [msg("user", "unrelated gap", t + 13)])
    assert "KEEP" in take(h)
    line = next(s for s in h.command().splitlines() if "Wiki 输入覆盖 · 工作" in s)
    if mode == "multiple":
        assert "1/4" in line and "排除 0" in line and "无法判断 2" in line and "未送达 1" in line
    elif mode == "outside":
        assert "1/3" in line and "排除 0" in line and "未送达 2" in line
    else:
        assert "1/2" in line and "排除 1" in line and "未送达 1" in line


@pytest.mark.parametrize("change", ["notice", "reply", "privacy", "owner", "journal", "workspace", "archive"])
def test_snapshot_cannot_rebind_a_held_notification(wiki_home, change):
    h = wiki_home
    t = start(h)
    first = user(t, "OWNER")
    store = h.session(messages=first)
    take(h)
    notice = completion(t + 4)
    h.session(messages=notice, append=True)
    assert not take(h)
    if change == "notice":
        notice[0]["timestamp"] += 1
    elif change == "reply":
        notice[1]["content"] = "confirm_only"
    elif change == "privacy":
        notice[0]["metadata"] = {"private": True}
    elif change == "owner":
        first[0]["timestamp"] -= 10
    elif change == "journal":
        store.jsonl_path.write_bytes(store.jsonl_path.read_bytes().replace(b"OWNER", b"OTHER"))
    fresh = user(t + 10, "CURRENT")
    store.save({"messages": first + notice + fresh}, append_from=4, snapshot=True)
    h.archive_messages("desktop", fresh)
    if change in {"workspace", "archive"}:
        change_source(h, change)
    h.writer = h.new_writer()
    payload = take(h, manual=True)
    assert "CURRENT" in payload and "REPORT_ONLY" not in payload and "confirm_only" not in payload.lower()


@pytest.mark.parametrize("change", ["compaction", "compaction_then_wait", "undo", "new_unverified", "private"])
def test_only_proven_active_notices_survive_removal_of_an_opening(wiki_home, change):
    h = wiki_home
    t = start(h)
    first = user(t, "OWNER")
    store = h.session(messages=first)
    take(h)
    notice = completion(t + 8)
    if change == "private":
        notice[0]["metadata"] = {"private": True}
    other = user(t + 3, "UNCONFIRMED") if change == "new_unverified" else []
    store.save({"messages": first + other + notice}, append_from=2)
    if change == "undo":
        store.save({"messages": first})
    else:
        store.save({"messages": [{"role": "user", "content": SUMMARY_PREFIX + " SUMMARY"}] + notice})
    if change == "compaction_then_wait":
        assert not take(h)
        h.writer = h.new_writer()
    h.session(messages=user(t + 15, "CURRENT"), append=True)
    payload = take(h, manual=True)
    assert "CURRENT" in payload and "OWNER" not in payload
    expected = change in {"compaction", "compaction_then_wait"}
    assert payload.count("REPORT_ONLY") == payload.count("CONFIRM_ONLY") == int(expected)


@pytest.mark.parametrize("change", ["private", "request_local", "reordered", "moved", "before_notice"])
def test_compaction_does_not_widen_the_authority_of_a_notice(wiki_home, change):
    h = wiki_home
    t = start(h)
    first = user(t, "OWNER")
    store = h.session(messages=first)
    take(h)
    notice = completion(t + 8)
    summary = {"role": "user", "content": SUMMARY_PREFIX + " SUMMARY"}
    if change == "before_notice":
        store.save({"messages": [summary]})
        store.save({"messages": [summary] + notice}, append_from=1)
    else:
        store.save({"messages": first + notice}, append_from=2)
        if change == "private":
            notice[0]["metadata"] = {"private": True}
        if change == "request_local":
            notice[0]["_request_local_result"] = True
        store.save({"messages": [summary] + notice + (first if change == "reordered" else [])})
    h.session(messages=user(t + 15, "CURRENT"), append=True)
    if change == "moved":
        change_source(h, "workspace")
    payload = take(h)
    assert "CURRENT" in payload
    assert "REPORT_ONLY" not in payload and "CONFIRM_ONLY" not in payload


def test_two_identical_deliveries_with_exact_times_stay_out_of_denominator(wiki_home):
    h = wiki_home
    t = start(h)
    h.session(messages=user(t, "KEEP") + completion(t + 3) + completion(t + 8))
    assert take(h).count("REPORT_ONLY") == 2
    line = next(s for s in h.command().splitlines() if "Wiki 输入覆盖 · 工作" in s)
    assert "1/1" in line and "排除 2" in line and "未送达 0" in line, line


def test_old_notification_cannot_absorb_a_new_archive_gap_on_full_replay(wiki_home):
    h = wiki_home
    t = start(h)
    h.session(messages=user(t, "KEEP"))
    take(h)
    notice = completion(t + 3)
    h.session(messages=notice, append=True)
    assert not take(h)
    # A separate unjournaled row in the next batch has the same text.
    h.archive_messages("desktop", [msg("user", notice[0]["content"], t + 6)])
    h.session(messages=user(t + 8, "CURRENT"), append=True)
    assert take(h).count("REPORT_ONLY") == 1
    line = next(s for s in h.command().splitlines() if "Wiki 输入覆盖 · 工作" in s)
    assert "2/3" in line and "排除 1" in line and "未送达 1" in line, line


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("moment", ["before", "after", "new_owner", "retained"])
def test_pending_notice_across_both_compaction_and_refresh(wiki_home, moment, snapshot):
    h = wiki_home
    t = start(h)
    task = user(t + 2, "REAL_TASK")
    summary = [{"role": "user", "content": SUMMARY_PREFIX + " handoff"}]
    head = user(t, "OLDER") + task
    store = h.session(messages=head)
    assert "REAL_TASK" in take(h)
    if moment in {"before", "new_owner"}:
        head = summary + task
        store.save({"messages": head})
        if moment == "new_owner":
            fresh = user(t + 4, "NEW_TASK")
            h.session(messages=fresh, append=True)
            head += fresh
            assert "NEW_TASK" in take(h)
    notice = completion(t + 6)
    h.session(messages=notice, append=True)
    head += notice
    assert not take(h)
    if moment in {"after", "retained"}:
        head = summary + (task if moment == "retained" else []) + notice
        store.save({"messages": head})
    fresh = user(t + 8, "CURRENT")
    store.save({"messages": head + fresh}, append_from=len(head), snapshot=snapshot)
    h.archive_messages("desktop", fresh)
    h.writer = h.new_writer()
    text = take(h, manual=True)
    assert "CURRENT" in text and text.count("REPORT_ONLY") == text.count("CONFIRM_ONLY") == 1
    assert "REAL_TASK" not in text and "NEW_TASK" not in text and "OLDER" not in text
    # Check another full read of the same journal after the refreshed snapshot.
    h.session(messages=completion(t + 12), append=True)
    assert not take(h)
    h.session(messages=user(t + 16, "LAST"), append=True)
    text = take(h)
    assert "LAST" in text and "CURRENT" not in text and "NEW_TASK" not in text
    assert text.count("REPORT_ONLY") == text.count("CONFIRM_ONLY") == 1


@pytest.mark.parametrize("tamper", [False, True])
def test_open_tool_chain_with_a_snapshot_predating_the_journal(wiki_home, tamper):
    h = wiki_home
    t = start(h)
    store = SessionStore(h.directory / "desktop.json")
    first = [msg("user", "BASE_ONLY", t)]
    store.save_snapshot({"messages": first})
    h.archive_messages("desktop", first)
    first.append(msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]))
    store.save({"messages": first}, append_from=1)
    assert "BASE_ONLY" in take(h)
    if tamper:
        first[1]["tool_calls"] = [call("read_file", {"path": ".env"}, "run")]
    late = [msg("tool", "DELAYED", t + 4, tool_call_id="run"), msg("assistant", "DONE", t + 5)]
    store.save({"messages": first + late}, append_from=2, snapshot=True)
    h.archive_messages("desktop", late)
    result = take(h)
    assert ("DELAYED" in result) == ("DONE" in result) == (not tamper)
    assert "BASE_ONLY" not in result


@pytest.mark.parametrize("kind", ["late", "completion"])
@pytest.mark.parametrize("change", ["workspace", "archive", "body", "unchanged"])
def test_retry_and_snapshot_keep_each_source_guard(wiki_home, kind, change):
    h = wiki_home
    t = start(h)
    old = user(t, "EARLY")
    store = h.session(messages=old)
    h.handler = lambda *_: {"wrong": []}
    take(h)
    h.now += 86400
    take(h, manual=True)
    h.handler = lambda *_: {"claims": []}
    t = h.now - 4200
    more = user(t, "NEWER")
    if kind == "late":
        more[1] = msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")])
    h.session(messages=more, append=True)
    assert "NEWER" in take(h)
    if kind == "completion":
        held = completion(t + 2)
        h.session(messages=held, append=True)
        assert not take(h)
        more += held
    h.command("model", "digest", "local::other")
    assert h.rows("SELECT id FROM wiki_digests WHERE status='digest_retry'")
    fresh = user(t + 12, "CONTINUE")
    if kind == "late":
        fresh = [msg("tool", "REPORT_ONLY", t + 8, tool_call_id="run"), msg("assistant", "CONFIRM_ONLY", t + 9), *fresh]
    store.save({"messages": old + more + fresh}, append_from=len(old + more), snapshot=True)
    if change != "unchanged":
        change_source(h, change)
    h.archive_messages("desktop", fresh, ws="/new/project" if change == "workspace" else "/synthetic/project")
    h.writer = h.new_writer()
    result = take(h, manual=True)
    assert "CONTINUE" in result and "NEWER" not in result
    assert result.count("REPORT_ONLY") == result.count("CONFIRM_ONLY") == int(change == "unchanged")
    assert ("EARLY" in result) == (change == "unchanged")
    assert not h.rows("SELECT id FROM wiki_digests WHERE status='digest_retry'")
    assert not take(h, manual=True)


@pytest.mark.parametrize("kind", ["completion", "pending", "late"])
@pytest.mark.parametrize("withdrawn", [False, True])
def test_rename_rebinds_only_an_unchanged_owners_late_evidence(wiki_home, monkeypatch, kind, withdrawn):
    import sqlite3

    from agent.cli import sessions

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    t = start(h)
    opening = user(t, "ORIGINAL_OPENING")
    if kind == "late":
        opening[1] = msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "c1")])
    h.session(messages=opening)
    assert "ORIGINAL_OPENING" in take(h)
    if kind == "pending":
        h.session(messages=completion(t + 4), append=True)
        assert not take(h)
    if withdrawn:
        with closing(sqlite3.connect(h.archive)) as db, db:
            db.execute("UPDATE messages SET content='withdrawn' WHERE id=1")
    sessions.rename_session("desktop", "renamed")
    h.writer = h.new_writer()
    if kind == "late":
        h.session("renamed", [msg("tool", "REPORT_ONLY", t + 6, tool_call_id="c1"),
                              msg("assistant", "CONFIRM_ONLY", t + 7)], append=True)
    elif kind == "completion":
        h.session("renamed", completion(t + 6), append=True)
    h.session("renamed", user(t + 20, "CURRENT_OWNER"), append=True)
    sent = take(h, manual=True)
    assert "CURRENT_OWNER" in sent and "ORIGINAL_OPENING" not in sent
    assert sent.count("REPORT_ONLY") == sent.count("CONFIRM_ONLY") == int(not withdrawn)
    assert not take(h, manual=True)
