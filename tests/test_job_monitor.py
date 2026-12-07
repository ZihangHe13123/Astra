import asyncio
import json

import pytest

from agent.runtime.jobs.monitor import evidence, read_source, selected_text, source_settings
from agent.runtime.jobs.store import JobStore
from agent.runtime.tools.jobs import register_jobs_tool
from agent.runtime.tools.registry import ToolRegistry


def test_json_selection_and_changes_beyond_the_excerpt():
    text = '{"x/y":{"~z":[{"b":2,"a":"一"}]}}'
    assert selected_text(text, "/x~1y/~0z/0") == '{"a":"一","b":2}'
    assert selected_text('{"c":1,"b":2}', "") == selected_text('{ "b": 2, "c": 1}', "")
    assert selected_text("body\r\n", "") == "body\n"
    previous = "a" * 17000
    excerpt = json.loads(evidence({"url": "https://example.org", "pointer": ""}, previous, previous+"changed").split("\n")[-1])
    assert excerpt["offset_chars"] > 0 and excerpt["current_excerpt"].endswith("changed")
    for pointer in ("/missing", "/x~1y/~0z/01", "/x~1y/~0z/3"):
        with pytest.raises(ValueError):
            selected_text(text, pointer)
    for url, pointer in (("file:///status", ""), ("https://u:p@example.org", ""), ("", "/x"),
                         ("https://example.org", "/bad~2")):
        with pytest.raises(ValueError):
            source_settings(url, pointer, kind="check", event=False)


def test_baselines_are_scoped_to_the_job_and_edited_source_revision(tmp_path):
    store = JobStore(tmp_path)
    url, pointer = "https://example.org/releases", "/tag"
    settings = dict(name="release", prompt="check", original_request="watch it", workdir=tmp_path,
                    interval_seconds=3600, next_at=3600, now=0, monitor_url=url, monitor_pointer=pointer)
    job = store.add(**settings)
    with pytest.raises(ValueError):
        store.add(**settings, kind="reminder")
    jid, revision = job["id"], job["spec"]["monitor_revision"]
    other = store.add(**settings)
    old = store.claim_due(manual_job=jid)
    store.update(jid, request="change field", monitor_pointer="/build")
    latest = store.update(jid, request="back to tag", monitor_pointer=pointer)["spec"]["monitor_revision"]
    assert latest != revision
    assert store.finish(old["id"], "completed", monitor_content="v1")
    assert store.monitor_baseline(jid, latest) is None
    run = store.claim_due(manual_job=jid)
    assert store.finish(run["id"], "completed", monitor_content="")
    assert not store.finish(run["id"], "completed", monitor_content="poison")
    assert JobStore(tmp_path).monitor_baseline(jid, latest) == ""
    assert store.monitor_baseline(other["id"], other["spec"]["monitor_revision"]) is None


def test_monitor_uses_only_public_sources_even_with_an_interactive_private_origin_grant():
    from agent.runtime.public_fetch import private_url_origins
    url = "http://127.0.0.1:8080"
    token = private_url_origins.set(frozenset({url}))
    try:
        with pytest.raises(ValueError, match="Private page target"):
            asyncio.run(read_source({"url": url, "pointer": ""}))
        assert private_url_origins.get() == frozenset({url})
    finally:
        private_url_origins.reset(token)


def test_jobs_approval_names_the_actual_source_and_selected_field(tmp_path):
    registry = ToolRegistry()
    cards = []

    async def approve(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(approve)
    register_jobs_tool(registry, home=tmp_path, workdir=lambda: tmp_path,
                       request=lambda: "Watch the release tag", model_key=lambda: "fixture")
    url = "https://example.org/release"
    def invoke(**args):
        return json.loads(asyncio.run(registry.execute("jobs", args))["output"])
    job = invoke(action="add", name="Release", prompt="Report it", every_minutes=60,
                 monitor_url=url, monitor_pointer="/tag")["job"]
    assert url in cards[-1]["target"] and "/tag" in cards[-1]["target"]
    assert job["monitor"]["pointer"] == "/tag"
    invoke(action="update", job_id=job["job_id"], monitor_pointer="/build")
    assert url in cards[-1]["target"] and "/build" in cards[-1]["target"]
    assert "/tag" not in cards[-1]["target"]
