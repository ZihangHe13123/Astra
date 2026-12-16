from copy import deepcopy
from dataclasses import replace

import pytest

from datetime import datetime

from agent.runtime.wiki import pages
from agent.runtime.wiki.clean import Evidence
from agent.runtime.wiki.pages import Claim, Wiki

NOW = datetime(2025, 7, 2, 10).timestamp()


def claim(cid, grade, ws="w1", subject="主题", text="事实"):
    return Claim(
        cid, "state", subject, text, "2025-07-02", grade, cid, "标题" + cid, "project", ws,
        [Evidence("u1", grade, NOW, "archive:1", "short")],
    )


def create(**overrides):
    return {
        "op": "create", "title": "页", "summary": "摘要", "kind": "environment", "scope": "project",
        "project": "proj", "current": [{"text": "当前状态", "cites": ["c1"]}], "history": [], "open": [],
        **overrides,
    }


def update(**changes):
    return {
        "op": "update", "page": "p1", "version": 1, "summary": "新摘要",
        "current": [{"text": "新状态", "cites": ["c1"]}], "history": [], "open": [], **changes,
    }


def wiki():
    claims = {c.id: c for c in [
        claim("c1", "verified"), claim("c2", "external"), claim("c3", "assistant"), claim("c4", "verified", "w2"),
    ]}
    return Wiki(claims, {"proj": "w1", "proj#2": "w2"})


def test_sources_group_by_conversation_and_grade_without_leaking_keys():
    weixin = "channel_weixin_private_x"
    desktop = "session_20261204_113418_abc"
    year_key = "session_year_boundary"
    fixtures = [
        (weixin, "verified", "2026-11-26", weixin),
        (weixin, "verified", "2026-11-26", weixin),
        ("personal", "verified", "2026-11-27", "personal"),
        (weixin, "verified", "2026-11-27", weixin),
        (weixin, "assistant", "2026-11-27", weixin),
        (desktop, "external", "2026-11-28", desktop),
        ("human_session_key", "verified", "2026-12-02", "  家庭笔记\n双行  "),
        (year_key, "verified", "2025-12-31", "更名前"),
        (year_key, "verified", "2026-01-02", "更名后"),
        ("channel_qq_private_y", "assistant", "2026-12-03", ""),
        ("channel_matrix_private_z", "verified", "2026-12-04", " channel_matrix_private_z "),
    ]
    claims = {}
    for i, (session, grade, stamp, title) in enumerate(fixtures, 1):
        cid = f"c{i}"
        claims[cid] = replace(claim(cid, grade), session=session, title=title, date=stamp)
    cited = {"text": "合成事实", "cites": list(claims)}
    repeated = {"text": "再次引用", "cites": ["c5"]}
    rendered_lines = []
    output = pages.render(create(current=[cited, repeated]), claims, rendered_lines=rendered_lines)
    assert output.splitlines()[output.splitlines().index("出处") + 1:] == [
        "[1–2, 4] 11-26～11-27「微信私聊」· 已核实",
        "[3] 11-27「个人对话」· 已核实",
        "[5] 11-27「微信私聊」· 助手说的",
        "[6] 11-28「本机对话」· 外部",
        "[7] 12-02「  家庭笔记 双行  」· 已核实",
        "[8–9] 2025-12-31～2026-01-02「更名前」· 已核实",
        "[10] 12-03「QQ 私聊」· 助手说的",
        "[11] 12-04「matrix 私聊」· 已核实",
    ]
    assert all(key not in output for key, *_ in fixtures)
    assert rendered_lines == [
        (cited, "- 合成事实 " + "".join(f"[{i}]" for i in range(1, 12))),
        (repeated, "- 再次引用 [5]（助手说的）"),
    ]


def test_preview_isolated_and_length_is_measured_once_per_operation(monkeypatch):
    state = wiki()
    new = list(state.claims.values())
    state.apply([create()], new, "2025-07-02", 1)
    original = deepcopy(state)
    operations = [
        update(current=[{"text": "x" * 4000, "cites": ["c1"]}]),
        create(title="另一页"),
        {"op": "retire", "page": "p1", "version": 1, "reason": "obsolete"},
    ]
    rendered = []
    render = pages.render

    def observe(page, claims):
        text = render(page, claims)
        rendered.append(text)
        return text

    monkeypatch.setattr(pages, "render", observe)
    preview = state.preview(operations, new, "2025-07-03", 2)
    assert (state.pages, state.next_page, state.stats) == (original.pages, original.next_page, original.stats)
    assert len(rendered) == 2
    assert preview[0] == {"op": "update", "skipped": "length", "page": "p1",
                          "cites": ["c1"], "chars": len(rendered[0])}
    applied = state.apply(operations, new, "2025-07-03", 2)
    assert len(rendered) == 4
    assert applied == preview == original.apply(operations, new, "2025-07-03", 2)
    assert (state.pages, state.next_page, state.stats) == (original.pages, original.next_page, original.stats)


@pytest.mark.parametrize("reason", ["secret", "limit"])
def test_rejected_title_and_claim_ids_drop_credential_text(reason):
    state = wiki()
    synthetic = "password: synthetic"
    bad = create(title=synthetic, current=[{"text": "本地结果", "cites": [synthetic, "c1", "c1"]}])
    operations = [create()] * 8 + [bad] if reason == "limit" else [bad]
    rejected = state.apply(operations, list(state.claims.values()), "2025-07-02", 1)[-1]
    assert rejected["skipped"] == reason
    assert "synthetic" not in rejected["title"]
    assert rejected["cites"] == ["c1"]
    assert "chars" not in rejected


def test_rejected_operations_salvage_only_known_claim_ids_from_readable_sections():
    claims = {cid: claim(cid, "verified") for cid in ("c2", "c12", "c100")}
    state = pages.Wiki(claims, {"proj": "w1"})
    rejected = create(
        current="malformed section",
        history=[False, {"cites": ["c100", "c2", ["invalid"], "c999"]}],
        open=[{"cites": ["c12", "c2"]}],
    )
    items = state.apply([rejected, None, {"op": "retire", "page": "p1"}],
                        list(claims.values()), "2025-07-02", 1)
    assert [item["skipped"] for item in items] == ["fields", "op", "page"]
    assert [item["cites"] for item in items] == [["c2", "c12", "c100"], [], []]
