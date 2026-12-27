import json
import os

import pytest

from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import fail_part_two, part_numbers, two_parts, wiki_home as wiki_home


@pytest.mark.parametrize("brief_busy", [False, True])
def test_busy_finishes_only_the_current_session_atomically(wiki_home, brief_busy):
    h = wiki_home
    two_parts(h)
    h.session("later-session")
    h.on()

    def busy(req, packet):
        assert not h.rows("SELECT id FROM wiki_digests")
        h.writer.tick(busy=True)
        if brief_busy:
            h.writer.tick(busy=False)
        return h.answer(req, packet)

    h.handler = busy
    h.run()
    assert part_numbers(h) == [1, 2]
    assert (
        h.rows("SELECT session_key,status FROM wiki_digests") == [{"session_key": "desktop", "status": "pending"}] * 2
    )
    assert h.writer.pause == "busy" and not h.writer.storage.history()
    h.writer.busy = False
    h.handler = h.answer
    h.run(manual=True)
    assert part_numbers(h) == [1, 2, 1] and "later-session" in h.sent[2][1]


def test_skip_only_the_credential_block_in_a_multiblock_session(wiki_home):
    h = wiki_home
    two_parts(h, "fixture-key-value ")
    h.on()
    h.run()
    assert part_numbers(h) == [2]
    assert [r["status"] for r in h.rows("SELECT status FROM wiki_digests ORDER BY id")] == [
        "skipped_credential",
        "merged",
    ]
    assert "fixture-key-value" not in str([text for _, text, _ in h.sent])
    h.run(manual=True)
    assert part_numbers(h) == [2]


def test_quota_reserved_for_whole_session_before_part_one(wiki_home, monkeypatch):
    h = wiki_home
    two_parts(h)
    h.on()
    monkeypatch.setitem(LIMIT, "digest", 1)
    h.run()
    assert not h.sent and not h.rows("SELECT * FROM wiki_digests")
    assert h.writer.pause == "digest_daily_limit" and h.writer.storage.summary(local_day(h.now))["budget"] == {}


@pytest.mark.parametrize("fault,attempts", [("network", 1), ("503", 3), ("429", 1)])
def test_paid_parts_survive_restart_but_stay_out_of_digests_and_merge(wiki_home, monkeypatch, fault, attempts):
    h = wiki_home
    two_parts(h)
    h.on()
    if fault == "429":
        monkeypatch.setitem(LIMIT, "digest", 2)
    fail_part_two(h, fault)
    h.run()
    assert part_numbers(h) == [1] + [2] * attempts
    assert (
        not h.writer.storage.pending() and not h.writer.storage.history() and not h.rows("SELECT * FROM wiki_digests")
    )
    assert h.writer.storage.summary(local_day(h.now))["budget"]["digest"]["requests"] == 1 + attempts
    stage = json.loads(h.rows("SELECT staged FROM wiki_session_work")[0]["staged"])
    assert list(stage["parts"]) == ["0"] and "fixture-key-value" not in str(stage)
    h.writer = h.new_writer()
    h.handler = h.answer
    h.now += 86401 if fault == "429" else 601
    h.run(manual=True)
    assert part_numbers(h) == [1] + [2] * (attempts + 1)
    assert h.rows("SELECT status FROM wiki_digests") == [{"status": "merged"}] * 2
    assert h.rows("SELECT staged FROM wiki_session_work") == [{"staged": ""}]
    assert len(h.notices) == 1


@pytest.mark.parametrize("change", ["signature", "prefix_hash", "base_hash", "model", "grant", "off_on", "expired"])
def test_staged_parts_discarded_when_reuse_contract_changes(wiki_home, monkeypatch, change):
    h = wiki_home
    store = two_parts(h)
    h.on()
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2]
    h.now += 601
    h.writer = h.new_writer()
    if change == "signature":
        stat = store.jsonl_path.stat()
        os.utime(store.jsonl_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
    elif change in ("prefix_hash", "base_hash"):
        # Same file signature, wrong saved prefix proof. A matching timestamp alone must not buy reuse.
        with h.memory.record_store.core_transaction() as db:
            row = db.execute("SELECT staged FROM wiki_session_work").fetchone()
            stage = json.loads(row[0])
            if change == "prefix_hash":
                stage["prefix"][-1][1] = "0" * 64
            else:
                stage["base_hash"] = "0" * 64
            db.execute("UPDATE wiki_session_work SET staged=?", (json.dumps(stage),))
    elif change == "model":
        h.command("model", "digest", "local::other")
    elif change == "grant":
        route = h.prefs.selection(h.prefs.settings(), "digest")
        h.command("allow", "digest", route.destination.identifier)
    elif change == "off_on":
        h.command("off")
        h.command("on")
    else:
        h.now += 7 * 86400
    h.handler = h.answer
    h.run(manual=True)
    assert part_numbers(h) == [1, 2, 1, 2] and len(h.rows("SELECT * FROM wiki_digests")) == 2


@pytest.mark.parametrize("stop", ["off", "revoke", "model"])
def test_explicit_stop_drops_completed_staging_without_publishing(wiki_home, stop):
    h = wiki_home
    two_parts(h)
    h.on()

    def halt(req, packet):
        if "Part 2 of" in packet["messages"][-1]["content"]:
            assert h.rows("SELECT staged FROM wiki_session_work")[0]["staged"]
            if stop == "off":
                h.command("off")
            elif stop == "revoke":
                h.command("revoke", "digest")
            else:
                h.command("model", "digest", "local::other")
        return h.answer(req, packet)

    h.handler = halt
    h.run()
    assert part_numbers(h) == [1, 2]
    assert not h.rows("SELECT * FROM wiki_digests") and not h.rows("SELECT * FROM wiki_session_work WHERE staged!=''")


def test_invalid_output_twice_in_two_admitted_runs_skips_one_block(wiki_home):
    h = wiki_home
    two_parts(h)
    h.on()
    fail_part_two(h, "invalid")
    h.run()
    assert part_numbers(h) == [1, 2, 2] and not h.rows("SELECT id FROM wiki_digests")
    assert "暂停会话 1" in h.command("status")
    h.writer = h.new_writer()
    h.now += 86401
    h.run(manual=True)
    assert part_numbers(h) == [1, 2, 2, 2, 2]
    assert [r["status"] for r in h.rows("SELECT status FROM wiki_digests ORDER BY id")] == ["merged", "skipped_invalid"]
    assert len(h.writer.storage.history()) == 1 and "暂停会话 0" in h.command("status")
    count = len(h.sent)
    h.run(manual=True)
    assert len(h.sent) == count


def test_undated_citation_drops_only_its_claim(wiki_home, monkeypatch):
    h = wiki_home
    h.session()
    h.on()
    read = h.writer.source.read

    def no_date(*args, **kwargs):
        batch = read(*args, **kwargs)
        if batch:
            batch.session.clean.evidence["u1"].ts = None
        return batch

    monkeypatch.setattr(h.writer.source, "read", no_date)

    def claims(req, packet):
        if packet["messages"][-1]["content"].startswith("Session:"):
            return {
                "claims": [{"kind": "finding", "subject": "Dates", "text": key, "cites": [key]} for key in ("u1", "a2")]
            }
        return h.answer(req, packet)

    h.handler = claims
    h.run()
    assert len(h.sent) == 2
    saved = json.loads(h.rows("SELECT claims FROM wiki_digests")[0]["claims"])
    assert [c["text"] for c in saved] == ["a2"]
    h.run(manual=True)
    assert len(h.sent) == 2


@pytest.mark.parametrize("change", [
    "rename", "title", "legacy", "withdrawn", "signature", "revoke",
    "custom_to_custom", "custom_to_automatic", "automatic_to_custom",
])
def test_partial_digest_after_rename_rechecks_the_paid_parts(wiki_home, monkeypatch, change):
    import sqlite3
    from contextlib import closing

    from agent.cli import sessions

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    two_parts(h)
    if change in {"title", "automatic_to_custom"}:
        with closing(sqlite3.connect(h.archive)) as db, db:
            db.execute("UPDATE sessions SET title=source_session_key")
    h.on()
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2]
    if change == "withdrawn":
        with closing(sqlite3.connect(h.archive)) as db, db:
            db.execute("UPDATE messages SET content='withdrawn' WHERE id=1")
    if change == "legacy":
        with h.memory.record_store.core_transaction() as db:
            db.execute("UPDATE wiki_session_work SET staged=json_remove(staged,'$.users')")
    sessions.rename_session("desktop", "intermediate")
    sessions.rename_session("intermediate", "renamed")
    if change in {"custom_to_custom", "custom_to_automatic", "automatic_to_custom"}:
        with closing(sqlite3.connect(h.archive)) as db, db:
            title = "renamed" if change == "custom_to_automatic" else "New title"
            db.execute("UPDATE sessions SET title=? WHERE source_session_key='renamed'", (title,))
    if change == "signature":
        path = sessions.session_path("renamed").with_suffix(".jsonl")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
    if change == "revoke":
        h.command("revoke", "digest")
    h.now += 601
    h.writer = h.new_writer()
    h.handler = h.answer
    h.run(manual=True)
    if change == "revoke":
        assert part_numbers(h) == [1, 2] and not h.rows("SELECT * FROM wiki_digests")
    elif change in {"custom_to_custom", "custom_to_automatic", "automatic_to_custom"}:
        assert part_numbers(h) == [1, 2, 1, 2]
    elif change in {"withdrawn", "signature"}:
        assert part_numbers(h)[2] == 1
    else:
        assert part_numbers(h) == [1, 2, 2]
        assert h.rows("SELECT session_key,status FROM wiki_digests") == [{"session_key": "renamed", "status": "merged"}] * 2
        assert all(c["session"] == "renamed" for r in h.rows("SELECT claims FROM wiki_digests")
                   for c in json.loads(r["claims"]))


@pytest.mark.parametrize("order", ["append_first", "rename_first", "ordinary_append"])
@pytest.mark.parametrize("title", ["stem", "fixed", "edited"])
def test_paid_part_survives_appending_to_a_renamed_journal(wiki_home, monkeypatch, order, title):
    from contextlib import closing

    from agent.cli import sessions
    from agent.runtime.session_recall import SessionRecall
    from wiki_p2_support import msg

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)

    def save_title(key, custom):
        # The CLI uses the current stem on every write. A fixed custom title
        # remains distinct from the harness's generated "Synthetic {key}".
        with closing(SessionRecall(h.archive)) as recall:
            recall.get_or_create_session(key, title=key if title == "stem" else custom)

    two_parts(h)
    save_title("desktop", "Synthetic desktop")
    h.on()
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2]
    if order == "rename_first":
        sessions.rename_session("desktop", "renamed")
    key = "renamed" if order == "rename_first" else "desktop"
    h.session(key, [msg("user", "new input", h.now - 90), msg("assistant", "new reply", h.now - 80)], append=True)
    save_title(key, "Synthetic renamed" if title == "edited" else "Synthetic desktop")
    if order == "append_first":
        sessions.rename_session("desktop", "renamed")
    h.writer = h.new_writer()
    h.handler = h.answer
    for _ in range(2):
        h.now += 601
        h.run(manual=True)
    retry = [text for _, text, _ in h.sent[2:] if text.startswith("Session:")]
    if title == "edited":
        assert sum("owner 0" in text for text in retry) == 1
    else:
        assert not any("owner 0" in text for text in retry)
    assert sum("new input" in text for text in retry) == 1
    assert sum("owner 8 " in text for text in retry) == 1


@pytest.mark.parametrize("variant", ["custom_title", "automatic_title", "different_hash", "unknown_owner", "revoked"])
def test_legacy_paid_identity_includes_tool_and_delivery_refs(wiki_home, monkeypatch, variant):
    from contextlib import closing
    import sqlite3

    from agent.cli import sessions
    from test_memory_wiki_continuity import completion, user
    from wiki_p2_support import call, msg

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    t = h.now - 4000
    messages = [
        msg("user", "first owner", t),
        msg("assistant", "", t + 1, tool_calls=[call("read_file", {"path": "notes"}, "notes")]),
        msg("tool", "observed tool result", t + 2, tool_call_id="notes"),
        msg("assistant", "answered", t + 3),
        *completion(t + 5), *user(t + 8, "next owner"),
    ]
    for i in range(9):
        messages.extend([msg("user", str(i) + " more " + "x" * 5000, t + 10 + 2 * i),
                         msg("assistant", "ok", t + 11 + 2 * i)])
    h.session(messages=messages)
    with closing(sqlite3.connect(h.archive)) as db, db:
        # The backend archives a delivered notice as system input. A legacy
        # stage cannot prove which rows it used if an extra user row appears.
        if variant != "unknown_owner":
            notice = next(m for m in messages if m.get("provenance") == "background_completion")
            assert db.execute("UPDATE messages SET role='system' WHERE role='user' AND content=?",
                              (notice["content"],)).rowcount == 1
        if variant == "automatic_title":
            db.execute("UPDATE sessions SET title=source_session_key")
    h.on()
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2]
    assert "observed tool result" in h.sent[0][1] and "REPORT_ONLY" in h.sent[0][1]
    with h.memory.record_store.core_transaction() as db:
        db.execute("UPDATE wiki_session_work SET staged=json_remove(staged,'$.users','$.rename_identity')")
        if variant == "different_hash":
            db.execute("UPDATE wiki_session_work SET staged=json_set(staged,'$.identity',?)", ("0" * 64,))
    sessions.rename_session("desktop", "other")
    sessions.rename_session("other", "final")
    if variant == "revoked":
        h.command("revoke", "digest")
    h.writer = h.new_writer()
    h.handler = h.answer
    h.now += 601
    h.run(manual=True)
    if variant == "revoked":
        assert part_numbers(h) == [1, 2] and not h.rows("SELECT * FROM wiki_digests")
    elif variant in {"different_hash", "unknown_owner"}:
        assert part_numbers(h) == [1, 2, 1, 2]
    else:
        assert part_numbers(h) == [1, 2, 2]
        assert "first owner" not in h.sent[2][1]
