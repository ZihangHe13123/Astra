"""Diagnostics for background readers should not disclose the evidence they process."""

import asyncio
from datetime import datetime, timezone
import json
import logging

import httpx

from agent.runtime import memory_proposals as mp
from agent.runtime.wiki.store import iso
from test_memory_proposals import CHAT, ScriptedModel, _run, _world
from wiki_p2_support import wiki_home as wiki_home


def test_unreadable_review_logs_one_safe_retry_and_keeps_cursor(tmp_path, caplog):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    now = datetime.now(timezone.utc)
    failure = ScriptedModel("SENSITIVE_MODEL_OUTPUT")
    with caplog.at_level(logging.WARNING, logger=mp.__name__):
        assert _run(store, archive, failure, now=now).skipped
        assert _run(store, archive, failure, now=now).skipped
    assert len(failure.requests) == 1 and not store.record_store.meta("consolidation_through")
    retry = float(store.record_store.meta("consolidation_retry_at"))
    records = [r.message for r in caplog.records if r.name == mp.__name__]
    assert len(records) == 1
    assert "invalid_reply" in records[0] and "consolidation" in records[0]
    assert datetime.fromtimestamp(retry, timezone.utc).isoformat() in records[0]
    assert "SENSITIVE_MODEL_OUTPUT" not in caplog.text and CHAT[0][2] not in caplog.text
    caplog.clear()
    assert not _run(store, archive, ScriptedModel({"proposals": []}), force=True).skipped
    assert int(store.record_store.meta("consolidation_through")) == ids["u4"]
    assert "invalid_reply" not in caplog.text


def test_wiki_failures_survive_restart_and_recover_per_stage(wiki_home):
    h = wiki_home
    h.on()
    h.session()
    failed = h.now

    def fail(*_):
        raise httpx.RemoteProtocolError("PRIVATE_MODEL_OR_TRANSPORT")

    h.handler = fail
    h.run()
    h.writer = h.new_writer()
    text = h.command("status")
    assert "transport_error" in text and iso(failed) in text and "PRIVATE_MODEL_OR_TRANSPORT" not in text
    assert "已恢复" not in text
    h.now += 7200
    h.handler = lambda req, packet: h.answer(req, packet) if packet["model"] == "deepseek-flash" else httpx.Response(503)
    h.run(manual=True)
    errors = [s for s in h.command().splitlines() if "最近请求错误" in s]
    assert any("digest" in s and "transport_error" in s and "已恢复" in s and iso(failed) in s for s in errors)
    assert any("merge" in s and "http_error" in s and "已恢复" not in s for s in errors)
    h.now += 7200
    h.handler = h.answer
    h.run(manual=True)
    errors = [s for s in h.command().splitlines() if "最近请求错误" in s]
    assert len(errors) == 2 and all("已恢复" in s for s in errors)
    assert any("merge" in s and iso(h.now) in s for s in errors)


def test_manual_review_does_not_request_an_automatic_retry(tmp_path, caplog):
    store, _, _, _ = _world(tmp_path, CHAT)
    store.remember(kind="preference", summary="Prefer concise feedback")
    model = ScriptedModel("PRIVATE_BAD_REPLY")
    result = asyncio.run(mp.review_standing(store, lambda: (model, "script")))
    assert result.skipped and "standing review: invalid_reply" in caplog.text
    assert not store.record_store.meta("consolidation_retry_at")
    assert "PRIVATE_BAD_REPLY" not in caplog.text


def test_legacy_wiki_diagnostic_has_no_fabricated_time(wiki_home):
    h = wiki_home
    h.memory.record_store.set_meta("wiki_last_error", json.dumps({"error": "transport_error", "code": ""}))
    line = next(s for s in h.command().splitlines() if "transport_error" in s)
    assert "时间未知" in line and "已恢复" not in line


def test_different_stage_and_empty_scan_do_not_clear_failure(wiki_home):
    h = wiki_home
    h.on()
    h.writer.storage.fail(h.now, "connection_error", stage="merge", backoff=False)
    h.now += 600
    h.session()
    h.handler = lambda *_: {"claims": []}
    h.run()
    assert [model for model, _, _ in h.sent] == ["deepseek-flash"]
    line = next(s for s in h.command().splitlines() if "connection_error" in s)
    assert "merge" in line and "已恢复" not in line
