from dataclasses import replace
import os

import httpx
import pytest

from agent.channels.approvals import approval_prompt, hide_credentials
from agent.runtime.json_preferences import update_preferences
from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.writer import LIMIT, RESPONSE_BYTES
from wiki_p2_support import call, msg, wiki_home as wiki_home


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("curl -u me:sample", "curl -u me:…"),
        ("curl --user 用户:例子", "curl --user 用户:…"),
        ("curl --user='person:with spaces' foo", "curl --user='person:…' foo"),
        ('curl -u "me:sample:two" foo', 'curl -u "me:…" foo'),
        (r"curl --user=me:escaped\ space next", "curl --user=me:… next"),
        ('curl -u me:"white space" next', 'curl -u me:"…" next'),
        ("sort -u", "sort -u"),
        ("git push -u origin main", "git push -u origin main"),
        ("curl -u person --silent", "curl -u person --silent"),
        ("curl -u https://example.invalid/path:80", "curl -u https://example.invalid/path:80"),
        ("curl --user='http://example.invalid/path:80'", "curl --user='http://example.invalid/path:80'"),
    ],
)
def test_curl_redaction_shared_by_approval_cards(original, expected):
    assert hide_credentials(original) == expected
    card = approval_prompt({"kind": "memory_forget", "approval_title": "Example", "approval_summary": original}, 60)
    assert expected in card and (original == expected or original not in card)


def test_billing_uses_model_prices_and_currency_and_redacts_every_attempt(wiki_home):
    h = wiki_home
    stamp = h.now - 3000
    h.session(messages=[msg("user", "run curl -u demo:example-only", stamp), msg("assistant", "done", stamp + 1)])
    update_preferences(
        h.settings,
        lambda s: s.update(price_currency="¥", model_prices={"deepseek::deepseek-flash": {"input": 2, "output": 4}}),
    )
    h.on()

    def retry(request, packet):
        if len(h.sent) == 1:
            return {"wrong": []}
        return h.answer(request, packet)

    h.handler = retry
    h.run()
    assert len(h.sent) == 3 and not h.delays
    assert "example-only" not in str(h.sent) and "demo:…" in h.sent[0][1]
    assert h.sent[0] == h.sent[1]
    budget = h.writer.storage.summary(local_day(h.now))["budget"]
    assert budget["digest"]["requests"] == 2 and budget["digest"]["costs"] == {"¥": pytest.approx(0.00008)}
    assert budget["merge"]["requests"] == 1 and not budget["merge"]["costs"]
    assert "¥ 0.000080" in h.command()

    h.session("another")
    h.handler = lambda *_: httpx.Response(
        400, json={"error": {"type": "synthetic_error", "code": "ERR_12", "message": "raw private response"}}
    )
    h.run()
    state = h.writer.storage.summary(local_day(h.now))
    assert state["last_error"] == {"error": "synthetic_error", "code": "ERR_12"}
    assert "raw private response" not in h.command()


def test_off_between_parts_and_destination_change_invalidate_only_that_grant(wiki_home):
    h = wiki_home
    stamp = h.now - 3200
    h.session(messages=[msg("user", str(i) + "z" * 5000, stamp + i) for i in range(9)])
    h.on()

    def turn_off(req, packet):
        h.command("off")
        return h.answer(req, packet)

    h.handler = turn_off
    h.run()
    assert len(h.sent) == 1 and not h.rows("SELECT id FROM wiki_digests")
    assert not h.notices and h.writer.pause == "mode_off"
    h.on()
    original = h.entries[0]
    changed = "https://synthetic.example.invalid/v1"
    h.entries[0] = replace(original, base_url=changed, profile=replace(original.profile, base_url=changed))
    h.handler = h.answer
    h.run()
    assert len(h.sent) == 1 and "memory_wiki_digest_egress" not in h.prefs.settings()
    assert "memory_wiki_merge_egress" in h.prefs.settings()
    h.entries[0] = original
    h.run()
    assert len(h.sent) == 1 and "consent_needed" in h.command()

    # Consolidation's independent authorization must never satisfy a wiki grant.
    update_preferences(
        h.settings,
        lambda s: s.update(
            memory_consolidation_egress={
                **h.prefs.selection(s, "digest").destination.fields,
                "consent": "synthetic-consent",
            }
        ),
    )
    h.run()
    assert len(h.sent) == 1
    h.on()
    h.run()
    assert len(h.sent) > 1


@pytest.mark.parametrize("provider", ["openai-codex", "claude-code"])
def test_selected_subscription_model_is_reported_and_never_sent(wiki_home, provider):
    h = wiki_home
    h.entry("subscription", "example", "https://subscription.invalid", route=provider)
    h.session()
    h.on()
    status = h.command("model", "digest", "subscription::example")
    assert "订阅" in status and "model_unsupported" in status
    h.run()
    assert not h.sent and not h.notices


def test_backfill_first_activation_order_idle_file_and_outbound_only(wiki_home):
    h = wiki_home
    start = h.now
    older = start - 15 * 86400
    recent = start - 13 * 86400
    h.session("old", [msg("user", "outside first window", older)])
    a = h.session("oldest-eligible", [msg("user", "inside initial window", recent)])
    b = h.session("next-eligible", [msg("user", "second candidate", recent + 600)])
    fresh = h.session("busy-file", [msg("user", "recently saved session", start - 1200)])
    h.session("outbound", [msg("assistant", "outbound alone", recent)])
    h.archive_messages("archive-only", [msg("user", "no history file", recent)])
    for store, modified in ((a, start - 5000), (b, start - 2500), (fresh, start - 1799)):
        for path in (store.snapshot_path, store.legacy_path, store.jsonl_path, store.header_path):
            if path.exists():
                os.utime(path, (modified, modified))
    h.on()
    h.run()
    inputs = [text for model, text, _ in h.sent if model == "deepseek-flash"]
    assert len(inputs) == 2 and "inside initial window" in inputs[0] and "second candidate" in inputs[1]
    assert not any("outside first window" in t or "no history file" in t or "outbound alone" in t for t in inputs)
    h.command("off")
    h.now += 3 * 86400
    # Created during the pause with an archive time within the original backfill window.
    h.session("late-import", [msg("user", "within first window", recent + 10)])
    h.on()
    h.run()
    assert h.prefs.start_time() == start
    tail = [text for model, text, _ in h.sent[len(inputs) + 1 :] if model == "deepseek-flash"]
    assert len(tail) == 2 and any("within first window" in t for t in tail)
    assert any("recently saved session" in t for t in tail) and all("outside first window" not in t for t in tail)


def test_resumed_open_tool_turn_retains_only_disclosure_class(wiki_home):
    h = wiki_home
    start = h.now - 3600
    h.session(
        messages=[
            msg("user", "old owner", start),
            msg(
                "assistant",
                "",
                start + 1,
                tool_calls=[
                    call("read_file", {"path": "accounts/.env"}, "sensitive-call"),
                    call("read_file", {"path": "notes.txt"}, "public-call"),
                ],
            ),
        ]
    )
    h.on()
    h.run()
    row = h.rows("SELECT checkpoint FROM wiki_digests")[0]["checkpoint"]
    assert "accounts/.env" not in row and "notes.txt" not in row and "old owner" not in row
    h.session(
        messages=[
            msg("tool", "protected result", start + 2, tool_call_id="sensitive-call"),
            msg("tool", "ordinary continuation", start + 3, tool_call_id="public-call"),
            msg("assistant", "step completed", start + 4),
            msg("user", "next owner", start + 5),
        ],
        append=True,
    )
    h.run()
    text = h.sent[-1][1]
    assert "next owner" in text and "ordinary continuation" in text
    assert "old owner" not in text and "protected result" not in text


def test_merge_quota_includes_retries_resets_next_day_without_notice(wiki_home, monkeypatch):
    h = wiki_home
    h.session()
    h.on()
    monkeypatch.setitem(LIMIT, "merge", 2)

    def unavailable(req, packet):
        if packet["model"] == "gpt-6.2-sol":
            return httpx.Response(503)
        return h.answer(req, packet)

    h.handler = unavailable
    h.run()
    assert h.writer.pause == "merge_daily_limit" and len(h.sent) == 3 and not h.notices
    assert len(h.writer.storage.pending()) == 1 and "merge_daily_limit" in h.command()
    h.writer = h.new_writer()
    h.run(manual=True)
    assert len(h.sent) == 3
    h.now += 86400
    h.handler = h.answer
    h.run(manual=True)
    assert len(h.sent) == 4 and len(h.notices) == 1


@pytest.mark.parametrize(
    "finish,wire_limit",
    [("length", False), ("content_filter", False), ("length", True)],
    ids=["model_limit", "content_filter", "bounded_reader"],
)
def test_truncation_and_unreadable_envelopes_are_not_retried(wiki_home, finish, wire_limit):
    h = wiki_home
    h.session()
    h.on()
    h.handler = lambda *_: httpx.Response(
        200, json={"choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": ""}}]}
    )
    if wire_limit:
        h.handler = lambda *_: httpx.Response(200, content=b"x" * (RESPONSE_BYTES + 1))
    h.run()
    info = h.writer.storage.summary(local_day(h.now))
    assert len(h.sent) == 1 and info["last_error"]["error"] == ("invalid_response" if wire_limit else "truncated")
    assert bool(info["backoffs"]["digest"]) == wire_limit
    h.session("http-error")  # An independent block exercises provider error sanitization.
    h.handler = lambda *_: httpx.Response(
        400,
        json={"error": {"type": "fixture-key-value", "code": "free text with spaces", "message": "sensitive response"}},
    )
    h.run(manual=True)
    assert h.writer.storage.summary(local_day(h.now))["last_error"] == {"error": "http_error", "code": "400"}
    assert not h.rows("SELECT id FROM wiki_digests")
