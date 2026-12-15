from contextlib import closing
import json
import re
import sqlite3

import httpx
import pytest

from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import msg, page, update, wiki_home as wiki_home


def _session(h, key, turns):
    stamp = h.now - 3000
    h.session(key, [
        message
        for i in range(turns)
        for message in (
            msg("user", f"Observation {i} for {key}", stamp + 2 * i),
            msg("assistant", "Recorded", stamp + 2 * i + 1),
        )
    ])


def _begin_update(h, turns=1):
    h.on()
    h.session()
    h.run(manual=True)
    first, = h.writer.storage.pages()
    _session(h, "followup", turns)
    h.sent.clear()
    return first


def _answer_merge(h, initial, repair=None):
    claim_ids = []

    def respond(request, packet):
        prompt = packet["messages"][-1]["content"]
        if prompt.startswith("Session:"):
            return h.answer(request, packet)
        if "\n## Rejected operations\n" not in prompt:
            claim_ids.extend(re.findall(r"(?m)^(c\d+) \|", prompt))
            return {"operations": initial(claim_ids)}
        assert repair is not None
        result = repair(claim_ids)
        return result if isinstance(result, httpx.Response) else {"operations": result}

    h.handler = respond
    return claim_ids


def _merge_packets(h):
    return [packet for _, text, packet in h.sent if text.startswith("Date:")]


def _history_ops(h):
    return h.command("history", "1").splitlines()[0].split(" · ", 2)[-1].split(" ", 1)[-1]


def _digest_status(h, session="followup"):
    return [row["status"] for row in h.rows(
        "SELECT status FROM wiki_digests WHERE session_key=? ORDER BY id", (session,)
    )]


def _overlong(cid):
    return update("p1", 1, cid, "待" * 3990)


def test_condensed_sources_save_a_page_with_forty_claims_from_one_long_session_key(wiki_home):
    h = wiki_home
    key = "session_" + "x" * 50
    h.on()
    h.session(key)
    with closing(sqlite3.connect(h.archive)) as db, db:
        db.execute("UPDATE sessions SET title=? WHERE source_session_key=?", (key, key))

    def digest_and_merge(request, packet):
        prompt = packet["messages"][-1]["content"]
        if prompt.startswith("Session:"):
            uref = re.search(r"(?m)^\[(u\d+) ", prompt)[1]
            return {"claims": [
                {"kind": "state", "subject": f"合成主题 {i}", "text": f"合成事实 {i}", "cites": [uref]}
                for i in range(40)
            ]}
        ids = re.findall(r"(?m)^(c\d+) \|", prompt)
        assert len(ids) == 40
        operation = page(ids[0], title="长会话笔记", text="文" * 1800)
        operation["current"][0]["cites"] = ids
        return {"operations": [operation]}

    h.handler = digest_and_merge
    h.run(manual=True)
    entry, = h.writer.storage.history(1)[0]["operations"]
    assert not entry.get("skipped"), entry
    record, = h.writer.storage.pages()
    assert len(_merge_packets(h)) == 1 and len(key) == 58
    assert len(record.content) <= 4000 and key not in record.content
    assert record.content.partition("\n出处\n")[2].splitlines() == [
        f"[1–40] {record.metadata['citations'][0]['date'][5:]}「本机对话」· 已核实",
    ]
    assert [(c["number"], c["claim"], c["ref"]) for c in record.metadata["citations"]] == [
        (i, f"c{i}", "archive:1") for i in range(1, 41)
    ]


def test_length_repair_keeps_request_prefix_and_writes_corrected_update(wiki_home):
    h = wiki_home
    first = _begin_update(h)
    ids = _answer_merge(h, lambda ids: [_overlong(ids[0])],
                       lambda ids: [update("p1", 1, ids[0], "简短的修正版")])
    h.run(manual=True)
    packets = _merge_packets(h)
    assert len(packets) == 2
    original, repair = (packet["messages"] for packet in packets)
    assert repair[0] == original[0]
    assert repair[-1]["content"].startswith(original[-1]["content"] + "\n\n## Rejected operations\n")
    appended = repair[-1]["content"][len(original[-1]["content"]):]
    assert re.search(
        r"(?m)^- operation 1: update p1 version 1, the page renders to [\d,]+ characters, "
        r"over the 4,000-character limit\.$", appended,
    )
    assert appended.endswith("\n## Your previous answer\n" +
                             json.dumps({"operations": [_overlong(ids[0])]}, ensure_ascii=False))
    record, = h.writer.storage.pages()
    assert record.supersedes_id == first.record_id and "简短的修正版" in record.content
    entry, = h.writer.storage.history(1)[0]["operations"]
    assert entry["repaired"] is True and "skipped" not in entry
    assert _history_ops(h) == "update Hidden project (修过一次)"


def test_repair_still_over_length_logs_rendered_size_and_lost_claim(wiki_home):
    h = wiki_home
    first = _begin_update(h)
    ids = _answer_merge(h, lambda ids: [_overlong(ids[0])],
                       lambda ids: [update("p1", 1, ids[0], "仍" * 4100)])
    h.run(manual=True)
    assert len(_merge_packets(h)) == 2
    assert h.writer.storage.pages() == [first]
    entry, = h.writer.storage.history(1)[0]["operations"]
    assert entry["skipped"] == "length" and entry["repaired"] is True
    assert entry["chars"] > 4100 and entry["cites"] == entry["lost"] == ids
    assert _digest_status(h) == ["merged"]
    assert _history_ops(h) == f"update Hidden project (length，{entry['chars']:,} 字，1 条新内容没写进 wiki，修过一次)"


@pytest.mark.parametrize("response", [401, 413, "empty", "extra", "retire", "wrong_page", "wrong_version"])
def test_failed_or_invalid_repair_keeps_original_operations_without_backoff(wiki_home, response):
    h = wiki_home
    first = _begin_update(h, turns=2)

    def repair(ids):
        if isinstance(response, int):
            return httpx.Response(response)
        fixed = update("p1", 1, ids[0], "未获采用的修正版")
        if response == "empty":
            return []
        if response == "extra":
            return [fixed, page(ids[1], title="多余操作")]
        if response == "retire":
            return [{"op": "retire", "page": "p1", "version": 1, "reason": "obsolete"}]
        if response == "wrong_page":
            return [{**fixed, "page": "p2"}]
        return [{**fixed, "version": 2}]

    ids = _answer_merge(h, lambda ids: [_overlong(ids[0]), page(ids[1], title="有效同批页面")], repair)
    h.run(manual=True)
    assert len(_merge_packets(h)) == 2 and not h.writer.pause
    skipped, written = h.writer.storage.history(1)[0]["operations"]
    assert skipped["skipped"] == "length" and "repaired" not in skipped
    assert skipped["cites"] == skipped["lost"] == ids[:1]
    assert written["op"] == "create" and "skipped" not in written
    assert _digest_status(h) == ["merged"]
    assert first in h.writer.storage.pages() and "有效同批页面" in h.command("pages")


def test_other_rejection_logs_only_known_unwritten_claims_without_retry(wiki_home):
    h = wiki_home
    h.on()
    _session(h, "followup", 2)

    def operations(ids):
        bad = page(ids[0], title="被拒的页面")
        bad["current"][0]["cites"].append("c999")
        return [bad, page(ids[1], title="写入的页面")]

    ids = _answer_merge(h, operations)
    h.run(manual=True)
    assert len(_merge_packets(h)) == 1
    rejected, kept = h.writer.storage.history(1)[0]["operations"]
    assert rejected["skipped"] == "invalid_cite" and kept["op"] == "create"
    assert rejected["cites"] == rejected["lost"] == ids[:1]
    assert _history_ops(h) == "create 被拒的页面 (invalid_cite，1 条新内容没写进 wiki)、create 写入的页面"


def test_repair_quota_exhaustion_leaves_digests_pending_and_no_pass(wiki_home):
    h = wiki_home
    first = _begin_update(h)
    budget_meta = "wiki_budget:" + local_day(h.now)
    budget = json.loads(h.memory.record_store.meta(budget_meta))
    budget["merge"]["requests"] = LIMIT["merge"] - 1
    h.memory.record_store.set_meta(budget_meta, json.dumps(budget))
    before = h.writer.storage.history()
    _answer_merge(h, lambda ids: [_overlong(ids[0])])
    h.run(manual=True)
    assert len(_merge_packets(h)) == 1
    assert h.writer.pause == "merge_daily_limit"
    assert h.writer.storage.history() == before and h.writer.storage.pages() == [first]
    assert _digest_status(h) == ["pending"]


def test_undo_restores_repaired_page_and_ignores_skipped_operation(wiki_home):
    h = wiki_home
    first = _begin_update(h, turns=2)

    def operations(ids):
        bad = page(ids[1], title="被拒的页面")
        bad["current"][0]["cites"].append("c999")
        return [_overlong(ids[0]), bad]

    _answer_merge(h, operations, lambda ids: [update("p1", 1, ids[0], "修复后可撤销")])
    h.run(manual=True)
    assert len(_merge_packets(h)) == 2
    latest = h.writer.storage.history(1)[0]
    repaired, rejected = latest["operations"]
    assert repaired["repaired"] is True and rejected["skipped"] == "invalid_cite"
    assert h.writer.storage.undo(latest["id"], h.now) == []
    assert h.writer.storage.pages() == [first]
    assert _digest_status(h) == ["undone"]


def test_expected_content_rejection_counts_only_claims_missing_from_written_pages(wiki_home):
    h = wiki_home
    _begin_update(h, turns=2)

    def operations(ids):
        h.command("forget", "p1")
        blocked = update("p1", 1, ids[0], "不会生效的更新")
        blocked["current"][0]["cites"].append(ids[1])
        return [blocked, page(ids[1], title="保留另一条内容")]

    ids = _answer_merge(h, operations)
    h.run(manual=True)
    assert len(_merge_packets(h)) == 1
    rejected, kept = h.writer.storage.history(1)[0]["operations"]
    assert rejected["skipped"] == "expected_content" and kept["op"] == "create"
    assert rejected["cites"] == ids and rejected["lost"] == ids[:1]
    (record,) = h.writer.storage.pages()
    assert record.metadata["title"] == "保留另一条内容"


@pytest.mark.parametrize("keep_version", [True, False], ids=["both_valid", "whole_repair_rejected"])
def test_multiple_length_replacements_keep_positions_and_apply_atomically(wiki_home, keep_version):
    h = wiki_home
    _begin_update(h, turns=3)
    long_title = "另一页"

    def operations(ids):
        return [
            page(ids[0], title=long_title, text="文" * 3990),
            page(ids[1], title="中间原样写入"),
            _overlong(ids[2]),
        ]

    def repair(ids):
        return [
            page(ids[0], title=long_title, text="短页面"),
            update("p1", 1 if keep_version else 2, ids[2], "短更新"),
        ]

    ids = _answer_merge(h, operations, repair)
    h.run(manual=True)
    packets = _merge_packets(h)
    assert len(packets) == 2
    prompt = packets[1]["messages"][-1]["content"]
    assert "中间原样写入" not in prompt
    assert f'- operation 1: create "{long_title}", the page renders to' in prompt
    assert "- operation 3: update p1 version 1, the page renders to" in prompt
    first, middle, last = h.writer.storage.history(1)[0]["operations"]
    assert middle["title"] == "中间原样写入" and "repaired" not in middle
    if keep_version:
        assert first["repaired"] is last["repaired"] is True
        assert first["page"] == "p2" and middle["page"] == "p3" and last["page"] == "p1"
    else:
        assert first["skipped"] == last["skipped"] == "length"
        assert "repaired" not in first and "repaired" not in last
        assert first["lost"] == ids[:1] and last["lost"] == ids[2:]
