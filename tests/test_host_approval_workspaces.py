"""A standing rule for a host action is specific to where the code will run."""

import asyncio
import hashlib
import json
import sys

import pytest

from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.grants import AllowRules, rule_key
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox
from agent.ui import approval_rules

SHOW_COMMAND = f'"{sys.executable}" show.py'


@pytest.fixture
def projects(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    projects = [tmp_path / folder / "same name" for folder in ("a", "b")]
    for number, project in enumerate(projects):
        project.mkdir(parents=True)
        (project / "show.py").write_text(f"print('project-{number}')\n", encoding="utf-8")
    return settings, *projects


def run_host(settings, workdir, tool, args, decision):
    registry = ToolRegistry()
    register_code_tools(registry, LocalSandbox(workdir=str(workdir)))
    registry.grants.rules = AllowRules(settings)
    registry.rule_advisor = lambda key: True
    cards = []

    async def choose(card):
        cards.append(card)
        return decision

    registry.set_approval_handler(choose)
    result = asyncio.run(registry.execute(tool, {**args, "foreground_yield_ms": 0}))
    return result, cards


@pytest.mark.parametrize("tool,args", [
    ("execute_shell", {"command": SHOW_COMMAND}),
    ("execute_python", {"code": "from pathlib import Path\nprint(Path('show.py').read_text())"}),
])
def test_standing_host_grant_follows_project_across_restart(projects, tool, args, capsys):
    settings, a, b = projects
    first, [approval] = run_host(settings, a, tool, args, "always")
    assert "always" in approval["choices"]
    assert "project-0" in first["output"], first
    denied, asked = run_host(settings, b, tool, args, "deny")
    assert denied.get("code") == "approval_denied", (denied, asked)
    assert len(asked) == 1 and asked[0]["grant_key"] != approval["grant_key"]
    repeated, asked = run_host(settings, a / ".." / a.name, tool, args, "deny")
    assert not asked and "project-0" in repeated["output"]
    assert approval_rules.main(["list"]) == 0
    [rule] = json.loads(capsys.readouterr().out)["rules"]
    assert rule["key"] == approval["grant_key"] and str(a.resolve()) in rule["label"]
    assert approval_rules.main(["remove", rule["key"]]) == 0
    refused, asked = run_host(settings, a, tool, args, "deny")
    assert asked and refused["code"] == "approval_denied"


def test_legacy_unscoped_rule_requires_fresh_consent(projects):
    settings, a, _ = projects
    digest = hashlib.sha256(SHOW_COMMAND.encode()).hexdigest()
    old = rule_key("execute_shell", {"scope": f"host-execution:shell:auto:{digest}"})
    AllowRules(settings).add(old, label="legacy", tool="execute_shell")
    result, asked = run_host(settings, a, "execute_shell", {"command": SHOW_COMMAND}, "deny")
    assert asked and result["code"] == "approval_denied"
    assert asked[0]["grant_key"] != old


@pytest.mark.skipif(sys.platform != "darwin", reason="live macOS persistent Bash directory")
def test_persistent_bash_grant_tracks_the_directory_after_cd(projects):
    settings, a, _ = projects
    (a / "sub").mkdir()
    sandbox = LocalSandbox(workdir=str(a))
    registry = ToolRegistry()
    register_code_tools(registry, sandbox)
    registry.grants.rules = AllowRules(settings)
    registry.rule_advisor = lambda key: True
    asked = []

    async def choose(card):
        asked.append(card)
        return "always" if len(asked) == 1 else "once" if len(asked) == 2 else "deny"

    async def scenario():
        registry.set_approval_handler(choose)
        try:
            first = await registry.execute("bash", {"command": "pwd"})
            assert not first["error"], first
            assert not (await registry.execute("bash", {"command": "cd sub"}))["error"]
            denied = await registry.execute("bash", {"command": "pwd"})
            assert denied.get("code") == "approval_denied", denied
            assert len(asked) == 3 and asked[2]["grant_key"] != asked[0]["grant_key"]
        finally:
            sandbox.close_persistent_bash()

    asyncio.run(scenario())
