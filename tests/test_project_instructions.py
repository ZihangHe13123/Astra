import asyncio
from types import SimpleNamespace

import pytest

from agent.runtime.context_compressor import (
    COMPRESSION_RECAP_PREFIX,
    ContextCompressor,
    SUMMARY_PREFIX,
)
from agent.runtime.hooks import HookRegistry
from agent.runtime.project_instructions import ProjectInstructions
from agent.runtime.react import ReActAgent
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry


def test_project_instructions_layer_agents_and_match_path_rules(tmp_path):
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "packages" / "api"
    nested.mkdir(parents=True)
    (tmp_path / "AGENTS.md").write_text("root rule", encoding="utf-8")
    (nested / "AGENTS.md").write_text("nested ordinary", encoding="utf-8")
    (nested / "AGENTS.override.md").write_text("nested override", encoding="utf-8")
    rules = tmp_path / ".astra" / "rules"
    rules.mkdir(parents=True)
    (rules / "python.md").write_text(
        "---\npaths:\n  - packages/api/**/*.py\n---\nRun API contract tests.",
        encoding="utf-8",
    )
    assert ProjectInstructions._parse_rule(rules / "python.md", 32_000) is not None

    instructions = ProjectInstructions(nested, trusted=True)

    assert "root rule" in instructions.base_prompt
    assert "nested override" in instructions.base_prompt
    assert "nested ordinary" not in instructions.base_prompt
    assert "Run API contract tests" in instructions.rules_for({"packages/api/routes/user.py"}), instructions.rules
    assert instructions.rules_for({"packages/web/page.tsx"}) == ""


def test_path_rule_keeps_leading_dot_directory_name(tmp_path):
    rules = tmp_path / ".astra" / "rules"
    rules.mkdir(parents=True)
    (rules / "github.md").write_text(
        "---\npaths: [.github/**/*.yml]\n---\nValidate workflows.",
        encoding="utf-8",
    )
    instructions = ProjectInstructions(tmp_path, trusted=True)
    assert "Validate workflows" in instructions.rules_for({".github/workflows/ci.yml"})
    assert "Validate workflows" in instructions.rules_for({str(tmp_path / ".github/workflows/ci.yml")})
    assert not instructions.rules_for({str(tmp_path.parent / ".github/workflows/ci.yml")})
    assert not instructions.rules_for({"github/workflows/ci.yml"})


@pytest.mark.parametrize(("pattern", "target"), [
    ("**/*.py", "main.py"),
    ("src/**/*.py", "src/app.py"),
    ("src/**/test/**/*.py", "src/test/check.py"),
    ("src/**/test/**/*.py", "src/one/two/test/check.py"),
    ("src/**/test/**/*.py", "src/test/sub/check.py"),
    (".github/**/*.yml", ".github/ci.yml"),
])
def test_path_rules_allow_zero_directory_segments_and_announce_once(tmp_path, pattern, target):
    rules = tmp_path / ".astra" / "rules"
    rules.mkdir(parents=True)
    (rules / "check.md").write_text(f"---\npaths: [{pattern}]\n---\nCheck this file.", encoding="utf-8")
    guidance = ProjectInstructions(tmp_path, trusted=True)
    assert not guidance.rules_for({"../" + target, target.upper()})
    assert not ProjectInstructions(tmp_path, trusted=False).rules_for({target})
    assert "Check this file." in guidance.discover_tool_call({"path": target}, tool_name="read_file")
    assert not guidance.discover_tool_call({"path": target}, tool_name="read_file")


def test_path_rules_keep_existing_simple_wildcards_and_literal_double_stars(tmp_path):
    rules = tmp_path / ".astra" / "rules"
    rules.mkdir(parents=True)
    (rules / "plain.md").write_text("---\npaths: [*.py]\n---\nPlain rule.", encoding="utf-8")
    (rules / "prefix.md").write_text("---\npaths: [src**/run.py]\n---\nPrefix rule.", encoding="utf-8")
    guidance = ProjectInstructions(tmp_path, trusted=True)
    assert "Plain rule." in guidance.rules_for({"nested/run.py"})
    assert "Prefix rule." not in guidance.rules_for({"run.py"})


def test_discovery_deduplicates_rule_inputs_inside_the_project(tmp_path):
    root = tmp_path / "project"
    area = root / "Area"
    area.mkdir(parents=True)
    (root / ".git").mkdir()
    rules = root / ".astra" / "rules"
    rules.mkdir(parents=True)
    (rules / "example.md").write_text("---\npaths: [Area/Mixed.py]\n---\nMatch once.", encoding="utf-8")
    instructions = ProjectInstructions(area, trusted=True)
    paths = set()
    instructions.discover({"./Mixed.py", str(area / "Mixed.py"), "../Area/Mixed.py",
                           str(tmp_path / "Mixed.py")}, rule_paths=paths)
    assert paths == {"Area/Mixed.py"}
    assert instructions.rules_for(paths).count("Match once.") == 1
    assert not instructions.rules_for({"Area/mixed.py"})


def test_project_instruction_budget_is_bounded(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "AGENTS.md").write_text("X" * 10_000, encoding="utf-8")
    instructions = ProjectInstructions(tmp_path, max_bytes=256, trusted=True)
    assert len(instructions.base_prompt.encode("utf-8")) < 512


def test_shell_result_survives_compound_home_cd(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text("home project rule", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    registry = ToolRegistry()
    registry.register(ToolDef(
        "execute_shell", "Fixture for a completed shell call",
        {"type": "object", "properties": {"command": {"type": "string"}}},
        lambda command: "shell completed",
    ))
    agent = ReActAgent("agent", SimpleNamespace(config=SimpleNamespace(model="test")), registry)
    guidance = ProjectInstructions(tmp_path, trusted=True)
    agent._project_instructions = guidance

    event = asyncio.run(agent._execute_tool_call({
        "id": "shell-1", "name": "execute_shell", "arguments": '{"command":"cd ~; pwd"}',
    }))

    assert event["error"] == ""
    assert event["output"] == "shell completed"
    assert "home project rule" in guidance.discovered_prompt


def test_worker_path_hints_preserve_quoted_semicolon_and_skip_unknown_home(tmp_path):
    nested = tmp_path / "pkg;tools"
    nested.mkdir()
    (nested / "AGENTS.md").write_text("package rule", encoding="utf-8")
    guidance = ProjectInstructions(tmp_path, trusted=True)
    result = guidance.discover_tool_call({
        "command": 'pushd "pkg;tools"; pwd',
        "paths": ["~astra-nonexistent-project-hint/file"],
    })
    assert "package rule" in result


def test_active_skill_contract_reloads_current_skill_file(tmp_path):
    store = SkillStore(tmp_path / "skills")
    store.create("review", "---\nname: review\ndescription: Review code\n---\nFirst contract")
    agent = ReActAgent(
        "agent",
        SimpleNamespace(config=SimpleNamespace(model="test")),
        ToolRegistry(),
        skill_store=store,
    )
    agent._active_skill_names.add("review")
    first = agent._active_skill_contract()
    store.patch("review", "First contract", "Updated contract")
    second = agent._active_skill_contract()
    assert "First contract" in first
    assert "Updated contract" in second
    assert first != second


def test_compaction_dispatches_pre_and_post_hooks():
    class LLM:
        async def chat_limited(self, *_args, **_kwargs):
            return {"content": "## Active Task\ncontinue\n## Critical Context\nnone"}

    hooks = HookRegistry()
    events = []
    hooks.on_pre_compact(lambda event: events.append(("pre", event)))
    hooks.on_post_compact(lambda event: events.append(("post", event)))
    compressor = ContextCompressor(LLM(), tail_token_budget=1, hooks=hooks)
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "old task that should be summarized"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "current task that remains active"},
    ]
    compressed = asyncio.run(compressor.compress(messages, 1_000, force=True))
    assert not any(item.get("content") == "old answer" for item in compressed)
    assert sum(
        str(item.get("content", "")).startswith(SUMMARY_PREFIX)
        for item in compressed
    ) == 1
    assert sum(
        str(item.get("content", "")).startswith(COMPRESSION_RECAP_PREFIX)
        for item in compressed
    ) == 1
    assert [name for name, _event in events] == ["pre", "post"]
    assert events[1][1]["summary_chars"] > 0
    assert events[1][1]["messages_after"] == len(compressed)
