"""Fifth-round regressions through the idle writer and its in-memory providers."""

from dataclasses import replace
import json
import os
import re

import httpx
import pytest

from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.model import response_attempt
from agent.runtime.wiki.writer import RESPONSE_BYTES
from wiki_p2_support import msg, two_parts, wiki_home as wiki_home


def is_digest(packet):
    return packet["messages"][-1]["content"].startswith("Session:")


def stage_calls(h, stage):
    return [text for _, text, packet in h.sent if is_digest(packet) == (stage == "digest")]


def status(h):
    return h.writer.storage.summary(local_day(h.now))


def seed(h, key, stage, *, oldest=False):
    if stage == "merge":
        stamp = h.now - 5000
        messages = [
            m
            for i in range(9)
            for m in (
                msg("user", f"{key} owner {i} " + "x" * 5000, stamp + 2 * i),
                msg("assistant", "ok", stamp + 2 * i + 1),
            )
        ]
        store = h.session(key, messages)
    else:
        store = h.session(key)
    if oldest:
        for path in (store.snapshot_path, store.header_path, store.jsonl_path, store.legacy_path):
            if path.is_file():
                os.utime(path, (h.now - 30_000, h.now - 30_000))


def full_merge_claims(h, request, packet):
    text = packet["messages"][-1]["content"]
    name = text.splitlines()[0].removeprefix("Session: Synthetic ")
    claim = h.answer(request, packet)["claims"][0]
    return {"claims": [{**claim, "text": f"{name} merge fixture {i}"} for i in range(40)]}


def block_name(packet, stage):
    text = packet["messages"][-1]["content"]
    if stage == "digest":
        return text.splitlines()[0].removeprefix("Session: Synthetic ")
    return re.search(r"\| (\S+) merge fixture 0", text)[1]


@pytest.mark.parametrize("stage", ["digest", "merge"])
@pytest.mark.parametrize("code", [400, 413, 422])
def test_oldest_rejected_block_allows_later_blocks_and_is_skipped_after_two_confirmed_runs(wiki_home, stage, code):
    h = wiki_home
    seed(h, "oldest", stage, oldest=True)
    for name in ("first", "second", "third"):
        seed(h, name, stage)
    h.on()
    order = []

    def respond(request, packet):
        if stage == "merge" and is_digest(packet):
            return full_merge_claims(h, request, packet)
        if is_digest(packet) == (stage == "digest"):
            name = block_name(packet, stage)
            order.append(name)
            if name == "oldest":
                return httpx.Response(code)
        return h.answer(request, packet)

    h.handler = respond
    h.run()
    assert order[0] == "oldest" and set(order[1:]) == {"first", "second", "third"}
    assert len(order) == 4 and not status(h)["backoffs"][stage]
    state = h.rows("SELECT DISTINCT session_key,status FROM wiki_digests ORDER BY session_key")
    assert [r["session_key"] for r in state if r["status"] == "merged"] == ["first", "second", "third"]
    assert not any(row["status"] in {"merge_skipped", "skipped_invalid"} for row in state)
    label = "第一段" if stage == "digest" else "第二段"
    visible = h.command("status")
    assert f"{label}最近一次扫描有 1 块被放在一边" in visible and "oldest" not in visible

    h.now += 86401
    seed(h, "fresh", stage)
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    h.run()
    assert order[-2:] == ["oldest", "fresh"]
    skipped = "skipped_invalid" if stage == "digest" else "merge_skipped"
    assert h.rows("SELECT DISTINCT session_key FROM wiki_digests WHERE status=?", (skipped,)) == [
        {"session_key": "oldest"}
    ]
    assert h.rows("SELECT DISTINCT status FROM wiki_digests WHERE session_key='fresh'") == [{"status": "merged"}]
    before = len(order)
    h.run(manual=True)
    assert len(order) == before


@pytest.mark.parametrize("stage", ["digest", "merge"])
def test_two_consecutive_rejections_stop_the_stage_without_counting_block_failures(wiki_home, stage):
    h = wiki_home
    for name in ("alpha", "beta", "gamma"):
        seed(h, name, stage)
    h.on()

    def respond(request, packet):
        if stage == "merge" and is_digest(packet):
            return full_merge_claims(h, request, packet)
        if is_digest(packet) == (stage == "digest"):
            return httpx.Response(400)
        return h.answer(request, packet)

    h.handler = respond
    for attempt, wait in enumerate((600, 3600, 21600), 1):
        h.run(manual=True)
        info = status(h)
        assert len(stage_calls(h, stage)) == attempt * 2
        assert info["deferred"][stage] == 2 and info["backoffs"][stage]["until"] == h.now + wait
        assert info["backoffs"][stage]["http"] == 400
        assert h.rows("SELECT DISTINCT status FROM wiki_digests") == (
            [] if stage == "digest" else [{"status": "pending"}]
        )
        assert not h.writer.storage.history()
        h.now += 1

    h.handler = h.answer
    h.run(manual=True)
    assert h.rows("SELECT DISTINCT status FROM wiki_digests") == [{"status": "merged"}]
    assert status(h)["deferred"][stage] == 0


def test_paid_sibling_of_a_rejected_digest_stays_staged_until_the_batch_can_commit(wiki_home):
    h = wiki_home
    two_parts(h)
    h.on()

    def respond(request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session: Synthetic desktop\n") and "Part 1 of 2" in text:
            return httpx.Response(413)
        return h.answer(request, packet)

    h.handler = respond
    h.run()
    assert len(stage_calls(h, "digest")) == 2
    assert not h.rows("SELECT id FROM wiki_digests")
    cached = json.loads(h.rows("SELECT staged FROM wiki_session_work")[0]["staged"])
    assert list(cached["parts"]) == ["1"] and cached["invalid"] == [0]
    h.now += 86401
    h.run()
    assert not h.rows("SELECT id FROM wiki_digests")
    assert status(h)["backoffs"]["digest"]["http"] == 413
    assert json.loads(h.rows("SELECT staged FROM wiki_session_work")[0]["staged"]) == cached
    h.now += 601
    h.session("fresh")
    h.run()
    assert sum("Part 2 of 2" in text for text in stage_calls(h, "digest")) == 1
    rows = h.rows("SELECT status,start_offset,end_offset FROM wiki_digests WHERE session_key='desktop' ORDER BY id")
    assert [r["status"] for r in rows] == ["skipped_invalid", "merged"]
    assert rows[0]["start_offset"] == rows[1]["start_offset"] and rows[0]["end_offset"] == rows[1]["end_offset"]


def test_consecutive_rejections_stop_even_after_an_earlier_success(wiki_home):
    h = wiki_home
    for name in ("a-good", "b-rejected", "c-rejected", "d-later"):
        h.session(name)
    h.on()
    order = []

    def respond(request, packet):
        if is_digest(packet):
            name = block_name(packet, "digest")
            order.append(name)
            if name.endswith("-rejected"):
                return httpx.Response(422)
        return h.answer(request, packet)

    h.handler = respond
    h.run()
    assert order == ["a-good", "b-rejected", "c-rejected"]
    assert status(h)["deferred"]["digest"] == 2 and status(h)["backoffs"]["digest"]["http"] == 422
    assert h.rows("SELECT session_key,status FROM wiki_digests") == [{"session_key": "a-good", "status": "merged"}]
    assert not h.rows("SELECT session_key FROM wiki_session_work WHERE error!='' OR staged!=''")


def test_separate_merge_blocks_keep_their_own_retry_identity(wiki_home):
    h = wiki_home
    for name in ("a-rejected", "b-good", "c-rejected", "d-good"):
        seed(h, name, "merge")
    h.on()
    order = []
    rejected = {"a-rejected", "c-rejected"}

    def respond(request, packet):
        if is_digest(packet):
            return full_merge_claims(h, request, packet)
        name = block_name(packet, "merge")
        order.append(name)
        if name in rejected:
            return httpx.Response(422)
        return h.answer(request, packet)

    h.handler = respond
    h.run()
    assert order == ["a-rejected", "b-good", "c-rejected", "d-good"]
    assert status(h)["pending"] == 4 and status(h)["merge_skipped"] == 0
    rejected.remove("a-rejected")
    h.now += 601
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    h.run()
    assert order[-2:] == ["a-rejected", "c-rejected"]
    assert status(h)["pending"] == 0 and status(h)["merge_skipped"] == 2
    assert h.rows("SELECT DISTINCT session_key FROM wiki_digests WHERE status='merge_skipped'") == [
        {"session_key": "c-rejected"}
    ]


@pytest.mark.parametrize("stage", ["digest", "merge"])
@pytest.mark.parametrize("wrapper", ["gateway", "html", "missing_message", "oversize"])
def test_2xx_without_a_model_message_backs_off_without_moving_content(wiki_home, stage, wrapper):
    h = wiki_home
    for name in ("alpha", "beta", "gamma"):
        h.session(name)
    h.on()
    private_text = "synthetic gateway diagnostic"

    def respond(request, packet):
        if is_digest(packet) != (stage == "digest"):
            return h.answer(request, packet)
        if wrapper == "gateway":
            return httpx.Response(200, json={"error": {"message": private_text, "code": 1008}})
        if wrapper == "html":
            return httpx.Response(200, text=f"<html>{private_text}</html>")
        if wrapper == "missing_message":
            return httpx.Response(200, json={"choices": [{"finish_reason": "length"}]})
        return httpx.Response(200, content=b"x" * (RESPONSE_BYTES + 1))

    h.handler = respond
    for attempt, delay in enumerate((600, 3600), 1):
        h.run(manual=True)
        info = status(h)
        assert len(stage_calls(h, stage)) == attempt
        assert info["backoffs"][stage]["error"] == "invalid_response"
        assert info["backoffs"][stage]["until"] == h.now + delay
        assert h.rows("SELECT DISTINCT status FROM wiki_digests") == (
            [] if stage == "digest" else [{"status": "pending"}]
        )
        assert not h.writer.storage.history()
        visible = h.command("status")
        assert "未收到模型消息" in visible and private_text not in visible
        h.now += 86401
        h.writer = h.new_writer()

    h.handler = h.answer
    before = len(stage_calls(h, stage))
    h.run(manual=True)
    assert len(stage_calls(h, stage)) - before == (3 if stage == "digest" else 1)
    assert h.rows("SELECT status FROM wiki_digests") == [{"status": "merged"}] * 3
    assert status(h)["pages"] == 1 and not status(h)["backoffs"][stage]


@pytest.mark.parametrize(
    ("protocol", "wrapper"),
    [
        ("openai_chat", {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}]}),
        ("anthropic_messages", {"role": "assistant", "type": "message", "stop_reason": "end_turn",
                                "content": [{"type": "text", "text": "{}"}]}),
        ("gemini_generate", {"candidates": [{"finishReason": "STOP",
                                            "content": {"role": "model", "parts": [{"text": "{}"}]}}]}),
    ],
)
def test_content_rules_require_a_model_message_for_each_supported_protocol(wiki_home, protocol, wrapper):
    h = wiki_home
    h.on()
    route = replace(h.prefs.routes()["digest"].route, protocol=protocol)
    with_reply = response_attempt(route, 200, json.dumps(wrapper).encode(), "claims", require_model_message=True)
    with_error = response_attempt(
        route, 200, json.dumps({**wrapper, "error": {"code": 1008}}).encode(), "claims", require_model_message=True
    )
    assert with_reply.status == "invalid_output" and with_reply.has_model_message
    assert with_error.status == "invalid_response" and not with_error.has_model_message


def test_model_switch_through_settings_is_detected_by_the_next_scan(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.handler = lambda *_: {"unexpected": []}
    h.run()
    h.now += 86401
    h.run()
    assert h.rows("SELECT status FROM wiki_digests") == [{"status": "skipped_invalid"}]
    old_requests = len(h.sent)
    settings = h.prefs.settings()
    settings["memory_wiki_digest_model"] = "local::other"
    h.settings.write_text(json.dumps(settings), encoding="utf-8")
    h.handler = h.answer
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    h.run()
    assert [(model, text.startswith("Session:")) for model, text, _ in h.sent[old_requests:]] == [
        ("other", True), ("gpt-6.2-sol", False)
    ]
    assert h.rows("SELECT status,model FROM wiki_digests ORDER BY id") == [
        {"status": "retried", "model": "deepseek::deepseek-flash"},
        {"status": "merged", "model": "local::other"},
    ]
