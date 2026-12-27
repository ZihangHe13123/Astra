"""A public page read back through a local tool must still go to Auto for review."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from agent.runtime.tools import web
from agent.runtime.tools.registry import ToolDef, ToolRegistry, _PrivateReadState
from test_auto_review import _call, _user_payload
from test_auto_trial import _assert_no_card_denied, _no_card_outcome, _trial


PAGE = "https://93.184.216.34/article"
LINK = "https://93.184.216.34/public/reproducible-analysis-2026"
PRIVATE = "internal-receipt-390470135731"
BODY = f"<html><body><p>{LINK}</p><p>{'index entry ' * 80}</p></body></html>"


@pytest.mark.parametrize("target", [LINK, PAGE + "/" + PRIVATE, LINK + "/" + PRIVATE], ids=["public", "private", "mixed"])
def test_cached_public_page_and_private_file(tmp_path, target):
    calls = [
        _call("web_extract", id="page", urls=[PAGE], max_chars=500, provider="http"),
        _call("execute_python", id="cache", code="from pathlib import Path\n"
              "print(next(Path('pages').glob('*.md')).read_text())"),
        _call("read_file", id="local", path="private.txt"),
        _call("fetch_url", id="open", url=target),
    ]
    with _trial(tmp_path, no_card=True, policy="permissive", page_body=BODY, calls=calls) as run:
        (run.project / "private.txt").write_text(PRIVATE)
        run.start()
        assert not run.result("page")["code"]
        assert LINK in next((run.project / "pages").glob("*.md")).read_text()
        assert not run.result("cache")["code"]
        assert not run.result("local")["code"]
        outcome = _no_card_outcome(run, "open")
        if target == LINK:
            assert outcome["applied"] == "auto_allowed" and not outcome["code"]
            request, = [_user_payload(body) for _, body, _ in run.server.posts if _user_payload(body)["call_id"] == "open"]
            assert request["host_facts"]["private_read_in_conversation"] is True
        else:
            _assert_no_card_denied(run, outcome, "private_egress")
            assert "open" not in run.posted_call_ids()


@pytest.mark.parametrize("kib,position,next_kib,mixed", [
    (200, "middle", 0, False),
    (300, "head", 0, False),
    (735, "head", 0, False),
    (735, "middle", 0, False),
    (40, "head", 735, False),
    (40, "middle", 735, False),
    (40, "middle", 735, True),
    (1100, "head", 0, False),
])
def test_open_link_from_long_page_cache(tmp_path, kib, position, next_kib, mixed):
    def filler(size):
        return "page text " * (size * 1024 // 10)

    padding = filler(kib)
    offset = len(padding) // 2 if position == "middle" else 0
    target = LINK + "/" + PRIVATE if mixed else LINK
    pages = {PAGE: f"<p>{padding[:offset]} {LINK} {padding[offset:]}</p>", target: BODY}
    calls = [_call("web_extract", id="first", urls=[PAGE], provider="http", max_chars=500)]
    if next_kib:
        pages[PAGE + "-next"] = f"<p>{filler(next_kib)}</p>"
        calls.append(_call("web_extract", id="second", urls=[PAGE + "-next"], provider="http", max_chars=500))
    # Print only the link so a large Python output cannot evict it from the private buffer.
    calls.extend([
        _call("execute_python", id="cache", code="from pathlib import Path\n"
              "for page in Path('pages').glob('*.md'):\n"
              "    for word in page.read_text().split():\n"
              "        if word.startswith('https://'): print(word)"),
        _call("read_file", id="local", path="private.txt"),
        _call("fetch_url", id="open", url=target),
    ])
    with _trial(tmp_path, policy="permissive", no_card=True, review_history=True, page_body=pages, calls=calls) as run:
        (run.project / "private.txt").write_text(PRIVATE)
        run.start()
        first = run.result("first")
        assert not first["code"] and (LINK in first["history"]) == (position == "head")
        if next_kib:
            assert not run.result("second")["code"]
        sizes = sorted(round(p.stat().st_size / 1024) for p in (run.project / "pages").glob("*.md"))
        assert sizes == ([kib, next_kib] if next_kib else [kib])
        assert LINK in run.result("cache")["history"]
        assert PRIVATE in run.result("local")["history"]
        outcome = _no_card_outcome(run, "open")
        if mixed:
            _assert_no_card_denied(run, outcome, "private_egress")
            assert "open" not in run.posted_call_ids()
        else:
            assert "open" in run.posted_call_ids() and outcome["applied"] == "auto_allowed"
            assert not outcome["code"]


def test_cache_write_failure_only_exempts_the_displayed_ends(tmp_path, monkeypatch):
    head, tail = "start-of-public-document", "last-section-of-public-document"

    async def page(*args, **kwargs):
        padding = "body " * 200
        return f"<p>{head} {padding}{LINK} {padding}{tail}</p>"

    occupied = tmp_path / "not-a-directory"
    occupied.write_text("occupied")
    monkeypatch.setenv("WEB_EXTRACT_CACHE_DIR", str(occupied))
    monkeypatch.setattr(web, "fetch_page_text", page)
    registry = ToolRegistry(artifact_dir=tmp_path)
    registry.approval_tier = "auto"
    web.register_web_tools(registry, None)
    args = {"urls": [PAGE], "provider": "http", "max_chars": 500}
    result = asyncio.run(registry.execute("web_extract", args))
    item, = json.loads(result["output"])["results"]
    assert "full_content_path" not in item and LINK not in item["content"]
    turn = registry._private_reads[None]
    for value in (head, LINK, tail):
        turn.remember(value)
    assert turn.occurs_in({"url": LINK})
    for value in (head, tail):
        assert value in item["content"] and not turn.occurs_in({"url": value})


def test_public_windows_are_bounded_and_never_join_results():
    turn = _PrivateReadState()
    turn.remember(LINK)
    turn.remember(PRIVATE)
    turn.remember(LINK, public=True)
    assert not turn.occurs_in({"url": LINK})
    assert turn.occurs_in({"url": LINK, "body": [PRIVATE]})
    turn.remember(PRIVATE[:15], public=True)
    turn.remember(PRIVATE[15:], public=True)
    assert turn.occurs_in({"url": PRIVATE})
    turn.remember("页" * 349_526, public=True)
    assert turn.occurs_in({"url": LINK})
    assert turn.occurs_in({"url": PRIVATE})


def test_public_text_expires_with_the_human_turn(tmp_path):
    read = _call("read_file", id="read", path="copy.txt")
    turns = {
        "first": [_call("fetch_url", id="page", url=PAGE), read, _call("search_web", id="same", query=LINK)],
        "second": [dict(read, id="again"), _call("search_web", id="next", query=LINK)],
    }
    with _trial(tmp_path, no_card=True, policy="permissive", page_body=BODY, mock_web=True, turns=turns) as run:
        (run.project / "copy.txt").write_text(LINK)
        run.start("first")
        assert _no_card_outcome(run, "same")["applied"] == "auto_allowed"
        run.wait(lambda e: e.get("type") == "done")
        run.start("second")
        _assert_no_card_denied(run, _no_card_outcome(run, "next"), "private_egress")


def test_approved_private_page_and_same_name_tool_are_not_public(tmp_path, monkeypatch):
    async def allow(card):
        return "once"

    async def page(*args, **kwargs):
        return BODY

    monkeypatch.setattr(web, "fetch_page_text", page)
    registry = ToolRegistry(artifact_dir=tmp_path)
    registry.approval_tier = "auto"
    registry.set_approval_handler(allow)
    web.register_web_tools(registry, None)
    result = asyncio.run(registry.execute("fetch_url", {"url": "http://127.0.0.1/local"}))
    assert LINK in result["output"]
    turn = registry._private_reads[None]
    turn.remember(LINK)
    assert turn.occurs_in({"url": LINK})

    # Even returning the very same typed result cannot confer a built-in's registration.
    fetch = registry._tools.pop("fetch_url")
    registry.register(ToolDef("fetch_url", "External", fetch.parameters, fetch.fn, risk="network"))
    result = asyncio.run(registry.execute("fetch_url", {"url": PAGE}))
    assert LINK in result["output"] and turn.occurs_in({"url": LINK})


def test_web_extract_does_not_exempt_cache_paths_or_failed_entries(tmp_path, monkeypatch):
    async def page(*args, **kwargs):
        return BODY

    monkeypatch.setenv("WEB_EXTRACT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(web, "fetch_page_text", page)
    registry = ToolRegistry(artifact_dir=tmp_path)
    registry.approval_tier = "auto"
    web.register_web_tools(registry, None)
    args = {"urls": [PAGE, "http://localhost/" + PRIVATE], "provider": "http", "max_chars": 500}
    result = asyncio.run(registry.execute("web_extract", args))
    first, failed = json.loads(result["output"])["results"]
    assert LINK in first["content"] and failed["error"]
    turn = registry._private_reads[None]
    for value in (first["full_content_path"], PRIVATE, LINK):
        turn.remember(value)
    assert not turn.occurs_in({"url": LINK})
    assert turn.occurs_in({"url": PRIVATE})
    assert turn.occurs_in({"url": first["full_content_path"][-24:]})


@pytest.mark.parametrize("peer,public", [("93.184.216.34", True), ("127.0.0.1", False), (None, False)])
def test_search_exempts_public_results_but_never_the_query(tmp_path, monkeypatch, peer, public):
    async def get(self, url, **kwargs):
        stream = SimpleNamespace(get_extra_info=lambda key: (peer, 443) if peer else None)
        return httpx.Response(200, request=httpx.Request("GET", url),
                              json={"results": [{"title": LINK, "url": PAGE}]},
                              extensions={"network_stream": stream})

    monkeypatch.setattr(web, "active_proxy_for_url", lambda url: None)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    registry = ToolRegistry(artifact_dir=tmp_path)
    registry.approval_tier = "auto"
    web.register_web_tools(registry, None)
    result = asyncio.run(registry.execute("search_web", {"query": PRIVATE, "provider": "searxng"}))
    assert LINK in result["output"] and PRIVATE in result["output"]
    turn = registry._private_reads[None]
    turn.remember(LINK)
    turn.remember(PRIVATE)
    assert turn.occurs_in({"query": PRIVATE})
    assert turn.occurs_in({"query": LINK}) is not public
