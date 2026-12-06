import json

import pytest

from agent.runtime.tools.disclosure import CALL_TOOL
from agent.runtime.tools.memory import outside_content
from agent.runtime.tools.registry import ToolDef, ToolRegistry


@pytest.fixture
def registry(tmp_path):
    tools = ToolRegistry(artifact_dir=tmp_path / "results")
    for name, group in (("browser_probe", "browser"), ("panel_probe", "conclave"),
                        ("web_probe", "web"), ("read_file", "files")):
        tools.register(ToolDef(name, "Fixture tool", {"type": "object"}, lambda: "ok", group=group))
    return tools


def turn_with_call(name, arguments):
    return [
        {"role": "user", "content": "Read the fixture."},
        {"role": "assistant", "tool_calls": [
            {"id": "read", "type": "function", "function": {"name": name, "arguments": arguments}},
        ]},
    ]


@pytest.mark.parametrize(("name", "arguments", "source"), [
    (CALL_TOOL, json.dumps({"name": "browser_probe", "arguments": {}}), "browser_probe"),
    (CALL_TOOL, {"name": "browser_probe", "arguments": {}}, "browser_probe"),
    (CALL_TOOL, {"name": "mcp__demo__fetch"}, "mcp__demo__fetch"),
    ("panel_probe", "{}", "panel_probe"),
], ids=["browser-json", "browser-object", "mcp", "conclave"])
def test_external_tool_is_recognized(registry, name, arguments, source):
    assert outside_content(turn_with_call(name, arguments), registry) == f"the {source} tool"


def test_dispatched_local_tool(registry):
    assert outside_content(turn_with_call(CALL_TOOL, {"name": "read_file"}), registry) == ""


def test_invalid_or_missing_dispatch_target(registry):
    for arguments in ("{", "[]", {}, {"arguments": {"name": "browser_probe"}}):
        assert outside_content(turn_with_call(CALL_TOOL, arguments), registry) == ""


def test_direct_web_call_and_delivered_message(registry):
    assert outside_content(turn_with_call("web_probe", "{}"), registry) == "the web_probe tool"
    delivered = [{"role": "user", "content": "Read the fixture."},
                 {"role": "user", "content": "Fixture report.", "provenance": "delegate"}]
    assert outside_content(delivered, registry)


def test_dispatch_in_a_previous_turn(registry):
    messages = turn_with_call(CALL_TOOL, {"name": "browser_probe"})
    messages.append({"role": "user", "content": "A new request."})
    assert outside_content(messages, registry) == ""
