"""Daily Wiki merge: visibility, per-claim outcomes and bounded follow-up through the idle writer."""

import json
import re
from dataclasses import replace

import pytest

from agent.cli.memory_commands import execute_memory_command
from agent.runtime.token_estimator import estimate_messages_tokens
from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.pages import address, page_claims
from agent.runtime.wiki.prompts import VERSION_REPAIR_PROMPT
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import page, update, wiki_home as wiki_home


def active(h):
    return {x.metadata["page"]["id"]: x.metadata["page"] for x in h.writer.storage.pages()}


def reply(h, n, operations):
    def handle(req, packet):
        prompt = packet["messages"][-1]["content"]
        if prompt.startswith("Session:"):
            claim = h.answer(req, packet)["claims"][0]
            return {"claims": [{**claim, "text": f"node {i} independent change"} for i in range(n)]}
        if packet["messages"][0]["content"] == VERSION_REPAIR_PROMPT:
            raise AssertionError("unread page passed to version confirmation")
        ids = re.findall(r"(?m)^(c\d+) \|", prompt)
        return {"operations": operations(ids, prompt)}

    h.handler = handle


def window(h, tokens):
    entry = h.entries[1]
    h.entries[1] = replace(entry, profile=replace(entry.profile, context_limit=tokens))


def seed(h):
    # Keep a real catalog-only target even when all seven pages fit a normal window.
    window(h, 3300)
    h.on()
    h.session()
    reply(
        h,
        21,
        lambda ids, _: [
            {
                **page(cid, title=f"node {i}"),
                "current": [
                    {"text": f"node {i} {key}", "cites": [source]}
                    for key, source in zip(("array", "room", "retention"), ids[i * 3 : i * 3 + 3], strict=True)
                ],
            }
            for i, cid in enumerate(ids[::3])
        ],
    )
    h.run(manual=True)
    prior = active(h)
    assert len(prior) == 7
    h.sent.clear()
    h.session("next")
    return prior


@pytest.mark.parametrize("kind", ["update", "version", "retire", "read"])
def test_catalog_only_cannot_be_written_even_with_right_address(wiki_home, kind):
    h = wiki_home
    prior = seed(h)
    target = {}

    def first(ids, prompt):
        catalog, bodies = prompt.split("## Related pages")
        pid = next(pid for pid in prior if f"{pid} version " not in bodies)
        sibling = next(p for p in prior if f"{p} version " in bodies)
        target.update(page=pid, sibling=sibling, missing=ids[1:])
        assert f"{pid} |" in catalog
        op = {**address(prior[pid]), **update(pid, 2 if kind == "version" else 1, ids[1], "blind")}
        if kind == "retire":
            op = {"op": "retire", **address(prior[pid]), "reason": "obsolete"}
        if kind == "read":
            op = {"op": "read", "page": pid, "claims": ids[1:]}
        kept = prior[sibling]["current"]
        good = update(sibling, 1, ids[0], "sibling change")
        good["current"] = kept + good["current"]
        if kind == "read":
            return [{"op": "skip", "claims": ids[1:], "reason": "obsolete"}, op, good]
        return [op, good]

    reply(h, 3, first)
    h.run(manual=True)
    pid, sibling = target["page"], target["sibling"]
    assert active(h)[pid] == prior[pid]
    assert active(h)[sibling]["version"] == 2
    assert not any(p["messages"][0]["content"] == VERSION_REPAIR_PROMPT for _, _, p in h.sent)
    assert h.writer.storage.history(1)[0]["status"] == "partial"
    assert "可恢复 0" in h.command("recover", "--dry-run")
    h.writer = h.new_writer()
    h.sent.clear()

    def finish(ids, prompt):
        assert ids == target["missing"]
        assert f"{pid} version 1:" in prompt.split("## Related pages")[1]
        op = update(pid, 1, ids[0], "gateway")
        op["current"] = prior[pid]["current"] + op["current"] + [{"text": "monitor", "cites": [ids[1]]}]
        return [op]

    reply(h, 0, finish)
    h.run(manual=True)
    assert len(h.sent) == 1
    assert page_claims(active(h)[pid]) == page_claims(prior[pid]) | set(target["missing"])
    assert active(h)[sibling]["version"] == 2
    assert h.rows("SELECT DISTINCT status FROM wiki_digests") == [{"status": "merged"}]


def test_only_omitted_ids_resume_and_never_replay_success_or_skip(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    reply(h, 6, lambda ids, _: [page(i) for i in ids[:4]] + [{"op": "skip", "claims": [ids[4]], "reason": "low_value"}])
    h.run(manual=True)
    assert len(active(h)) == 4
    assert "主动跳过 1" in h.command("history")
    assert "漏提 1" in h.command("status")
    assert "可恢复 0" in h.command("recover", "--dry-run")
    h.writer = h.new_writer()
    h.sent.clear()
    seen = []
    reply(h, 0, lambda ids, _: seen.extend(ids) or [page(i) for i in ids])
    h.now += 900
    h.run()
    assert seen == ["c6"] and len(active(h)) == 5
    assert "补跑" in h.command("history")
    _, error = execute_memory_command(h.memory, ["wiki", "undo", "1"], session_id="ui", wiki=h.writer)
    assert "补跑" in error
    h.command("undo", "2")
    assert len(active(h)) == 4
    h.run(manual=True)
    assert len(h.sent) == 1
    h.command("undo", "1")
    assert not active(h)


def test_empty_result_uses_one_supplement_and_resumes_after_quota(wiki_home, monkeypatch):
    h = wiki_home
    h.on()
    h.session()
    monkeypatch.setitem(LIMIT, "merge", 1)
    reply(h, 2, lambda *_: [])
    h.run(manual=True)
    assert h.writer.storage.history(1)[0]["status"] == "partial"
    assert "漏提 2" in h.command("history")
    h.sent.clear()
    h.run(manual=True)
    assert not h.sent
    h.now += 86401
    h.run(manual=True)
    h.writer = h.new_writer()
    h.run(manual=True)
    assert len(h.sent) == 1
    assert h.writer.storage.summary(local_day(h.now))["budget"]["merge"]["requests"] == 1
    assert "漏提 2" in h.command("status")
    assert "未完成" in h.command("history")


def test_skip_does_not_consume_an_operation_or_hide_rejection(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    reply(
        h,
        10,
        lambda ids, _: [
            {"op": "skip", "claims": ids, "reason": "duplicate"},
            *[page(i, title=i) for i in ids[:7]],
            page(ids[7], title="x" * 41),
        ],
    )
    h.run(manual=True)
    (row,) = h.writer.storage.history()
    assert len(active(h)) == 7
    assert row["operations"][-1]["lost"] == ["c8"]
    assert "主动跳过 2" in h.command("history")
    assert "历史遗漏引用 1" in h.command("status")
    h.sent.clear()
    h.run(manual=True)
    assert not h.sent


def test_visible_rewrite_reports_dropped_citations_without_blocking(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    reply(
        h,
        2,
        lambda ids, _: [{**page(ids[0]), "current": [{"text": "old", "cites": ids}], "open": [{"text": "still open"}]}],
    )
    h.run(manual=True)
    h.session("next")
    h.handler = h.answer
    h.run(manual=True)
    assert active(h)["p1"]["version"] == 2
    assert "旧引用减少 2" in h.command("history") and "原引用全失 1 行" in h.command("history")


@pytest.mark.parametrize("change", ["new_grant", "source", "undo", "delete", "inflight", "revoke"])
def test_supplement_rechecks_grant_source_and_unread_target(wiki_home, change):
    h = wiki_home
    prior = seed(h)
    target = []

    def read(ids, prompt):
        pid = next(p for p in prior if f"{p} version " not in prompt.split("## Related pages")[1])
        target.append(pid)
        return [{"op": "read", "page": pid, "claims": ids}]

    reply(h, 1, read)
    h.run(manual=True)
    (pid,) = target
    assert "补读 1" in h.command("status")
    h.sent.clear()
    if change == "new_grant":
        h.command("revoke", "merge")
        h.command("allow", "merge", h.prefs.selection(h.prefs.settings(), "merge").status.destination_id)
    elif change == "source":
        from contextlib import closing
        import sqlite3

        with closing(sqlite3.connect(h.archive)) as db, db:
            db.execute("UPDATE messages SET content='unrelated text'")
    elif change == "undo":
        h.command("undo", "2")
    elif change == "delete":
        h.command("forget", pid)

    def answer(ids, prompt):
        if change == "inflight":
            h.command("forget", pid)
        elif change == "revoke":
            h.command("revoke", "merge")
        return [page(ids[0], title="must never be written")]

    reply(h, 0, answer)
    h.run(manual=True)
    assert len(h.sent) == int(change in ("inflight", "revoke"))
    assert len(h.writer.storage.history()) == 2
    assert set(active(h)) == set(prior) - ({pid} if change in ("inflight", "delete") else set())
    assert all("must never" not in p["title"] for p in active(h).values())


def test_supplement_rejection_can_be_recovered_without_replaying_others(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.run(manual=True)
    h.session("second")
    reply(h, 2, lambda ids, _: [page(ids[0], "kept")])
    h.run(manual=True)
    reply(h, 0, lambda ids, _: [{**update("p1", 1, ids[0], "discarded"), "target": "wrong"}])
    h.run(manual=True)
    assert "可恢复 1" in h.command("recover", "--dry-run")
    assert h.writer.storage.history(1)[0]["operations"][0]["lost"] == ["c42"]
    h.sent.clear()
    h.run(manual=True)
    assert not h.sent
    h.command("undo", "3")
    assert "可恢复 0" in h.command("recover", "--dry-run")


def test_skip_malformed_and_conflicting_ids_are_not_accepted(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    reply(
        h,
        3,
        lambda ids, _: [
            {"op": "skip", "claims": ids[:1], "reason": "obsolete"},
            {"op": "skip", "claims": ids[1:2], "reason": "sensitive text"},
            {"op": "skip", "claims": [ids[2], "c999"], "reason": "duplicate"},
        ],
    )
    h.run(manual=True)
    assert "主动跳过 1/3" in h.command("history") and "漏提 2" in h.command("status")
    assert "sensitive text" not in str(h.writer.storage.history())
    seen = []
    reply(h, 0, lambda ids, _: seen.extend(ids) or [page(i) for i in ids])
    h.run(manual=True)
    assert seen == ["c2", "c3"]


def test_supplement_does_not_retry_interrupted_send_or_block_next_batch(wiki_home):
    import asyncio

    h = wiki_home
    h.on()
    h.session()
    reply(h, 1, lambda *_: [])
    h.run(manual=True)
    h.sent.clear()

    def cancel(*_):
        raise asyncio.CancelledError

    reply(h, 0, cancel)
    with pytest.raises(asyncio.CancelledError):
        h.run(manual=True)
    assert len(h.sent) == 1
    h.writer = h.new_writer()
    h.session("other")
    h.sent.clear()
    h.handler = h.answer
    h.run(manual=True)
    assert len(h.sent) == 2
    assert page_claims(active(h)["p1"]) == {"c41"}
    assert "补跑结果未确认" in h.command("status")


@pytest.mark.parametrize(("count", "batches"), [(7, [7]), (10, [8, 2])])
def test_projects_fit_or_split_with_all_their_own_pages(wiki_home, count, batches):
    """Every project owns three old facts and two additions, even when the lexical scores tie."""
    h = wiki_home
    h.on()
    phase = "seed"
    new_ids = {}
    sizes = []

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            fact = h.answer(req, packet)["claims"][0]
            facts = ["offline array", "control room", "retention"] if phase == "seed" else ["gateway", "monitor"]
            return {"claims": [{**fact, "text": f"node {item} {text.splitlines()[0].split()[-1]}"} for item in facts]}
        groups = {}
        for cid, name, fact in re.findall(r"(?m)^(c\d+) \| .*? \| project (node\d+) \| .*? \| state \| (.*)$", text):
            groups.setdefault(name, []).append({"text": fact, "cites": [cid]})
        sizes.append(len(groups))
        if phase == "seed":
            return {
                "operations": [
                    {**page(rows[0]["cites"][0], name, project=name), "current": rows} for name, rows in groups.items()
                ]
            }
        ops = []
        for name, rows in groups.items():
            old = next(p for p in prior.values() if p["project"] == name)
            pid = old["id"]
            visible = f"{pid} version 1:" in text.split("## Related pages")[1]
            assert visible
            assert pid not in new_ids
            new_ids[pid] = {c for row in rows for c in row["cites"]}
            ops.append(
                {
                    "op": "update",
                    **address(old),
                    "summary": name,
                    "history": [],
                    "open": [],
                    "current": (old["current"] if visible else []) + rows,
                }
            )
        return {"operations": ops}

    h.handler = respond
    for i in range(count):
        h.session(f"old{i}", ws=f"/synthetic/node{i}")
    h.run(manual=True)
    prior = active(h)
    assert len(prior) == count and sizes == batches
    sizes.clear()
    phase = "initial"
    for i in range(count):
        h.session(f"new{i}", ws=f"/synthetic/node{i}")
    h.run(manual=True)
    assert sizes == batches and set(new_ids) == set(prior)
    assert all(row["status"] == "done" for row in h.writer.storage.history())
    final = active(h)
    assert set(final) == set(prior)
    for pid, old in prior.items():
        assert final[pid]["version"] == 2
        assert old["current"] == final[pid]["current"][:3]
        assert page_claims(final[pid]) == page_claims(old) | new_ids[pid]
        assert len(final[pid]["current"]) == 5
    h.sent.clear()
    h.run(manual=True)
    assert not h.sent and active(h) == final


def test_upgrade_does_not_reprocess_old_passes_and_undo_still_works(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    h.run(manual=True)
    history = h.command("history")
    pages = active(h)
    with h.writer.storage.repo.core_transaction() as db:
        db.execute("DROP TABLE wiki_merge_coverage")
    h.writer = h.new_writer()
    h.sent.clear()
    h.run(manual=True)
    assert not h.sent and h.command("history") == history and active(h) == pages
    h.session("new")
    reply(h, 1, lambda *_: [])
    h.run(manual=True)
    assert "漏提 1" in h.command("status")
    h.command("undo", "2")
    h.command("undo", "1")
    assert not active(h) and "待补跑" not in h.command("status")
    assert "待补跑" not in h.command("history")


def test_blocked_supplement_has_no_send_until_usage_budget_is_available(wiki_home, monkeypatch):
    from agent.runtime.wiki import writer

    h = wiki_home
    h.on()
    h.session()
    reply(h, 1, lambda *_: [])
    h.run(manual=True)
    h.sent.clear()
    monkeypatch.setattr(writer, "budget_exceeded", lambda: True)
    h.run(manual=True)
    assert not h.sent and "待补跑" in h.command("status")
    monkeypatch.setattr(writer, "budget_exceeded", lambda: False)
    h.handler = h.answer
    h.run(manual=True)
    assert len(h.sent) == 1 and page_claims(active(h)["p1"]) == {"c1"}


def test_same_project_name_does_not_expose_another_workspace(wiki_home):
    h = wiki_home
    h.on()
    h.session("left", ws="/left/same")
    h.session("right", ws="/right/same")

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            return h.answer(req, packet)
        return {
            "operations": [
                page(cid, "private-" + name, project=name)
                for cid, name in re.findall(r"(?m)^(c\d+) \| .*? \| project (\S+) \|", text)
            ]
        }

    h.handler = respond
    h.run(manual=True)
    records = {r.metadata["workspace_key"]: r.metadata["page"] for r in h.writer.storage.pages()}
    left, right = records["/left/same"], records["/right/same"]
    assert left["project"] != right["project"]
    h.session("again", ws="/right/same")
    reply(h, 1, lambda ids, _: [update(right["id"], 1, ids[0], "updated")])
    h.run(manual=True)
    prompt = h.sent[-1][1]
    assert f"{right['id']} version 1:" in prompt
    assert f"{left['id']} | version " not in prompt
    assert active(h)[left["id"]] == left
    assert active(h)[right["id"]]["version"] == 2


def test_merge_window_splits_whole_digests_and_reserves_output(wiki_home):
    h = wiki_home
    window(h, 4800)
    h.on()
    for key in ("a", "b", "c"):
        h.session(key)
    seen = []

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            fact = h.answer(req, packet)["claims"][0]
            return {"claims": [{**fact, "text": f"{i} " + "测" * 250} for i in range(4)]}
        ids = re.findall(r"(?m)^(c\d+) \|", text)
        seen.append((ids, estimate_messages_tokens(packet["messages"]), packet["max_completion_tokens"]))
        return {"operations": [{"op": "skip", "claims": ids, "reason": "low_value"}]}

    h.handler = respond
    h.run(manual=True)
    assert [ids for ids, _, _ in seen] == [[f"c{40 * i + j}" for j in range(1, 5)] for i in range(3)]
    assert all(cost + reserve <= 4800 for _, cost, reserve in seen)
    assert h.rows("SELECT DISTINCT status FROM wiki_digests") == [{"status": "merged"}]


def test_interleaved_projects_keep_their_original_grouped_retry_order(wiki_home):
    h = wiki_home
    h.on()
    for i, ws in enumerate(("alpha", "beta", "alpha")):
        h.session(f"group{i}", ws="/synthetic/" + ws)
    order = []

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            return h.answer(req, packet)
        order.append(re.findall(r"(?m)^(c\d+) \|", text))
        return {"invalid": []} if len(order) <= 2 else h.answer(req, packet)

    h.handler = respond
    h.run(manual=True)
    assert order == [["c1", "c81", "c41"]] * 2
    h.writer = h.new_writer()
    h.now += 601
    h.run(manual=True)
    assert order == [["c1", "c81", "c41"]] * 3
    assert not json.loads(h.writer.storage.repo.meta("wiki_merge_retry"))["blocks"]
    assert not h.writer.storage.pending()


def test_unsendable_digest_keeps_its_cursor_and_does_not_block_smaller_one(wiki_home):
    h = wiki_home
    window(h, 3200)
    h.on()
    h.session("large")
    h.session("small")

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session: Synthetic large"):
            fact = h.answer(req, packet)["claims"][0]
            return {"claims": [{**fact, "text": "多" * 280 + str(i)} for i in range(6)]}
        return h.answer(req, packet)

    h.handler = respond
    h.run(manual=True)
    assert len([text for _, text, _ in h.sent if text.startswith("Date:")]) == 1
    assert "合并输入超过模型窗口" in h.command("status")
    assert h.rows("SELECT session_key FROM wiki_digests WHERE status='pending'") == [{"session_key": "large"}]
    h.sent.clear()
    window(h, 128000)
    h.run(manual=True)
    assert len(h.sent) == 1 and "多" in h.sent[0][1]
    assert not h.writer.storage.pending()


def test_full_page_sizes_can_force_separate_project_requests(wiki_home):
    h = wiki_home
    window(h, 4800)
    h.on()
    phase = "seed"
    packets = []

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            return h.answer(req, packet)
        pairs = re.findall(r"(?m)^(c\d+) \| .*? \| project (\S+) \|", text)
        if phase == "seed":
            return {"operations": [page(cid, name, text=name + "旧" * 900, project=name) for cid, name in pairs]}
        packets.append(packet)
        ((cid, name),) = pairs
        old = prior[name]
        body = text.split("## Related pages")[1]
        assert old["current"][0]["text"] in body
        assert all(p["title"] not in text for other, p in prior.items() if other != name)
        return {
            "operations": [
                {**update(old["id"], 1, cid, "new"), "current": old["current"] + [{"text": "new", "cites": [cid]}]}
            ]
        }

    h.handler = respond
    for key in ("west", "east"):
        h.session(key, ws="/fixtures/" + key)
    h.run(manual=True)
    prior = {p["project"]: p for p in active(h).values()}
    assert set(prior) == {"west", "east"}
    phase = "update"
    for key in prior:
        h.session(key + "-new", ws="/fixtures/" + key)
    h.run(manual=True)
    assert len(packets) == 2
    assert all(estimate_messages_tokens(p["messages"]) + p["max_completion_tokens"] <= 4800 for p in packets)
    assert all(p["version"] == 2 and len(p["current"]) == 2 for p in active(h).values())


def test_length_repair_cannot_overrun_merge_window(wiki_home):
    h = wiki_home
    window(h, 4800)
    h.on()
    h.session()
    reply(h, 1, lambda ids, _: [page(ids[0], text="超" * 4000)])
    h.run(manual=True)
    assert len([m for _, m, _ in h.sent if m.startswith("Date:")]) == 1
    assert not active(h)
    (op,) = h.writer.storage.history(1)[0]["operations"]
    assert op["skipped"] == "length" and op["lost"] == ["c1"]


def test_create_with_uncited_open_line_stays_in_the_presented_project(wiki_home):
    h = wiki_home
    h.on()
    h.session("alpha", ws="/work/alpha")
    reply(h, 1, lambda ids, _: [page(ids[0], project="alpha")])
    h.run(manual=True)
    h.session("beta", ws="/work/beta")
    reply(
        h,
        1,
        lambda ids, _: (
            [
                {**page(ids[0], project=project), "current": [], "open": [{"text": "beta question"}]}
                for project in ("alpha", "beta")
            ]
            + [page(ids[0], project="beta")]
        ),
    )
    h.run(manual=True)
    bad, allowed, written = h.writer.storage.history(1)[0]["operations"]
    assert bad.get("skipped") == "cross_project"
    assert allowed["after"] and written["after"]
    assert all(p["project"] == "beta" for p in active(h).values() if p["open"])


def test_credential_rejection_cannot_be_skipped_or_replayed(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    reply(h, 2, lambda ids, _: [page(ids[0], text="fixture-key-value"), page(ids[1])])
    h.run(manual=True)
    h.sent.clear()
    h.run(manual=True)
    assert not h.sent
    history = h.writer.storage.history()
    assert "fixture-key-value" not in str(history)
    rejected = history[0]["operations"][-1]
    assert rejected["skipped"] == "credential" and rejected["lost"] == ["c1"]


def test_forgotten_page_sources_never_return_in_supplement(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    reply(h, 2, lambda ids, _: [page(ids[0])])
    h.run(manual=True)
    h.command("forget", "p1")
    h.sent.clear()
    h.handler = h.answer
    h.run(manual=True)
    assert not h.sent and not active(h)
    assert "forgotten" in h.command("status")


def test_supplement_excludes_only_withdrawn_source(wiki_home):
    from contextlib import closing
    import sqlite3

    h = wiki_home
    h.on()
    h.session("stale", ws="/fixtures/stale")
    h.session("live", ws="/fixtures/live")
    reply(h, 1, lambda *_: [])
    h.run(manual=True)
    with closing(sqlite3.connect(h.archive)) as db, db:
        db.execute(
            "UPDATE messages SET content='changed' WHERE session_id IN "
            "(SELECT id FROM sessions WHERE source_session_key='stale')"
        )
    h.sent.clear()
    h.handler = h.answer
    h.run(manual=True)
    assert len(h.sent) == 1 and "project live" in h.sent[0][1] and "stale" not in h.sent[0][1]
    assert len(active(h)) == 1
    assert "source_changed" in h.command("status")
    h.run(manual=True)
    assert len(h.sent) == 1


def test_mixed_digest_stays_readable_while_only_its_omission_is_pending(wiki_home):
    h = wiki_home
    h.on()
    h.session()

    def first(req, packet):
        if packet["messages"][-1]["content"].startswith("Session:"):
            fact = h.answer(req, packet)["claims"][0]
            return {"claims": [fact, {**fact, "kind": "howto", "text": "skill material"}, {**fact, "text": "extra"}]}
        return {"operations": [page("c1")]}

    h.handler = first
    h.run(manual=True)
    (row,) = h.rows("SELECT claims,status,pass_id FROM wiki_digests")
    assert row["status"] == "pending" and row["pass_id"] == 1
    assert not h.writer.storage.pending_for_merge()
    seen = []
    reply(h, 0, lambda ids, prompt: seen.append((ids, "skill material" in prompt)) or [page(ids[0])])
    h.writer = h.new_writer()
    h.run(manual=True)
    assert seen == [(["c3"], False)]
    assert h.rows("SELECT claims,status,pass_id FROM wiki_digests") == [{**row, "status": "merged"}]


@pytest.mark.parametrize(("tokens", "input_limit", "output"), [(32_768, 16_384, 16_384), (1_000_000, 24_576, 32_000)])
def test_daily_merge_caps_large_windows_without_changing_output(wiki_home, tokens, input_limit, output):
    h = wiki_home
    window(h, tokens)
    h.on()
    h.session()
    reply(h, 8, lambda ids, _: [page(cid, title=cid, text="原" * 3300) for cid in ids])
    h.run(manual=True)
    assert len(active(h)) == 8
    h.session("followup")
    reply(h, 1, lambda ids, _: [{"op": "skip", "claims": ids, "reason": "low_value"}])
    h.run(manual=True)
    _, prompt, packet = h.sent[-1]
    catalog, bodies = prompt.split("## Related pages")
    assert all(f"{pid} | version " in catalog for pid in active(h))
    assert 0 < bodies.count("原" * 3300) < 8
    assert estimate_messages_tokens(packet["messages"]) <= input_limit
    assert packet["max_completion_tokens"] == output


@pytest.mark.parametrize("failure", [429, 503, "timeout", "invalid"])
def test_supplement_resumes_after_explicit_refusal_only(wiki_home, failure):
    import httpx

    h = wiki_home
    h.on()
    h.session()
    reply(h, 3, lambda ids, _: [page(ids[0])])
    h.run(manual=True)
    original = active(h)["p1"]
    h.sent.clear()

    def fail(req, packet):
        if failure == "timeout":
            raise httpx.ReadTimeout("unknown")
        if failure == "invalid":
            return {"invalid": []}
        return httpx.Response(failure)

    h.handler = fail
    h.run(manual=True)
    assert len(h.sent) == 1
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    reply(h, 0, lambda ids, _: [page(cid) for cid in ids])
    h.now += 599
    h.run()
    assert len(h.sent) == 1
    h.now += 2
    h.run()
    h.run(manual=True)
    if failure in (429, 503):
        assert len(h.sent) == 2
        assert all(re.findall(r"(?m)^(c\d+) \|", text) == ["c2", "c3"] for _, text, _ in h.sent)
        assert [page_claims(active(h)[pid]) for pid in ("p2", "p3")] == [{"c2"}, {"c3"}]
        assert not h.writer.storage.supplements()
    else:
        assert len(h.sent) == 1 and len(active(h)) == 1
    assert active(h)["p1"] == original
