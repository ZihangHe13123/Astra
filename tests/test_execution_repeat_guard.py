"""A completed command can fail before a later step creates its input."""
import asyncio
import json
import os

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.react import REPEATED_CALLS_PER_TURN, ReActAgent
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox
from tests.test_tool_result_signals import _ScriptedLLM


def _shell(command):
    return "execute_shell", json.dumps({"command": command, "foreground_yield_ms": 0})


def _python(code):
    return "execute_python", json.dumps({"code": code, "foreground_yield_ms": 0})


def _run(workspace, calls):
    async def scenario():
        sandbox = LocalSandbox(workdir=str(workspace), timeout=6)
        try:
            tools = ToolRegistry()
            register_code_tools(tools, sandbox)

            async def allow_once(request):
                return "once"

            tools.set_approval_handler(allow_once)
            model = _ScriptedLLM(calls)
            agent = ReActAgent("agent", model, tools, max_iterations=len(calls)+2)
            events = [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("Check the build log")]))]
            results = [m for m in agent.context.messages if m["role"] == "tool"]
            return events, results, agent.context.messages[-1]
        finally:
            await sandbox.close()

    return asyncio.run(scenario())


_READ = _shell("type build.log" if os.name == "nt" else "cat build.log")


@pytest.mark.parametrize("read,create", [
    (_READ, _shell("echo verified > build.log")),
    (_READ, _python("from pathlib import Path; Path('build.log').write_text('verified')")),
    (_python("print(open('build.log').read())"), _shell("echo verified > build.log")),
])
def test_repeat_after_a_command_creates_the_missing_file(tmp_path, read, create):
    events, results, last = _run(tmp_path, [read, create, read])
    assert (tmp_path / "build.log").read_text().strip() == "verified"
    assert [r["tool_call_id"] for r in results] == ["call-1", "call-2", "call-3"]
    assert "verified" not in results[0]["content"] and "verified" in results[2]["content"]
    assert not any(e.get("code") == "repeated_tool_call" for e in events)
    assert (last["role"], last["content"]) == ("assistant", "done")


def test_identical_failed_commands_still_hit_the_turn_limit(tmp_path):
    events, results, _ = _run(tmp_path, [_READ] * (REPEATED_CALLS_PER_TURN + 2))
    assert len(results) == REPEATED_CALLS_PER_TURN
    assert any(e.get("code") in {"repeated_tool_call", "tool_circuit"} for e in events)


@pytest.mark.parametrize("reason", ["overall_timeout", "outcome_unknown", "invalid_input"])
def test_error_without_completed_execution_keeps_the_original_stop_rule(reason):
    assert ReActAgent._is_deterministic_tool_error(
        "No such file", {"name": "execute_shell", "error_type": reason, "outcome_unknown": reason == "outcome_unknown"},
    )


@pytest.mark.parametrize("status,exit_code,unknown", [
    ("timed_out", -1, False),
    ("completed", -9, False),
    ("completed", 1, True),
    ("unknown", None, True),
])
def test_interrupted_or_uncertain_execution_is_not_a_normal_nonzero_exit(status, exit_code, unknown):
    event = {"name": "execute_shell", "execution": {"status": status, "exit_code": exit_code},
             "outcome_unknown": unknown}
    assert ReActAgent._is_deterministic_tool_error("No such file", event)
