"""Input coverage is measured before merge, not inferred from a page or a journal offset."""

from contextlib import closing
import json
import sqlite3

import httpx
import pytest

from agent.runtime.wiki.common import local_day
from agent.runtime.background_completion import wake_prompt
from wiki_p2_support import call, fail_part_two, msg, part_numbers, two_parts, wiki_home as wiki_home


def coverage(h, label):
    return next(line for line in h.command("status").splitlines() if line.startswith("Wiki 输入覆盖 · " + label))


@pytest.mark.parametrize(
    ("key", "label"),
    [
        ("personal", "个人"),
        ("desktop", "工作"),
        ("channel_weixin_private_demo", "微信"),
    ],
)
def test_distinct_input_receipts_cover_empty_answers_and_clipping(wiki_home, key, label):
    h = wiki_home
    h.on()
    t = h.now - 2500
    h.session(key, [msg("user", "PRIVATE_FIXTURE_MESSAGE", t), msg("assistant", "answer", t + 1)])
    h.run()
    h.session(key, [msg("user", "乙" * 7000, t + 2), msg("assistant", "answer 2", t + 3)], append=True)
    h.handler = lambda *_: {"claims": []}
    h.run()
    h.writer = h.new_writer()
    line = coverage(h, label)
    assert "2/2" in line and "已引用 1" in line and "送达未引用 1" in line and "截断 1" in line
    assert "PRIVATE_FIXTURE_MESSAGE" not in line
    rows = h.rows("SELECT * FROM wiki_input_receipts")
    assert len(rows) == 2 and "PRIVATE_FIXTURE_MESSAGE" not in str(rows)
    assert "乙" not in str(rows)
    h.run(manual=True)
    assert coverage(h, label) == line


def test_source_gaps_are_not_citations_and_roll_back_with_invalid_reply(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.archive_messages("desktop", [msg("user", "intent-not-in-the-journal", h.now - 1900)])
    h.handler = lambda *_: httpx.Response(503)
    h.run()
    assert not h.rows("SELECT * FROM wiki_digests")
    assert "无法判断 2" in coverage(h, "工作")
    h.handler = h.answer
    h.now += 3600
    h.run(manual=True)
    line = coverage(h, "工作")
    assert "1/2" in line and "已引用 1" in line and "未送达 1" in line
    assert "intent-not-in-the-journal" not in line


def test_recent_uncommitted_owner_is_pending_and_old_inputs_age_out(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.archive_messages("desktop", [msg("user", "writing in progress", h.now - 10)])
    h.run()
    line = coverage(h, "工作")
    assert "1/1" in line and "未到期 1" in line and "未送达 0" in line
    h.now += 8 * 86400
    h.session(messages=[msg("user", "another week", h.now - 2400)], append=True)
    h.run(manual=True)
    assert "1/1" in coverage(h, "工作")
    assert len(h.rows("SELECT * FROM wiki_input_receipts")) == 1


def test_legacy_staged_parts_keep_their_claims_without_claiming_new_archive_proof(wiki_home):
    h = wiki_home
    h.on()
    two_parts(h)
    fail_part_two(h, "network")
    h.run()
    with h.memory.record_store.core_transaction() as db:
        db.execute("UPDATE wiki_session_work SET staged=json_remove(staged,'$.evidence')")
    h.handler = h.answer
    h.now += 4000
    h.run(manual=True)
    assert part_numbers(h) == [1, 2, 2]
    assert all(json.loads(r["claims"]) for r in h.rows("SELECT claims FROM wiki_digests"))
    ids = len([line for line in h.sent[0][1].splitlines() if line.startswith("[u")])
    assert 0 < ids < 9
    line = coverage(h, "工作")
    assert f"{9 - ids}/9" in line and f"无法判断 {ids}" in line


def test_retry_only_upgrades_unknowns_without_double_counting(wiki_home):
    h = wiki_home
    h.on()
    two_parts(h)
    fail_part_two(h, "invalid")
    h.run()
    h.now += 86401
    h.run(manual=True)
    line = coverage(h, "工作")
    assert "无法判断 0" not in line and "未送达 0" in line and "/9" in line
    h.command("model", "digest", "local::other")
    h.handler = h.answer
    h.run(manual=True)
    line = coverage(h, "工作")
    assert "9/9" in line and "已引用 9" in line and "无法判断 0" in line
    assert len(h.rows("SELECT * FROM wiki_input_receipts")) == 9


def test_new_archive_with_same_ids_cannot_inherit_input_receipts(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.run()
    assert "1/1" in coverage(h, "工作")
    with closing(sqlite3.connect(h.archive)) as db, db:
        db.execute("UPDATE recall_meta SET value=? WHERE key='archive_id'", ("b" * 32,))
    assert "0/1" in coverage(h, "工作") and "无法判断 1" in coverage(h, "工作")


def test_coverage_excludes_non_sources_and_does_not_guess_from_old_cursors(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.session("channel_demo_group_a")
    h.session("scheduled_job_2")
    h.archive_messages("import_only", [msg("user", "imported", h.now - 2400)])
    h.run()
    assert "1/1" in coverage(h, "工作") and "排除 3" in h.command()
    with h.memory.record_store.core_transaction() as db:
        db.execute("DELETE FROM wiki_input_receipts")
    assert "无法判断 1" in coverage(h, "工作")
    assert "0/1" in coverage(h, "工作")
    assert "archive:1" in json.dumps(h.rows("SELECT claims FROM wiki_digests"))
    h.command("off")
    assert "Wiki 输入覆盖" not in h.command()


def test_rejected_input_does_not_count_as_a_successful_empty_digest(wiki_home):
    h = wiki_home
    h.on()
    h.session(messages=[msg("user", "fixture-key-value", h.now - 2500)])
    h.run()
    assert not h.sent
    line = coverage(h, "工作")
    assert "0/1" in line and "未送达 1" in line
    assert "fixture-key-value" not in line


def change_source(h, change):
    with closing(sqlite3.connect(h.archive)) as db, db:
        if change == "archive":
            db.execute("UPDATE recall_meta SET value=? WHERE key='archive_id'", ("8" * 32,))
        elif change == "body":
            db.execute("UPDATE messages SET content='changed' WHERE role='user'")
        else:
            db.execute("UPDATE sessions SET workspace_key='/new/project',workspace_root='/new/project'")


@pytest.mark.parametrize("change", ["archive", "workspace", "body"])
@pytest.mark.parametrize("when", ["before", "in_flight"])
def test_source_must_match_at_dispatch_and_publication(wiki_home, monkeypatch, when, change):
    h = wiki_home
    h.on()
    h.session()
    if when == "before":
        reserve = h.writer.storage.reserve

        def switch_after_reserving(*args, **kwargs):
            result = reserve(*args, **kwargs)
            change_source(h, change)
            return result

        monkeypatch.setattr(h.writer.storage, "reserve", switch_after_reserving)
    else:

        def switch_in_flight(*args):
            change_source(h, change)
            return h.answer(*args)

        h.handler = switch_in_flight
    h.run()
    assert len(h.sent) == int(when == "in_flight")
    budget = h.writer.storage.summary(local_day(h.now))["budget"]["digest"]
    assert budget["requests"] == len(h.sent)
    assert not h.rows("SELECT * FROM wiki_digests")
    assert not h.rows("SELECT * FROM wiki_input_receipts")


@pytest.mark.parametrize("replace_archive", [False, True])
def test_staged_input_is_bound_to_its_archive_and_counted_once(wiki_home, replace_archive):
    h = wiki_home
    h.on()
    two_parts(h)
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2]
    assert not h.rows("SELECT * FROM wiki_input_receipts")
    if replace_archive:
        change_source(h, "archive")
    h.handler = h.answer
    h.now += 4000
    h.run(manual=True)
    assert part_numbers(h) == ([1, 2, 1, 2] if replace_archive else [1, 2, 2])
    assert "9/9" in coverage(h, "工作")
    assert len(h.rows("SELECT * FROM wiki_input_receipts")) == 9


def test_scheduled_and_delivery_rows_do_not_inflate_user_coverage(wiki_home):
    h = wiki_home
    h.on()
    t = h.now - 2400
    h.session(
        messages=[
            msg("user", "real request", t),
            msg("assistant", "real response", t + 1),
            msg("user", "scheduled job", t + 2, metadata={"source": "scheduled_job"}),
            msg("user", "notification", t + 3, provenance="background_completion"),
            msg("assistant", "notification reply", t + 4),
        ]
    )
    h.run()
    line = coverage(h, "工作")
    assert "1/1" in line and "排除 2" in line and "未送达 0" in line


@pytest.mark.parametrize("mode", ["continued", "changed_call", "other_archive", "changed_prefix", "changed_project"])
def test_open_tool_result_after_snapshot_needs_the_same_opening_and_prefix(wiki_home, mode):
    h = wiki_home
    h.on()
    t = h.now - 3200
    first = [
        msg("user", "REQUEST_A", t),
        msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]),
    ]
    store = h.session(messages=first)
    h.handler = lambda *_: {"claims": []}
    h.run()
    assert len(h.sent) == 1
    h.sent.clear()
    late = [msg("tool", "TOOL_RESULT_A", t + 2, tool_call_id="run"), msg("assistant", "DONE_A", t + 3)]
    if mode == "changed_call":
        first[1]["tool_calls"] = [call("read_file", {"path": ".env"}, "run")]
    if mode == "changed_prefix":
        raw = store.jsonl_path.read_bytes()
        store.jsonl_path.write_bytes(raw.replace(b"REQUEST_A", b"REQUEST_Z"))
    store.save({"messages": first + late}, append_from=2, snapshot=True)
    h.archive_messages("desktop", late)
    if mode in {"other_archive", "changed_project"}:
        change_source(h, "archive" if mode == "other_archive" else "workspace")
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    h.run()
    text = "".join(row[1] for row in h.sent)
    assert ("TOOL_RESULT_A" in text) == (mode == "continued")
    assert ("DONE_A" in text) == (mode == "continued")
    assert "REQUEST_A" not in text
    h.sent.clear()
    h.run()
    assert not h.sent


@pytest.mark.parametrize("change", ["unchanged", "workspace", "archive", "body"])
@pytest.mark.parametrize("kind", ["late", "completion"])
def test_requeued_delayed_evidence_cannot_outlive_its_authority(wiki_home, kind, change):
    h = wiki_home
    h.on()
    t = h.now - 3500
    first = [msg("user", "original", t)]
    if kind == "late":
        first.append(msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]))
    else:
        first.append(msg("assistant", "running", t + 1))
    h.session(messages=first)
    h.handler = lambda *_: {"claims": []}
    h.run()
    if kind == "late":
        h.session(
            messages=[msg("tool", "DELAYED_EVIDENCE", t + 2, tool_call_id="run"), msg("assistant", "done", t + 3)],
            append=True,
        )
    else:
        h.session(
            messages=[
                msg("user", wake_prompt(["DELAYED_EVIDENCE"]), t + 2, provenance="background_completion"),
                msg("assistant", "done", t + 3),
            ],
            append=True,
        )
        h.run()
        h.session(messages=[msg("user", "next", t + 4)], append=True)
    h.handler = lambda *_: {"invalid": []}
    h.run()
    h.now += 86401
    h.run(manual=True)
    assert h.rows("SELECT id FROM wiki_digests WHERE status='skipped_invalid'")
    assert any("DELAYED_EVIDENCE" in s for _, s, _ in h.sent)
    h.sent.clear()
    if change != "unchanged":
        change_source(h, change)
    h.command("model", "digest", "local::other")
    h.writer = h.new_writer()
    h.handler = lambda *_: {"claims": []}
    h.run(manual=True)
    text = "".join(s for _, s, _ in h.sent)
    assert ("DELAYED_EVIDENCE" in text) == (change == "unchanged")
    if change != "unchanged":
        assert h.rows("SELECT id FROM wiki_digests WHERE status='source_changed'")
    h.sent.clear()
    h.session(messages=[msg("user", "CURRENT_USER", h.now - 2000)], append=True)
    h.run(manual=True)
    sent = "".join(s for _, s, _ in h.sent)
    assert "CURRENT_USER" in sent and "DELAYED_EVIDENCE" not in sent
