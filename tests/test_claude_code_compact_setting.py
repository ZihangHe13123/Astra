"""Where a Claude Code conversation compacts: the 150k default, or the claude_code_compact_tokens setting."""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from agent.cli import model_catalog, provider_connections
from agent.cli.connections import sync_context_budget
from agent.runtime.llm import LLMConfig
from tests.test_compaction_prefix_replay import RecordingLLM, run_conversation


def _write_settings(tmp_path, monkeypatch, value=None, *, raw=None):
    path = tmp_path / "settings.json"
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    elif value is not None:
        path.write_text(json.dumps({"selected_model": "claude-code::opus",
                                    provider_connections.CLAUDE_CODE_COMPACT_SETTING: value}), encoding="utf-8")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(path))
    return path


def _lines_by_model() -> dict[str, int]:
    """Each Claude Code model's compaction line, through the connection profile and the live catalog."""
    provider_id, record = provider_connections.connection_record("claude-code")
    profile = provider_connections.record_profile(provider_id, record)
    catalog = asyncio.run(model_catalog.discover_endpoint(
        model_catalog.ProviderEndpoint(provider_id, profile.provider_label, profile, inferred=True), force=True))
    lines = {}
    for entry in catalog.entries:
        config = LLMConfig(model=entry.model_id, provider="claude-code", max_tokens=32_000)
        window = SimpleNamespace(llm=SimpleNamespace(config=config), context=SimpleNamespace(max_prompt_tokens=1))
        lines[entry.model_id] = sync_context_budget(window, entry.profile)
    return lines


def test_without_the_setting_claude_code_keeps_its_150k_line(tmp_path, monkeypatch):
    _write_settings(tmp_path, monkeypatch)
    assert provider_connections.claude_code_compact_tokens() is None
    assert _lines_by_model() == {"fable": 150_000, "opus": 150_000, "sonnet": 150_000, "haiku": 100_000}


def test_the_setting_moves_the_line_and_half_the_window_still_caps_it(tmp_path, monkeypatch):
    _write_settings(tmp_path, monkeypatch, 300_000)
    assert provider_connections.claude_code_compact_tokens() == 300_000
    # Haiku's 200K window keeps its half: the setting may not push it to the edge of the window.
    assert _lines_by_model() == {"fable": 300_000, "opus": 300_000, "sonnet": 300_000, "haiku": 100_000}


@pytest.mark.parametrize("value", ["300000", 300_000.5, True, 10_000, 2_000_000, None, [300_000]])
def test_a_value_outside_the_rule_is_ignored_with_a_warning(tmp_path, monkeypatch, caplog, value):
    _write_settings(tmp_path, monkeypatch, raw=json.dumps({provider_connections.CLAUDE_CODE_COMPACT_SETTING: value}))
    with caplog.at_level(logging.WARNING, logger="agent.cli.provider_connections"):
        assert provider_connections.claude_code_compact_tokens() is None
    assert any(provider_connections.CLAUDE_CODE_COMPACT_SETTING in record.getMessage() for record in caplog.records)
    assert _lines_by_model()["opus"] == 150_000


@pytest.mark.parametrize("raw", ["", "{not json", "[1, 2]"])
def test_an_unreadable_settings_file_keeps_the_default(tmp_path, monkeypatch, raw):
    _write_settings(tmp_path, monkeypatch, raw=raw)
    assert provider_connections.claude_code_compact_tokens() is None
    assert _lines_by_model()["opus"] == 150_000


def test_a_compaction_logs_its_sizes_and_provider_but_no_conversation_text(caplog):
    llm = RecordingLLM()
    llm.config = SimpleNamespace(provider="claude-code")
    agent = run_conversation(llm)
    agent.context.max_prompt_tokens = 300_000
    messages_before = len(agent.context.messages)

    with caplog.at_level(logging.INFO, logger="agent.runtime.context"):
        asyncio.run(agent.context.compress_if_needed(force=True))

    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("context compaction")]
    assert len(lines) == 1, lines
    line = lines[0]
    report = agent.context._last_compaction_report
    assert line.startswith("context compaction completed:")
    assert "provider=claude-code" in line and "trigger=forced" in line and "line=300000" in line
    assert f"tokens {report['tokens_before']} -> {report['tokens_after']}" in line
    assert f"messages {messages_before} -> {len(agent.context.messages)}" in line
    assert "method=summary" in line
    # Sizes only: nothing the person or the model wrote reaches the log.
    for text in ("storage", "notes folder", "Verify the copy", "Verification passed"):
        assert text not in line
