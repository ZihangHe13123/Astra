"""Grade, date and origin always travel together, including when older claims are reused."""

from datetime import datetime
from itertools import permutations
import json

import pytest

from agent.runtime.wiki.clean import CleanSession, Evidence, Part
from agent.runtime.wiki.common import compact, local_day
from agent.runtime.wiki.evidence import EvidenceRef, select_evidence
from agent.runtime.wiki.input_coverage import SENT
from agent.runtime.wiki.pages import digest, stage1_stats
from agent.runtime.wiki.session import Session
from test_memory_wiki_recovery import seed
from wiki_p2_support import msg, page, update, wiki_home as wiki_home


def _claim(text, *cites):
    return {"kind": "decision", "subject": "Export", "text": text, "cites": list(cites)}


def _digest(refs, rows):
    clean = CleanSession([], {ref.short: ref for ref in refs}, {}, {})
    session = Session("desktop", "Export", "", "", "", "desktop", "", {}, clean)
    stats = stage1_stats()
    return digest(session, Part("synthetic", set(clean.evidence)), rows, {}, stats), stats


def test_csv_restatement_does_not_postdate_the_json_lines_decision():
    refs = [
        Evidence("u1", "verified", datetime(2026, 12, 11, 12).timestamp(), "archive:1", "CSV"),
        Evidence("u2", "verified", datetime(2026, 12, 15, 12).timestamp(), "archive:2", "JSON Lines"),
        Evidence("a3", "assistant", datetime(2026, 12, 20, 12).timestamp(), "archive:3", "CSV"),
    ]
    claims, stats = _digest(refs, [_claim("CSV", "a3", "u1"), _claim("JSON Lines", "u2")])
    assert [(c.text, c.grade, c.date) for c in claims] == [
        ("CSV", "verified", "2026-12-11"), ("JSON Lines", "verified", "2026-12-15")
    ]
    assert claims[0].refs == [refs[2], refs[0]]
    assert stats["cites_kept"] == {"a": 1, "u": 2}


def test_digest_keeps_undated_secondary_refs_but_never_borrows_a_lower_grade_date():
    refs = [
        Evidence("u1", "verified", None, "archive:1", "owner date unavailable"),
        Evidence("a2", "assistant", datetime(2026, 12, 20, 12).timestamp(), "archive:2", "later reply"),
        Evidence("t3.1", "verified", datetime(2026, 12, 12, 12).timestamp(), "tool:desktop:local", "tool"),
    ]
    claims, stats = _digest(refs, [_claim("undated", "u1", "a2"), _claim("dated", "u1", "a2", "t3.1")])
    assert [(c.text, c.grade, c.date) for c in claims] == [("dated", "verified", "2026-12-12")]
    assert claims[0].refs == refs and stats["dropped"] == {"undated": 1}


def _pending(h):
    earlier, later = h.now - 3 * 86400, h.now - 3600
    h.session(messages=[msg("user", "Use CSV", earlier), msg("assistant", "Uses CSV", later)])
    h.on()
    h.writer.last_busy = h.now
    h.handler = lambda *_: {"claims": [_claim("CSV", "a2", "u1")]}
    h.run()
    assert len(h.writer.storage.pending()) == 1
    h.sent.clear()
    h.handler = h.answer
    return local_day(earlier), local_day(later)


def _save_legacy(h, raw):
    wire = compact([raw])
    with h.memory.record_store.core_transaction() as db:
        db.execute("UPDATE wiki_digests SET claims=? WHERE id=1", (wire,))
    return wire


def test_published_claim_and_digest_day_use_the_same_source(wiki_home):
    h = wiki_home
    earlier, later = _pending(h)
    (row,) = h.writer.storage.pending()
    (raw,) = json.loads(row["claims"])
    assert (raw["grade"], raw["date"], row["day"]) == ("verified", earlier, earlier)
    assert [(ref["ref"], local_day(ref["ts"])) for ref in raw["refs"]] == [
        ("archive:2", later), ("archive:1", earlier),
    ]
    h.run(manual=True)
    assert f"c1 | {earlier} | verified |" in h.sent[0][1]


@pytest.mark.parametrize("missing", [False, True])
def test_legacy_digest_recomputed_in_merge_and_sources_without_rewriting_history(wiki_home, missing):
    h = wiki_home
    earlier, later = _pending(h)
    (row,) = h.writer.storage.pending()
    (raw,) = json.loads(row["claims"])
    raw.update(date=later, grade="assistant")
    if missing:
        raw["refs"][1]["ts"] = None
    wire = _save_legacy(h, raw)
    before = h.rows("SELECT * FROM wiki_digests")
    snapshot = h.writer.storage.snapshot(h.writer.storage.pending())
    assert h.rows("SELECT * FROM wiki_digests") == before
    (claim,) = snapshot.new
    assert (claim.grade, claim.date) == ("verified", "" if missing else earlier)
    assert claim.wire()["refs"] == raw["refs"]

    h.run(manual=True)
    (request,) = h.sent
    assert f"c1 | {'unknown' if missing else earlier} | verified |" in request[1]
    (first,) = h.writer.storage.pages()
    label = "日期未知" if missing else earlier[5:]
    assert f"[1] {label}「Synthetic desktop」· 已核实" in first.content
    assert [(r["ref"], r["grade"], r["date"]) for r in first.metadata["citations"]] == [
        ("archive:2", "assistant", later), ("archive:1", "verified", "" if missing else earlier),
    ]
    shown = h.command("show", "p1")
    assert f"{'日期未知' if missing else earlier} · verified · archive:1" in shown
    assert f"{later} · assistant · archive:2" in shown

    # The next normal update also needs to resolve claims already on the page.
    h.session("next")

    def retain_history(req, packet):
        if packet["messages"][-1]["content"].startswith("Session:"):
            return h.answer(req, packet)
        operation = update("p1", 1, "c41", "new")
        operation["history"] = [{"text": "CSV", "date": earlier, "cites": ["c1"]}]
        return {"operations": [operation]}

    h.handler = retain_history
    h.run(manual=True)
    (second,) = h.writer.storage.pages()
    assert second.supersedes_id == first.record_id and f"[2] {label}「Synthetic desktop」· 已核实" in second.content
    assert h.rows("SELECT claims FROM wiki_digests WHERE id=1") == [{"claims": wire}]


def _forget_owner(h):
    repo = h.memory.record_store
    record = repo.add(kind="observation", content="old decision", source_message_id="archive:1")
    assert repo.forget(record.record_id)


@pytest.mark.parametrize("change", ["forgotten", "missing", "invalid", "assistant_as_owner"])
def test_unavailable_sources_cannot_recertify_a_pending_claim(wiki_home, change):
    h = wiki_home
    _pending(h)
    (row,) = h.writer.storage.pending()
    (raw,) = json.loads(row["claims"])
    if change == "forgotten":
        _forget_owner(h)
    elif change == "missing":
        raw.pop("refs")
    elif change == "invalid":
        raw["refs"][1]["ref"] = "archive:invalid"
    else:
        raw["refs"][0]["grade"] = "verified"
    wire = _save_legacy(h, raw)
    h.run(manual=True)
    assert not h.sent and not h.writer.storage.pages()
    assert h.rows("SELECT claims FROM wiki_digests") == [{"claims": wire}]
    assert h.writer.storage.summary(local_day(h.now))["last_error"] == {}


@pytest.mark.parametrize("stage", ["digest", "merge"])
def test_source_forgotten_during_request_cannot_be_published(wiki_home, stage):
    h = wiki_home
    h.session()
    h.on()

    def forget_before_reply(req, packet):
        is_digest = packet["messages"][-1]["content"].startswith("Session:")
        if is_digest == (stage == "digest"):
            _forget_owner(h)
        return h.answer(req, packet) if is_digest else {"operations": [page("c1")]}

    h.handler = forget_before_reply
    h.run()
    assert not h.writer.storage.pages() and not h.rows("SELECT * FROM wiki_citations")
    if stage == "digest":
        assert len(h.sent) == 1 and h.rows("SELECT claims FROM wiki_digests") == [{"claims": "[]"}]
        assert h.rows("SELECT outcome FROM wiki_input_receipts") == [{"outcome": SENT}]
    else:
        assert len(h.sent) == 2 and h.writer.storage.history()[0]["operations"][0]["cause"] == "forgotten"


@pytest.mark.parametrize("missing", [False, True])
def test_recovery_uses_reference_time_or_skips_undated_evidence(wiki_home, missing):
    h = wiki_home
    seed(h)
    with h.memory.record_store.core_transaction() as db:
        (raw,) = json.loads(db.execute("SELECT claims FROM wiki_digests WHERE id=2").fetchone()[0])
        original_day = local_day(raw["refs"][0]["ts"])
        raw["date"] = local_day(h.now + 86400)
        if missing:
            raw["refs"][0]["ts"] = None
        db.execute("UPDATE wiki_digests SET claims=? WHERE id=2", (compact([raw]),))
    before = h.rows("SELECT * FROM wiki_digests")
    if missing:
        assert "source_missing 1" in h.command("recover", "--dry-run")
        h.command("recover")
        assert not h.sent and not h.rows("SELECT * FROM wiki_recovery_runs")
    else:
        h.command("recover")
        h.run()
        assert json.loads(h.sent[0][1])["claims"][0]["date"] == original_day
        (record,) = h.writer.storage.pages()
        assert record.metadata["page"]["history"][0]["date"] == original_day
    assert h.rows("SELECT * FROM wiki_digests") == before


@pytest.mark.parametrize("change", ["withdrawn", "forgotten", "broken_ref", "wrong_workspace"])
def test_page_with_unavailable_evidence_is_untouched_during_a_separate_merge(wiki_home, change):
    h = wiki_home
    h.on()
    h.session()
    h.handler = lambda req, packet: (
        h.answer(req, packet) if packet["messages"][-1]["content"].startswith("Session:")
        else {"operations": [page("c1", project="project")]}
    )
    h.run()
    (prior,) = h.writer.storage.pages()
    if change == "forgotten":
        _forget_owner(h)
    else:
        with h.memory.record_store.core_transaction() as db:
            if change == "withdrawn":
                db.execute("UPDATE wiki_digests SET status='undone'")
            elif change == "broken_ref":
                db.execute("UPDATE wiki_digests SET claims=json_remove(claims,'$[0].refs')")
            else:
                db.execute("UPDATE wiki_digests SET claims=json_set(claims,'$[0].workspace','another-project')")
    h.session("second")
    h.handler = h.answer
    h.sent.clear()
    h.run(manual=True)
    assert len(h.sent) == 2 and "p1 | version" not in h.sent[-1][1]
    assert prior in h.writer.storage.pages() and len(h.writer.storage.pages()) == 2


def test_pending_digest_cannot_select_another_digest_by_claim_id(wiki_home):
    h = wiki_home
    h.on()
    h.session("left", ws="/left")
    h.session("right", ws="/right")
    h.writer.last_busy = h.now
    h.run()
    first, second = h.writer.storage.pending()
    (candidate,) = json.loads(first["claims"])
    candidate["id"] = json.loads(second["claims"])[0]["id"]
    snapshot = h.writer.storage.snapshot([{**first, "claims": compact([candidate])}])
    assert not snapshot.new and not snapshot.wiki.claims


def test_metadata_ties_ignore_input_order_and_lower_grades():
    chosen = EvidenceRef("verified", 200, "archive:1")
    refs = [
        chosen, EvidenceRef("verified", 200, "tool:desktop:c"), EvidenceRef("verified", 100, "archive:2"),
        EvidenceRef("external", 300, "delivery:desktop:1"), EvidenceRef("assistant", 400, "archive:3"),
    ]
    for ordering in permutations(refs):
        assert select_evidence(iter(ordering)) == chosen
    assert select_evidence(refs[3:]) == refs[3]
    assert select_evidence(refs[4:]) == refs[4]
    assert select_evidence([]) is None


@pytest.mark.parametrize("bad", [None, True, "2026-12-20", 0, -1, float("nan"), float("inf"), 10**400])
def test_metadata_missing_best_time_preserves_origin_and_grade(bad):
    undated = EvidenceRef("verified", bad, "archive:1")
    external = EvidenceRef("external", 300, "tool:desktop:web")
    assert select_evidence([external, undated]) == EvidenceRef("verified", None, "archive:1")
    assert select_evidence([undated, external, EvidenceRef("verified", 100, "archive:2")]) == (
        EvidenceRef("verified", 100, "archive:2")
    )
    assert select_evidence([EvidenceRef("verified", 300, ""), EvidenceRef("unknown", 2, "archive:3")]) is None
