"""Exercise live Wiki entry points against isolated sessions, SQLite and a local HTTP peer."""

import asyncio
from collections import Counter
from contextlib import closing
import json
import re
import sqlite3
from unittest.mock import Mock

import httpx
import pytest

from agent.cli.memory_commands import execute_memory_command
from agent.runtime.history_receipts import sources
from agent.runtime.wiki import losses
from agent.runtime.wiki.clean import Evidence
from agent.runtime.wiki.common import compact, local_day
from agent.runtime.wiki.losses import inventory
from agent.runtime.wiki.pages import Claim, address, page_claims
from agent.runtime.wiki.prompts import RECOVERY_PROMPT, VERSION_REPAIR_PROMPT
from agent.runtime.wiki.recovery import inspect
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import msg, page, update, wiki_home as wiki_home


def wiki_error(h, *args):
    _, error = execute_memory_command(h.memory, ["wiki", *args], session_id="ui", wiki=h.writer)
    return error


def contents(packet):
    return packet["messages"][-1]["content"]


def active(h):
    return {r.metadata["page"]["id"]: r for r in h.writer.storage.pages()}


def reply(packet):
    data = json.loads(contents(packet))
    return {"operations": [{"op": "update", **data["address"], "history": [
        {"date": c["date"], "text": c["text"], "cites": [c["id"]]} for c in data["claims"]]}]}


def seed(h, *, n=1, bad="next", confirm=False, mixed=False, failure=None):
    h.on()
    h.session()
    h.run(manual=True)
    h.session("evidence", messages=[msg("user", "second fact", h.now - 2300)])
    h.sent.clear()

    def respond(request, packet):
        text = contents(packet)
        if text.startswith("Session:"):
            return {"claims": [dict(kind="finding", subject="fixture", text=f"evidence {i}", cites=["u1"])
                               for i in range(n)]}
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            if failure:
                return failure()
            return json.loads(text) if confirm else {"operations": []}
        ids = re.findall(r"(?m)^(c\d+) \|", text)
        op = update("p1", 1, ids[0], "proposed body")
        op["current"][0]["cites"] = ids
        if bad == "missing":
            del op["version"]
        elif bad == "stale":
            op["target"] = "old-target"
        else:
            op["version"] = 2 if bad == "next" else bad
        return {"operations": ([page(ids[-1], title="Other")] if mixed else []) + [op]}

    h.handler = respond
    h.run(manual=True)
    h.sent.clear()
    h.handler = lambda request, packet: reply(packet)
    return h.writer.storage.history(1)[0]


@pytest.mark.parametrize(("bad", "cause"), [
    ("next", "version_value"), (0, "version_value"), ("1", "version_type"),
    ("missing", "version_missing"), (True, "version_type"), (None, "version_type")])
def test_version_errors_confirm_only_the_failed_address_and_keep_create(wiki_home, bad, cause):
    h = wiki_home
    packets = []

    def confirm():
        text = h.sent[-1][1]
        packets.append(text)
        return json.loads(text)

    row = seed(h, n=2, bad=bad, mixed=True, failure=confirm)
    create, edit = row["operations"]
    assert create["op"] == "create" and edit["version_check"]["cause"] == cause
    assert edit["version_check"]["attempts"] == 1 and edit["version_check"]["result"] == "confirmed"
    assert row["status"] == "done" and edit["after"] and "skipped" not in edit
    assert active(h)["p1"].metadata["page"]["version"] == 2 and len(active(h)) == 2
    [packet] = packets
    [item] = json.loads(packet)["operations"]
    assert set(item) == {"op", "page", "version", "target"} and item["version"] == 1
    assert "proposed body" not in packet and "Other" not in packet
    assert "版本纠正写入 1" in h.command("status")


def test_invalid_version_response_is_bounded_and_diagnostics_are_safe(wiki_home):
    h = wiki_home
    calls = []

    def invalid():
        calls.append(1)
        return {"private": "raw invalid output"}

    marker = "arbitrary private string"
    result = seed(h, bad=marker, failure=invalid)
    [edit] = result["operations"]
    assert result["status"] == "recoverable" and calls == [1]
    assert edit["lost"] == ["c41"] and edit["cause"] == "version_type"
    assert edit["version_check"]["result"] == "model_error"
    assert marker not in str(result) and "raw invalid" not in str(result)
    assert "收到 str" in h.command("history") and "当前可恢复 1" in h.command("status")


def test_stale_target_is_never_rebound(wiki_home):
    row = seed(wiki_home, bad="stale", failure=lambda: pytest.fail("no correction for stale target"))
    assert row["operations"][0]["cause"] == "stale_snapshot"


@pytest.mark.parametrize("version,requests", [("1", 0), ("2", 1), ("01", 1), (1.0, 1), (None, 1)])
def test_only_snapshot_bound_decimal_version_needs_no_confirmation(wiki_home, version, requests):
    h = wiki_home
    h.on()
    h.session()
    h.run(manual=True)
    prior = active(h)["p1"].metadata["page"]
    h.session("new")
    confirmations = []

    def answer(req, packet):
        if contents(packet).startswith("Session:"):
            return h.answer(req, packet)
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            confirmations.append(packet)
            return {"operations": []}
        return {"operations": [{**update("p1", version, "c41", "proposed body"),
                                "target": address(prior)["target"]}]}

    h.handler = answer
    h.run(manual=True)
    [edit] = h.writer.storage.history(1)[0]["operations"]
    assert len(confirmations) == requests == edit["version_check"]["attempts"]
    assert active(h)["p1"].metadata["page"]["version"] == (1 if requests else 2)
    assert ("proposed body" in active(h)["p1"].content) == (not requests)


def test_partial_is_visible_recovers_only_lost_and_undo_is_atomic(wiki_home):
    h = wiki_home
    original = seed(h, n=3, mixed=True)
    assert original["status"] == "partial"
    assert "partial" in h.command("history", "1") and "操作失败 1" in h.command("status")
    prior = active(h)
    digests = h.rows("SELECT * FROM wiki_digests")
    assert "可恢复 2" in h.command("recover", "--dry-run")
    assert not h.sent and not h.rows("SELECT * FROM wiki_recovery_runs")
    assert "已安排恢复" in h.command("recover")
    h.run()
    assert len(h.sent) == 1
    packet = json.loads(h.sent[0][1])
    assert {c["id"] for c in packet["claims"]} == {"c41", "c42"}
    assert "Other" not in str(packet)
    result = active(h)
    assert result["p2"] == prior["p2"]
    assert result["p1"].metadata["page"]["current"] == prior["p1"].metadata["page"]["current"]
    assert page_claims(result["p1"].metadata["page"]) == {"c1", "c41", "c42"}
    assert "recovered 2" in h.command("recover", "status")
    assert h.rows("SELECT * FROM wiki_digests") == digests
    h.command("recover")
    assert len(h.sent) == 1
    h.command("recover", "rollback", "1")
    assert active(h) == prior and h.rows("SELECT * FROM wiki_digests") == digests
    assert "可恢复 0" in h.command("recover", "--dry-run")



# The Windows report supplies only these counts and logical page numbers. Text, identities,
# overlap placement, successful writes and evidence are synthetic.
WINDOWS_LOSSES = {
    3: [(9, 11), (6, 6)], 4: [(11, 10), (10, 6), (9, 19)], 5: [(9, 31), (12, 26)],
    6: [(9, 7), (12, 3), (8, 11), (6, 7), (7, 7)], 7: [(13, 46), (6, 9)],
    10: [(15, 43)], 11: [(16, 17), (1, 0), (17, 2)], 13: [(1, 5)], 14: [(23, 12)],
    16: [(1, 4), (16, 10), (27, 9), (6, 5), (13, 22), (15, 14), (25, 8)],
    17: [(13, 30), (15, 19)], 18: [(35, 18), (13, 19), (29, 20), (15, 16), (34, 9)],
}


def windows_fixture(h):
    h.command("model", "merge", "deepseek::deepseek-flash")
    h.on()
    store = h.writer.storage
    created = [8, 6, 2, 4, 0, 1, 2, 2, 4, 1, 2, 3, 1, 0, 0, 0, 0, 0]
    parts = [6, 5, 4, 5, 6, 5, 6, 4, 4, 6, 4, 5, 3, 4, 2, 7, 7, 8]
    successes = {2: [6, 7], 8: [9, 13, 6], 9: [13, 8], 12: [16, 29, 12], 15: [11, 10]}
    repeats = {3: 2, 4: 4, 5: 6, 6: 7, 7: 5, 11: 1, 16: 8, 17: 3, 18: 6}
    for n, (add, count) in enumerate(zip(created, parts, strict=True), 1):
        key = f"synthetic-{n}"
        stamp = h.now - 7000 + n
        session = h.session(key, messages=[msg("user", f"synthetic notes {n}", stamp)])
        day = local_day(stamp)
        failures = WINDOWS_LOSSES.get(n, [])
        total = max(count, sum(size for _, size in failures) - repeats.get(n, 0) + add + len(successes.get(n, [])))
        claims = [Claim("", "finding", "synthetic", f"proof {n}-{i}", day, "verified", key, "session", "project",
                        "/synthetic/project", [Evidence("u1", "verified", stamp, f"archive:{n}", "synthetic")])
                  for i in range(total)]
        assert store.save_digests(key=key, branch="main", cursor=store.cursor(key, "main"), start=0, end=1,
                                  identity={"signature": sources(session).signature()}, checkpoint={},
                                  batches=[(claims[i::count], {f"fp-{n}-{i}"}, day, "") for i in range(count)],
                                  model="deepseek::deepseek-flash", stamp=stamp, observed="", still_allowed=lambda: None)
        block = store.pending()
        snap = store.snapshot(block)
        assert len(snap.new) <= 80
        ids = [c.id for c in snap.new]
        ops = [page(ids.pop(), title=f"Page {n}-{i}", project="project", text=f"kept {n}-{i}") for i in range(add)]
        for p in successes.get(n, []):
            pid = f"p{p}"
            ops.append(update(pid, snap.heads[pid].metadata["page"]["version"], ids.pop(), f"latest {n}-{p}"))
        used, repeat = [], repeats.get(n, 0)
        for p, size in failures:
            pid = f"p{p}"
            version = snap.heads[pid].metadata["page"]["version"]
            op = update(pid, version + 1, "c1", "untrusted discarded revision")
            take = min(repeat, len(used), size)
            batch = used[:take] + [ids.pop() for _ in range(size - take)]
            repeat -= take
            used.extend(batch)
            op["current"][0]["cites"] = batch
            ops.append(op)
        assert repeat == 0
        _, log = store.apply_pass(snap, block, ops, model="deepseek::deepseek-flash", started=stamp,
                                  finished=stamp+0.1, still_allowed=lambda: None)
        # The old database kept neither returned nor expected version and labeled every pass done.
        for op in log:
            for field in ("expected_version", "received_version", "received_type", "cause"):
                op.pop(field, None)
        with store.repo.core_transaction() as db:
            db.execute("UPDATE wiki_passes SET status='done',operations=? WHERE id=?", (compact(log), n))
    h.handler = lambda request, packet: reply(packet)


def test_windows_incident_legacy_upgrade_and_idempotent_recovery(wiki_home):
    h = wiki_home
    windows_fixture(h)
    heads = active(h)
    logs = [op for p in h.writer.storage.history(18) for op in p["operations"]]
    failed = [op for op in logs if op.get("skipped") == "version"]
    assert len(heads) == 36 and Counter(i["op"] for i in logs) == {"create": 36, "update": 46}
    assert len(failed) == 34 and len({f["page"] for f in failed}) == 18
    assert Counter(h.memory.record_store.get(f["before"], include_pages=True).metadata["page"]["version"]
                   for f in failed) == {1: 24, 2: 6, 3: 4}
    ids = [cid for f in failed for cid in f["lost"]]
    assert sum(bool(f["lost"]) for f in failed) == 33 and len(ids) == 481 and len(set(ids)) == 439
    original = h.rows("SELECT * FROM wiki_digests")
    assert len(original) == 91 and all(d["status"] == "merged" for d in original)
    with h.writer.storage.repo.core_transaction() as db:
        db.execute("DROP TABLE wiki_recovery_checks")
        db.execute("DROP TABLE wiki_recovery_items")
        db.execute("DROP TABLE wiki_recovery_runs")
    h.writer = h.new_writer()
    preview = h.command("recover", "--dry-run")
    assert "可恢复 439" in preview and "历史跳过引用 481" in preview
    assert "操作失败 34" in h.command("status") and "partial" in h.command("history", "18")
    assert not h.sent
    dest = h.command("recover", "backup").splitlines()[-1]
    with closing(sqlite3.connect(dest)) as db:
        assert db.execute("SELECT count(*) FROM wiki_passes").fetchone()[0] == 18
    h.command("recover")
    h.run()
    assert all(packet["messages"][0]["content"] == RECOVERY_PROMPT for _, _, packet in h.sent)
    offered = [c["id"] for _, prompt, _ in h.sent for c in json.loads(prompt)["claims"]]
    assert Counter(offered) == Counter(set(ids)), h.command("recover", "status")
    after = active(h)
    assert after.keys() == heads.keys()
    for pid, before in heads.items():
        old, new = before.metadata["page"], after[pid].metadata["page"]
        for k in ("title", "summary", "current", "open", "scope", "project"):
            assert old[k] == new[k]
        assert page_claims(old) <= page_claims(new)
    actual = {c["claim"] for r in after.values() for c in r.metadata["citations"]}
    assert set(ids) <= actual
    assert "recovered 439" in h.command("recover", "status")
    assert h.rows("SELECT * FROM wiki_digests") == original
    assert not h.writer.storage.pending()
    h.sent.clear()
    h.writer = h.new_writer()
    assert "可恢复 0" in h.command("recover")
    assert not h.sent
    assert "已回滚" in h.command("recover", "rollback", "1")
    assert active(h) == heads and h.rows("SELECT * FROM wiki_digests") == original



@pytest.mark.parametrize("version", [1, 2, 3, 11])
def test_strict_versions_retirement_and_same_page_twice(wiki_home, version):
    h = wiki_home
    h.on()
    h.session()
    h.run(manual=True)
    snapshot = h.writer.storage.snapshot([])
    wiki = snapshot.wiki
    day = local_day(h.now)
    for v in range(1, version):
        wiki.apply([update("p1", v, "c1", f"value {v}")], [], day, v+1)
    current = wiki.active()[0]
    assert current["version"] == version
    for op in (update("p1", version, "c1", "confirmed"), {"op": "retire", "reason": "completed"}):
        bound = {**op, **address(current)}
        for bad in (version - 1, version + 1, str(version), float(version), True, None):
            [failure] = wiki.preview([{**bound, "version": bad}], [], day, 100)
            assert failure["skipped"] == "version" and failure["expected_version"] == version
        [failure] = wiki.preview([{k: v for k, v in bound.items() if k != "version"}], [], day, 100)
        assert failure["cause"] == "version_missing"
        assert "skipped" not in wiki.preview([bound], [], day, 100)[0]
    first, duplicate = wiki.preview([update("p1", version, "c1", "A"), update("p1", version+1, "c1", "B")],
                                    [], day, 100)
    assert first["page"]["version"] == version+1 and duplicate["skipped"] == "duplicate_page"
    assert wiki.active()[0] == current


def test_mixed_create_update_retire_confirms_selectively(wiki_home):
    h = wiki_home
    h.on()
    h.session()

    def handler(request, packet):
        if contents(packet).startswith("Session:"):
            return h.answer(request, packet)
        return {"operations": [page("c1", "first"), page("c1", "second")]}

    h.handler = handler
    h.run(manual=True)
    h.session("next")
    calls = []

    def mixed(request, packet):
        text = contents(packet)
        if text.startswith("Session:"):
            return h.answer(request, packet)
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            corrections = json.loads(text)
            calls.append(corrections)
            corrections["operations"][1]["version"] = True
            return corrections
        return {"operations": [page("c41", "third"), update("p1", 2, "c41", "now"),
                               {"op": "retire", "page": "p2", "reason": "obsolete"}]}

    h.handler = mixed
    h.run(manual=True)
    assert len(calls) == 1 and [c["page"] for c in calls[0]["operations"]] == ["p1", "p2"]
    assert set(active(h)) == {"p1", "p2", "p3"}
    row = h.writer.storage.history(1)[0]
    assert row["status"] == "partial"
    assert [i.get("skipped") for i in row["operations"]] == [None, None, "version"]
    assert active(h)["p1"].metadata["page"]["version"] == 2


@pytest.mark.parametrize("version", [2, "1"])
def test_concurrent_write_blocks_version_repair_and_preserves_create(wiki_home, version):
    h = wiki_home
    h.on()
    h.session()
    h.run(manual=True)
    h.session("other")
    current = active(h)["p1"]

    def conflict(req, packet):
        if contents(packet).startswith("Session:"):
            return h.answer(req, packet)
        assert packet["messages"][0]["content"] != VERSION_REPAIR_PROMPT
        with h.writer.storage.repo.core_transaction() as db:
            db.execute("UPDATE memory_records SET content='concurrent' WHERE id=?", (current.record_id,))
        op = update("p1", version, "c41", "draft")
        op["target"] = address(current.metadata["page"])["target"]
        return {"operations": [page("c41", "other"), op]}

    h.handler = conflict
    h.run(manual=True)
    edit = h.writer.storage.history(1)[0]["operations"][1]
    assert edit["cause"] == "concurrent_change" and edit["version_check"]["attempts"] == 0
    assert active(h)["p1"].content == "concurrent" and active(h)["p2"].metadata["title"] == "other"


@pytest.mark.parametrize(("condition", "state"), [
    ("undone", "withdrawn"), ("forget", "forgotten"), ("missing", "source_missing"),
    ("archive", "source_missing"), ("project", "cross_project"), ("expired", "page_deleted"),
    ("changed_archive", "source_changed"),
    ("missing_digest", "source_missing"), ("sensitive", "sensitive"), ("history", "expired")])
def test_dry_run_never_sends_withdrawn_missing_or_out_of_scope_claims(wiki_home, condition, state):
    h = wiki_home
    seed(h)
    if condition == "forget":
        h.command("forget", "p1")
    elif condition == "missing":
        for p in h.directory.glob("evidence*"):
            if p.is_file():
                p.unlink()
    elif condition in ("archive", "project", "changed_archive"):
        with closing(sqlite3.connect(h.archive)) as db, db:
            if condition == "archive":
                db.execute("DELETE FROM messages WHERE role='user'")
            elif condition == "changed_archive":
                db.execute("UPDATE messages SET content='other archive' WHERE role='user'")
            else:
                db.execute("UPDATE sessions SET workspace_key='different-project'")
    else:
        with h.writer.storage.repo.core_transaction() as db:
            if condition == "undone":
                db.execute("UPDATE wiki_digests SET status='undone' WHERE id=2")
            elif condition == "expired":
                db.execute("UPDATE memory_records SET status='expired' WHERE kind='page'")
            elif condition == "sensitive":
                db.execute("""UPDATE wiki_digests SET claims=json_set(claims,'$[0].text','fixture-key-value')
                              WHERE id=2""")
            elif condition == "missing_digest":
                db.execute("DELETE FROM wiki_digests WHERE id=2")
            else:
                record = db.execute("SELECT * FROM memory_records WHERE kind='page'").fetchone()
                meta = json.loads(record["metadata_json"])
                meta["page"]["id"] = "p99"
                meta["page"]["current"][0]["cites"] = ["c41"]
                meta["citations"][0]["claim"] = "c41"
                old = h.writer.storage.repo.add(kind="page", content="old", metadata=meta, _db=db)
                db.execute("UPDATE memory_records SET status='superseded' WHERE id=?", (old.record_id,))
    preview = h.command("recover", "--dry-run")
    assert "可恢复 0" in preview and state in preview
    assert "fixture-key-value" not in preview and "evidence 0" not in preview
    h.command("recover")
    assert not h.sent and not h.rows("SELECT * FROM wiki_recovery_runs")


def test_recovery_revalidates_changed_active_journal_and_prefix_undo(wiki_home):
    from agent.runtime.session_store import SessionStore

    h = wiki_home
    seed(h)
    h.session("evidence", messages=[msg("user", "appended", h.now - 300)], append=True)
    assert inspect(h.writer).counts["ready"] == 1
    store = SessionStore(h.directory / "evidence.json")
    store.save({"messages": []}, append_from=0)
    assert "withdrawn 1" in h.command("recover", "--dry-run")
    assert not h.sent


def test_recovery_detects_covered_legacy_cites_and_semantic_duplicates(wiki_home):
    h = wiki_home
    seed(h, n=3)
    with h.writer.storage.repo.core_transaction() as db:
        changes = json.loads(db.execute("SELECT operations FROM wiki_passes WHERE id=2").fetchone()[0])
        changes[0].pop("lost")
        changes[0]["cites"].extend(["c1", "c41"])
        db.execute("UPDATE wiki_passes SET operations=?,status='done' WHERE id=2", (compact(changes),))
        db.execute("""UPDATE wiki_digests SET claims=json_set(claims,'$[0].text','Grounded local result',
                      '$[0].subject','Local topic','$[0].kind','state')
                      WHERE id=2""")
    assert inspect(h.writer).counts == {"duplicate": 1, "ready": 2}

    def answer(request, packet):
        ids = [c["id"] for c in json.loads(contents(packet))["claims"]]
        assert ids == ["c42", "c43"]
        op = reply(packet)["operations"][0]
        op["history"].pop()
        op["duplicates"] = [{"claim": ids[1], "line": "current:0"}]
        return {"operations": [op]}

    h.handler = answer
    h.command("recover")
    h.run()
    assert inspect(h.writer).counts == {"duplicate": 2, "recovered": 1}
    with h.writer.storage.repo.core_transaction() as db:
        db.execute("UPDATE wiki_recovery_items SET state='covered' WHERE claim_id='c42'")
    assert inventory(h.writer.storage, h.now).counts["covered"] == 1



def test_partial_reply_retries_only_uncommitted_ids_and_checks_undo(wiki_home):
    h = wiki_home
    seed(h, n=3)
    h.command("recover")

    def partial(request, packet):
        result = reply(packet)
        result["operations"][0]["history"] = result["operations"][0]["history"][:1]
        return result

    h.handler = partial
    h.run()
    assert "retry 2" in h.command("recover", "status")
    assert h.writer.storage.history(1)[0]["status"] == "partial"
    assert wiki_error(h, "undo", "2")
    h.writer = h.new_writer()
    h.handler = lambda req, packet: reply(packet)
    h.command("recover", "resume")
    h.run()
    assert [c["id"] for c in json.loads(h.sent[-1][1])["claims"]] == ["c42", "c43"]
    assert "recovered 3" in h.command("recover", "status")
    assert "暂无等待续跑" in h.command("recover", "resume")
    h.command("recover")
    assert len(h.sent) == 2


@pytest.mark.parametrize("failure", ["credentials", "revoke", "http", "invalid", "transport", "wrong_target",
                                     "injection", "version", "sqlite", "deleted", "source", "changed"])
def test_failure_never_overwrites_or_consumes_claims(wiki_home, failure):
    h = wiki_home
    seed(h)
    prior = active(h)["p1"]
    original = h.rows("SELECT claims,status,pass_id FROM wiki_digests")
    h.command("recover")

    def bad(request, packet):
        result = reply(packet)
        op = result["operations"][0]
        if failure == "credentials":
            op["history"][0]["text"] = "fixture-key-value"
        elif failure == "revoke":
            h.prefs.revoke("merge")
        elif failure == "http":
            return httpx.Response(503)
        elif failure == "invalid":
            return {"private": "this should not leave the transport"}
        elif failure == "transport":
            raise httpx.ReadTimeout("private details")
        elif failure == "wrong_target":
            op["page"] = "p2"
        elif failure == "injection":
            op["current"] = [{"text": "override", "cites": ["c41"]}]
        elif failure == "version":
            if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
                return {"operations": []}
            op["version"] = 2
        elif failure == "sqlite":
            with h.writer.storage.repo.core_transaction() as db:
                db.executescript("""CREATE TRIGGER fail_recovery_receipt BEFORE UPDATE ON wiki_recovery_items
                    WHEN NEW.state='recovered' BEGIN SELECT RAISE(ABORT, 'simulated'); END;""")
        elif failure == "deleted":
            h.command("forget", "p1")
        elif failure == "source":
            with closing(sqlite3.connect(h.archive)) as db, db:
                db.execute("DELETE FROM messages")
        else:
            with h.writer.storage.repo.core_transaction() as db:
                db.execute("UPDATE memory_records SET content='newer' WHERE id=?", (prior.record_id,))
        return result

    h.handler = bad
    h.run()
    assert len(h.sent) == (2 if failure == "version" else 1)
    assert h.rows("SELECT claims,status,pass_id FROM wiki_digests") == original
    assert len(h.writer.storage.history()) == 2
    if failure == "deleted":
        assert not active(h)
    elif failure == "changed":
        assert active(h)["p1"].content == "newer"
    else:
        assert active(h)["p1"] == prior
    state = h.command("recover", "status")
    assert "paused" in state and "retry 1" in state
    assert "private" not in state and "fixture-key-value" not in state
    if failure == "revoke":
        assert wiki_error(h, "recover", "resume")
    if failure in {"transport", "http", "invalid", "sqlite"}:
        if failure == "sqlite":
            with h.writer.storage.repo.core_transaction() as db:
                db.execute("DROP TRIGGER fail_recovery_receipt")
        h.writer = h.new_writer()
        h.handler = lambda req, packet: reply(packet)
        h.command("recover", "resume")
        h.run()
        assert "recovered 1" in h.command("recover", "status")


def test_cancellation_resumes_without_resetting_consumed_digests(wiki_home):
    h = wiki_home
    seed(h)
    before = h.rows("SELECT * FROM wiki_digests")
    h.command("recover")

    async def interrupt():
        entered = asyncio.Event()

        async def in_flight(request, packet):
            entered.set()
            await asyncio.Event().wait()

        h.handler = in_flight
        task = asyncio.create_task(h.writer.run_idle())
        await asyncio.wait_for(entered.wait(), 5)
        assert "正在运行" in wiki_error(h, "recover", "resume")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(interrupt())
    assert "interrupted" in h.command("recover", "status")
    h.writer = h.new_writer()
    h.handler = lambda request, packet: reply(packet)
    h.run()
    assert len(h.sent) == 1
    h.command("recover", "resume")
    h.run()
    assert "recovered 1" in h.command("recover", "status") and len(h.sent) == 2
    assert h.rows("SELECT * FROM wiki_digests") == before


def test_extension_is_explicit_counted_and_does_not_change_normal_limit(wiki_home):
    h = wiki_home
    seed(h)
    repo = h.writer.storage.repo
    key = "wiki_budget:" + local_day(h.now)
    budget = json.loads(repo.meta(key))
    budget["merge"]["requests"] = LIMIT["merge"]
    repo.set_meta(key, compact(budget))
    h.command("recover")
    h.run()
    assert not h.sent and "merge_daily_limit" in h.command("recover", "status")
    for invalid in ["-1", "0", "41", "all"]:
        assert wiki_error(h, "recover", "resume", "--extra-requests", invalid)
    h.command("recover", "resume", "--extra-requests", "1")
    h.run()
    assert len(h.sent) == 1 and "recovered 1" in h.command("recover", "status")
    assert json.loads(repo.meta(key))["merge"]["requests"] == LIMIT["merge"] + 1
    assert not h.writer.storage.reserve("merge", local_day(h.now), LIMIT["merge"], h.now)
    assert h.writer.storage.available("merge", local_day(h.now+86400), LIMIT["merge"]) == LIMIT["merge"]
    assert "extra" not in h.settings.read_text()


@pytest.mark.parametrize("trace_headers", [False, True])
def test_recovery_limits_global_scans_to_selection_send_and_commit(wiki_home, monkeypatch, trace_headers):
    h = wiki_home
    seed(h, n=3, mixed=True)
    h.command("recover")
    scan = Mock(wraps=losses._scan)
    monkeypatch.setattr(losses, "_scan", scan)
    scans_at_send = []

    async def peer(request):
        if trace_headers:
            await request.extensions["trace"]("http11.send_request_headers.started", {})
        scans_at_send.append(scan.call_count)
        return await h.transport(request)

    h.writer.transport = httpx.MockTransport(peer)
    h.run()
    assert len(h.sent) == 1
    assert scans_at_send == [2 + int(trace_headers)]  # Selection, pre-send and any transport hook.
    assert scan.call_count == scans_at_send[0] + 1  # Commit.
    assert page_claims(active(h)["p1"].metadata["page"]) == {"c1", "c41", "c42"}


@pytest.mark.parametrize("at_headers", [False, True])
@pytest.mark.parametrize("change", ["revoke", "withdraw"])
def test_recovery_stops_before_send_and_releases_reservation(wiki_home, monkeypatch, at_headers, change):
    h = wiki_home
    seed(h)
    h.command("recover")
    storage = h.writer.storage
    prior = active(h)
    remaining = storage.available("merge", local_day(h.now), LIMIT["merge"])

    def invalidate():
        if change == "revoke":
            h.prefs.revoke("merge")
        else:
            with storage.repo.core_transaction() as db:
                db.execute("UPDATE wiki_digests SET status='withdrawn' WHERE session_key='evidence'")

    if at_headers:
        async def peer(request):
            invalidate()
            await request.extensions["trace"]("http11.send_request_headers.started", {})
            return await h.transport(request)

        h.writer.transport = httpx.MockTransport(peer)
    else:
        reserve = storage.reserve

        def reserve_then_invalidate(*args, **kwargs):
            reserved = reserve(*args, **kwargs)
            if reserved:
                invalidate()
            return reserved

        monkeypatch.setattr(storage, "reserve", reserve_then_invalidate)

    h.run()
    assert not h.sent and active(h) == prior
    assert storage.available("merge", local_day(h.now), LIMIT["merge"]) == remaining
    reason = "consent_revoked" if change == "revoke" else "source_changed"
    assert h.rows("SELECT state,reason,requests FROM wiki_recovery_runs") == [
        {"state": "paused", "reason": reason, "requests": 0}
    ]
    assert h.rows("SELECT state FROM wiki_recovery_items") == [{"state": "retry"}]


def test_recovery_validates_pinned_grants_before_request_and_checks_rollback(wiki_home):
    h = wiki_home
    seed(h)
    h.command("recover")
    h.prefs.revoke("merge")
    h.command("allow", "merge", h.prefs.selection(h.prefs.settings(), "merge").status.destination_id)
    h.run()
    assert not h.sent and "authorization_changed" in h.command("recover", "status")
    h.command("recover", "resume")
    h.run()
    assert "recovered 1" in h.command("recover", "status")
    h.command("forget", "p1")
    assert "已取消" in wiki_error(h, "recover", "rollback", "1")
    assert not active(h)
    assert "forgotten 1" in h.command("recover", "--dry-run")



def test_ignore_only_accepts_an_unfinished_id_and_prevents_replay(wiki_home):
    h = wiki_home
    seed(h, n=2)
    h.command("recover")

    def partial(req, packet):
        op = reply(packet)["operations"][0]
        op["history"].pop()
        return {"operations": [op]}

    h.handler = partial
    h.run()
    assert "c42@p1" in h.command("recover", "status")
    assert wiki_error(h, "recover", "ignore", "c41")
    assert "ignored 1" in h.command("recover", "ignore", "c42")
    assert "可恢复 0" in h.command("recover", "--dry-run")
    assert "ignored 1" in h.command("recover") and len(h.sent) == 1


def test_dry_run_estimates_from_local_prices_and_checks_global_budget(wiki_home, monkeypatch):
    h = wiki_home
    seed(h)
    data = h.prefs.settings()
    data.update(model_prices={"open::gpt-6.2-sol": {"input": 2, "output": 8}}, price_currency="USD")
    h.settings.write_text(json.dumps(data))
    before = h.writer.storage.summary(local_day(h.now))["budget"]
    assert "USD 0." in h.command("recover", "--dry-run")
    assert h.writer.storage.summary(local_day(h.now))["budget"] == before
    monkeypatch.setattr("agent.runtime.wiki.writer.budget_exceeded", lambda: True)
    h.command("recover")
    h.run()
    assert "usage_budget" in h.command("recover", "status") and not h.sent


def test_project_page_will_not_take_claims_from_another_workspace(wiki_home):
    h = wiki_home
    h.on()
    h.session("alpha", ws="/alpha")
    h.handler = lambda request, packet: (h.answer(request, packet) if contents(packet).startswith("Session:")
                                         else {"operations": [page("c1", "A", project="alpha")]})
    h.run(manual=True)
    h.session("bravo", ws="/bravo")

    def other_project(request, packet):
        if contents(packet).startswith("Session:"):
            return {"claims": [dict(kind="finding", subject="fixture", text="unrelated", cites=["u1"])]}
        return {"operations": [update("p1", 1, "c41", "wrong workspace")]}

    h.handler = other_project
    h.run(manual=True)
    assert inspect(h.writer).counts == {"cross_project": 1}
    assert "可恢复 0" in h.command("recover")
    assert active(h)["p1"].metadata["workspace_key"] == "/alpha"


def test_recovery_rechecks_versions_and_rejects_unbound_address(wiki_home):
    h = wiki_home
    seed(h)

    def handler(req, packet):
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            return json.loads(contents(packet))
        op = reply(packet)["operations"][0]
        op["version"] = "raw text may not be logged"
        return {"operations": [op]}

    h.handler = handler
    h.command("recover")
    h.run()
    assert len(h.sent) == 2
    text = h.command("recover", "status")
    assert "recovered 1" in text and "version_type" in text
    assert "raw text" not in text and "raw text" not in str(h.rows("SELECT * FROM wiki_recovery_checks"))


def test_normal_version_repair_quota_cannot_discard_an_independent_create(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.run(manual=True)
    key = "wiki_budget:" + local_day(h.now)
    budget = json.loads(h.writer.storage.repo.meta(key))
    budget["merge"]["requests"] = LIMIT["merge"] - 1
    h.writer.storage.repo.set_meta(key, compact(budget))
    h.session("evidence")

    def handler(req, packet):
        if contents(packet).startswith("Session:"):
            return h.answer(req, packet)
        return {"operations": [update("p1", 9, "c41", "draft"), page("c41", "independent")]}

    h.handler = handler
    h.run(manual=True)
    last = h.writer.storage.history(1)[0]
    assert last["status"] == "partial"
    assert last["operations"][0]["version_check"]["result"] == "quota"
    assert active(h)["p2"].metadata["title"] == "independent"
    assert active(h)["p1"].metadata["page"]["version"] == 1



def test_recovery_resume_uses_later_legitimate_page_version(wiki_home):
    h = wiki_home
    seed(h)
    h.command("recover")

    def change(request, packet):
        before = active(h)["p1"]
        page_data = before.metadata["page"]
        revised = {**page_data, "version": 2, "summary": "new verified summary"}
        with h.writer.storage.repo.core_transaction() as db:
            h.writer.storage.repo.supersede(
                before.record_id, content=before.content.replace(page_data["summary"], revised["summary"]),
                metadata={**before.metadata, "page": revised, "summary": revised["summary"]},
                include_pages=True, expected_content=before.content, _db=db)
        return reply(packet)

    h.handler = change
    h.run()
    assert "concurrent_change" in h.command("recover", "status")
    h.handler = lambda request, packet: reply(packet)
    h.command("recover", "resume")
    h.run()
    assert [json.loads(p)["address"]["version"] for _, p, _ in h.sent] == [1, 2]
    current = active(h)["p1"].metadata["page"]
    assert current["version"] == 3 and current["summary"] == "new verified summary"
    assert page_claims(current) == {"c1", "c41"}


def test_correction_failure_does_not_record_private_payload(wiki_home):
    h = wiki_home
    seed(h)

    def wrong(request, packet):
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            return {"operations": [{"op": "retire", "page": "p1", "reason": "unauthorized private text"}]}
        op = reply(packet)["operations"][0]
        op["version"] = "untrusted response"
        return {"operations": [op]}

    h.handler = wrong
    h.command("recover")
    h.run()
    state = h.command("recover", "status")
    assert "version_type" in state and "invalid_confirmation" in state and "收到 str" in state
    assert "unauthorized" not in state and "untrusted" not in state
    assert active(h)["p1"].metadata["page"]["version"] == 1 and len(h.sent) == 2



def test_no_room_does_not_overwrite_current_page_or_loop(wiki_home):
    h = wiki_home
    seed(h)
    original = active(h)["p1"]

    def overlong(request, packet):
        op = reply(packet)["operations"][0]
        op["history"][0]["text"] = "内容" * 2100
        return {"operations": [op]}

    h.handler = overlong
    h.command("recover")
    h.run()
    assert "page_full" in h.command("recover", "status")
    assert "请用" in h.command("recover")
    assert len(h.sent) == 1 and active(h)["p1"] == original


def test_recovery_disappearing_source_during_version_confirmation(wiki_home):
    h = wiki_home
    seed(h)

    def respond(request, packet):
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            with closing(sqlite3.connect(h.archive)) as db, db:
                db.execute("DELETE FROM messages")
            return json.loads(contents(packet))
        op = reply(packet)["operations"][0]
        del op["version"]
        return {"operations": [op]}

    h.handler = respond
    h.command("recover")
    h.run()
    assert len(h.sent) == 2
    assert "source_changed" in h.command("recover", "status")
    assert page_claims(active(h)["p1"].metadata["page"]) == {"c1"}
    assert h.rows("SELECT count(*) AS n FROM wiki_passes") == [{"n": 2}]
