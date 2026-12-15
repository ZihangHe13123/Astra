"""Prompt directory limits, scope, and the standing-memory projection."""

from pathlib import Path

import pytest

from agent.runtime.local_mode import load_local_mode
from agent.runtime.minimal_mode import MinimalModeController
from agent.runtime.react import ReActAgent
from agent.runtime.runtime_context_projection import STANDING_MEMORY_MARKER
from agent.runtime.tools.registry import ToolRegistry
from test_standing_memory_projection import RecordingLLM, _text, _turn
from wiki_p2_support import wiki_home as wiki_home
from wiki_p3_support import write_pages


def test_no_wiki_bytes_until_a_page_can_be_listed(wiki_home):
    h = wiki_home
    store = h.memory
    assert store.format_core_prompt() == store.format_prompt("session") == ""
    store.add_core("user", "Synthetic user preference")
    before = store.format_core_prompt(), store.format_prompt("session")
    write_pages(h, evidence=("external",))
    write_pages(h, key="other", titles=("Assistant research",), evidence=("assistant",))
    assert (store.format_core_prompt(), store.format_prompt("session")) == before


@pytest.mark.parametrize(("summary", "expected", "omitted"), [("Short", 15, 2), ("Long " * 29 + "last", 6, 11)])
def test_directory_limits_count_all_unlisted_pages(wiki_home, monkeypatch, summary, expected, omitted):
    from agent.runtime import memory_records

    monkeypatch.setattr(memory_records, "_now", lambda: "2025-10-07T00:00:00+00:00")
    h = wiki_home
    for offset in (0, 8):
        write_pages(h, key=f"group-{offset}", titles=tuple(f"Page {n}" for n in range(offset, offset + 8)), summary=summary)
    write_pages(h, key="external", titles=("External page",), evidence=("external",))
    lines = h.memory.format_core_prompt().splitlines()
    rows = [line for line in lines if line.startswith("- #p")]
    assert len(rows) == expected and sum(map(len, rows)) <= 1200
    assert [r.split()[1] for r in rows] == [f"#p{n}" for n in range(1, expected + 1)]
    if expected < 15:
        assert 1200 - sum(map(len, rows)) < min(map(len, rows))
    assert f'({omitted} more pages are not listed; memory(action="search") finds them.)' in lines
    assert "External page" not in "\n".join(lines)


def test_workspace_a_to_b_to_a_and_page_change_only(wiki_home):
    h = wiki_home
    a, b = "/synthetic/A", "/synthetic/B"
    write_pages(h, key="a-scope", titles=("A only <fixture>",), workspace=a, project=True)
    write_pages(h, key="b-scope", titles=("B only",), workspace=b, project=True)
    write_pages(h, key="global", titles=("Shared",))
    first = h.memory.format_core_prompt(a)
    middle = h.memory.format_core_prompt(b)
    assert "A only &lt;fixture&gt;" in first and "B only" not in first
    assert "B only" in middle and "A only" not in middle
    assert first.index("#p1") < first.index("#p3") and middle.index("#p2") < middle.index("#p3")
    assert h.memory.format_core_prompt(a) == first == h.memory.format_core_prompt(a)
    assert "<wiki-pages>" in h.memory.format_prompt("session", a)


def test_wiki_directory_change_appends_one_standing_snapshot_without_mutating_the_prefix(wiki_home):
    h = wiki_home
    model = RecordingLLM()
    agent = ReActAgent("wiki-test", model, ToolRegistry(), system_prompt="fixture", memory_store=h.memory)
    agent.context.set_session(str(h.root / "projection.json"))
    h.memory.add_core("user", "Retain this synthetic preference")
    _turn(agent, "First question")
    first = model.requests[-1]
    write_pages(h)
    _turn(agent, "Second question")
    after = model.requests[-1]
    assert after[:len(first)] == first
    standing = [_text(m) for m in after if _text(m).startswith(STANDING_MEMORY_MARKER)]
    assert len(standing) == 2 and "<wiki-pages>" not in standing[0] and "#p1" in standing[1]
    _turn(agent, "Third question")
    final = model.requests[-1]
    assert final[:len(after)] == after and sum("<wiki-pages>" in _text(m) for m in final) == 1


@pytest.mark.parametrize("mode", ["minimal", "local"])
def test_restricted_modes_send_no_directory(wiki_home, mode, monkeypatch):
    h = wiki_home
    write_pages(h)
    model = RecordingLLM()
    agent = ReActAgent("wiki-test", model, ToolRegistry(), system_prompt="fixture", memory_store=h.memory)
    agent.context.set_session(str(h.root / "work.json"))
    if mode == "local":
        monkeypatch.setenv("ASTRA_LOCAL_MODE_FILE", str(Path(__file__).parent / "fixtures/local_mode.py"))
        ctl = load_local_mode(agent)
    else:
        ctl = MinimalModeController(agent)
    assert ctl.enter(h.root / "restricted.json")
    try:
        _turn(agent, "Mode fixture")
        assert model.requests and all("<wiki-pages>" not in _text(m) for m in model.requests[-1])
    finally:
        ctl.leave()
