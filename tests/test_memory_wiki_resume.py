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
