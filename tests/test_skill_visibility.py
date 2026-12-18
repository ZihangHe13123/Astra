"""Skill lifecycle through maintenance commands and ordinary model turns."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from agent.cli.skill_commands import execute_skill_command
from agent.runtime.react import ReActAgent
from agent.runtime.skill_curation import SkillCurator
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skills import SkillStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import action as decision, skill
from test_skill_inventory import snapshot
from test_tool_disclosure import ScriptedLLM, calls, names, reply


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    store = SkillStore(tmp_path / "state/skills")
    store.create("report-export", skill("report-export", "Export any report."), "user")
    store.create("label-printer", skill("label-printer", "PRINT_V2").replace(
        "Debug a reusable failure", "Windows 条码打印机校准和色带检查"), "learned")
    store.write_file("label-printer", "references/sample.md", "SECRET_ATTACHMENT")
    learned = LearnedSkills(store)
    learned.manage("create", "local-guide", content=skill("local-guide", "Local method."))
    return store


def confirm(store, *args, agent=None):
    preview, error = execute_skill_command(store, list(args), agent=agent)
    assert not error and "--confirm " in preview, (preview, error)
    return [*args, "--confirm", preview.split("--confirm ")[-1].split()[0]]


def change(store, *args, agent=None):
    output, error = execute_skill_command(store, confirm(store, *args, agent=agent), agent=agent)
    assert not error, error
    return output


def test_scoped_bulk_changes_leave_content_and_frozen_prefix_intact(library, tmp_path):
    store = library
    agent = ReActAgent("test", SimpleNamespace(), ToolRegistry(), skill_store=store)
    agent._ensure_session_guidance()
    original = store.catalog_prompt()
    before = snapshot(store.root.parent)
    selected = ("report-export", "label-printer")
    command = confirm(store, "dormant", *selected, agent=agent)
    assert snapshot(store.root.parent) == before
    assert execute_skill_command(store, ["archive", *command[1:]], agent=agent)[1]
    assert execute_skill_command(store, ["dormant", "astra-core"])[1]
    assert execute_skill_command(store, ["dormant", "missing", *selected])[1]
    assert store.catalog_prompt() == original
    assert not execute_skill_command(store, command, agent=agent)[1]
    repeated, error = execute_skill_command(store, ["dormant", *selected], agent=agent)
    assert not error and "No changes needed" in repeated and "--confirm" not in repeated
    assert agent.context.guidance_snapshot["catalog"] == original
    assert agent.guidance_status()["pending"]["skills"]
    shorter = SkillStore(store.root).catalog_prompt()
    assert len(shorter) < len(original) and "local-guide" in shorter
    assert all(name not in shorter for name in selected)
    assert "label-printer" in store.catalog_prompt(workspace=tmp_path / "other")
    agent.refresh_session_guidance()
    assert agent.context.guidance_snapshot["catalog"] == shorter
    assert "PRINT_V2" in store.view("label-printer")
    change(store, "restore", "report-export")
    assert "report-export" in store.catalog_prompt() and "label-printer" not in store.catalog_prompt()
    change(store, "archive", *selected)
    change(store, "restore", *selected)
    assert store.catalog_prompt() == original
    assert all((store.root.parent / path).read_bytes() == data for path, (data, _) in before.items())


@pytest.mark.parametrize("mode", ["full", "deferred"])
def test_specialist_found_by_query_survives_compaction_for_one_task(library, monkeypatch, mode):
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", mode)
    store = library
    change(store, "dormant", "label-printer")
    registry = ToolRegistry()
    register_skill_tools(registry, store)

    class Searcher(ScriptedLLM):
        async def chat_stream(self, messages, tools):
            self.calls.append((messages, tools))
            available = names(tools)
            latest = messages[-1]
            if latest["role"] == "user":
                if len(self.calls) > 1:
                    yield {"type": "done", "content": "done", "usage": None}
                elif "skills_list" in available:
                    yield calls(("search", "skills_list", {"query": "打印机校准"}))
                else:
                    yield calls(("find", "tool_search", {"family": "skills"}))
            elif latest.get("tool_call_id") == "find":
                assert "skills_list" in latest["content"]
                yield calls(("search", "call_tool", {"name": "skills_list", "arguments": {"query": "打印机校准"}}))
            elif latest.get("tool_call_id") == "search":
                content = latest["content"]
                payload, _ = json.JSONDecoder().raw_decode(content, content.index("{"))
                results = payload["skills"]
                assert len(results) == 1 and "PRINT_V2" not in str(results)
                yield calls(("open", "skill_view", {"name": results[0]["name"]}))
            else:
                yield {"type": "done", "content": "done", "usage": None}

    llm = Searcher([])
    agent = ReActAgent("test", llm, registry, skill_store=store, system_prompt="system")
    events = reply(agent, "帮我检查打印机校准")
    first, tools = llm.calls[0]
    assert "label-printer" not in str(first) and ("skills_list" in names(tools)) == (mode == "full")
    assert all(request[0] == first[0] and schemas == tools for request, schemas in llm.calls)
    assert any(e.get("id") == "open" and "PRINT_V2" in e.get("output", "") for e in events)
    assert "label-printer" not in agent._available_skill_names
    assert "label-printer" in agent._active_skill_names

    class Summary:
        async def compress(self, messages, max_prompt_tokens, **kwargs):
            return [messages[0], {"role": "user", "content": "task summary"}]

    agent.context.compressor = Summary()
    asyncio.run(agent.context.compress_if_needed(force=True))
    assert "PRINT_V2" not in str(agent.context.messages)
    reply(agent, "继续")
    assert "PRINT_V2" in str(llm.calls[-1][0])
    reply(agent, "帮我写一封邮件")
    assert not agent._active_skill_names and not agent._active_skill_contract()
    assert store.catalog_prompt() == agent.context.guidance_snapshot["catalog"]


@pytest.mark.parametrize("action", ["archive", "broken"])
def test_withdrawn_skills_are_management_only_even_with_old_names(library, action):
    store = library
    registry = ToolRegistry()
    register_skill_tools(registry, store)
    agent = ReActAgent("test", SimpleNamespace(), registry, skill_store=store)
    agent._ensure_session_guidance()
    agent._active_skill_names.add("label-printer")
    change(store, action, "label-printer", "local-guide")
    assert "label-printer" in agent._available_skill_names
    assert not agent._active_skill_contract()
    assert not SkillCurator(None, LearnedSkills(store)).prepare()["items"]
    with pytest.raises(ValueError):
        SkillCurator(None, LearnedSkills(store)).prepare(name="local-guide")
    for path in ("SKILL.md", "references/sample.md"):
        result = asyncio.run(registry.execute("skill_view", {"name": "label-printer", "file_path": path}))
        assert result["error"] and "PRINT_V2" not in str(result) and "SECRET_ATTACHMENT" not in str(result)
        assert not execute_skill_command(store, ["show", "label-printer", path])[1]
    listed = asyncio.run(registry.execute("skills_list", {"query": "打印机"}))
    assert not listed["error"] and "label-printer" not in listed["output"]
    assert "label-printer" in execute_skill_command(store, [])[0]
    change(store, "restore", "label-printer", "local-guide")
    assert "PRINT_V2" in store.view("label-printer")
    assert set(SkillCurator(None, LearnedSkills(store)).prepare()["items"]) == {"local-guide"}


def test_confirmation_binds_selection_scope_and_all_files(library, tmp_path):
    store = library
    selected = ("label-printer", "report-export")
    command = confirm(store, "archive", *selected)
    other = SimpleNamespace(_source_tracking_workdir=lambda: tmp_path / "other")
    assert execute_skill_command(store, command, agent=other)[1]
    assert execute_skill_command(store, ["archive", "label-printer", *command[-2:]])[1]
    store.write_file("label-printer", "references/sample.md", "Second editor")
    assert execute_skill_command(store, command)[1]
    assert all(name in store.catalog_prompt() for name in selected)
    change(store, "archive", *selected)
    conflict = store.root / "other/label-printer"
    conflict.mkdir(parents=True)
    (conflict / "SKILL.md").write_text(skill("label-printer"), encoding="utf-8")
    assert execute_skill_command(store, ["restore", *selected])[1]
    assert "report-export" not in store.catalog_prompt()
    (conflict / "SKILL.md").unlink()
    store.write_file("label-printer", "references/sample.md", "Repaired by the user")
    preview, error = execute_skill_command(store, ["restore", *selected])
    assert not error and "changed" in preview
    change(store, "restore", *selected)
    assert store.view("label-printer", "references/sample.md") == "Repaired by the user"


def test_same_turn_cache_and_durable_receipts_cannot_replay_a_withdrawn_file(library, tmp_path):
    store = library
    registry = ToolRegistry()
    register_skill_tools(registry, store)
    journal = TaskStore(tmp_path / "tasks.db")
    task = journal.start_run("test", "read printer skill", session_id="session")
    agent = ReActAgent("test", SimpleNamespace(), registry, skill_store=store, task_store=journal)
    cache = {}

    def inspect(call_id, name, arguments):
        tc = {"id": call_id, "name": name, "arguments": json.dumps(arguments)}
        result, = asyncio.run(agent._execute_tool_calls([tc], turn_tool_cache=cache, task_id=task["id"]))
        return result

    lookup = {"query": "打印机"}
    file = {"name": "label-printer", "file_path": "references/sample.md"}
    assert "label-printer" in inspect("a", "skills_list", lookup)["output"]
    assert "SECRET_ATTACHMENT" in inspect("b", "skill_view", file)["output"]
    change(store, "archive", "label-printer")
    result = inspect("c", "skill_view", file)
    assert result["error"] and "SECRET_ATTACHMENT" not in str(result)
    assert "label-printer" not in inspect("d", "skills_list", lookup)["output"]


def test_flag_on_a_dormant_skill_does_not_confirm_failure_or_change_ownership(library):
    store = library
    change(store, "dormant", "local-guide")
    assert not execute_skill_command(store, ["flag", "local-guide", "Check compatibility"])[1]
    assert "Local method" in store.view("local-guide")
    learned = LearnedSkills(store)
    batch = SkillCurator(None, learned).prepare()
    assert batch["items"]["local-guide"]["health"]["issues"][0]["kind"] == "flag"
    change(store, "broken", "local-guide")
    assert execute_skill_command(store, ["dormant", "local-guide"])[1]
    with learned.locked(), pytest.raises(ValueError, match="broken"):
        SkillCurator(None, learned).apply(batch, {"actions": [decision("archive", "local-guide")]})
    change(store, "restore", "local-guide")
    assert learned.changeable("local-guide")


def test_recovery_checks_local_files_and_batch_dependencies(library):
    store = library
    store.create("check-report", skill("check-report", "[Print](skill://label-printer) [Run](scripts/run.py)"))
    store.write_file("check-report", "scripts/run.py", "print(42)")
    preview, error = execute_skill_command(store, ["archive", "label-printer"])
    assert not error and "check-report references label-printer" in preview
    change(store, "archive", "label-printer", "check-report")
    assert "label-printer" in execute_skill_command(store, ["restore", "check-report"])[1]
    (store.root / "check-report/scripts/run.py").unlink()
    assert "scripts/run.py" in execute_skill_command(store, ["restore", "label-printer", "check-report"])[1]
    store.write_file("check-report", "scripts/run.py", "print(42)")
    change(store, "restore", "label-printer", "check-report")
    assert "print(42)" in store.view("check-report", "scripts/run.py")


def test_hidden_skills_stay_protected_and_search_is_bounded(library, tmp_path):
    store = library
    learned = LearnedSkills(store)
    learned.manage("create", "other-scope", content=skill("other-scope", "HIDDEN"), workspace=tmp_path / "other")
    for i in range(10):
        name = f"report-{i}"
        store.create(name, skill(name, "BODY_NOT_SUMMARY"))
    change(store, "dormant", "label-printer")
    change(store, "archive", "report-export", "local-guide")
    assert execute_skill_command(store, ["restore", "other-scope"])[1]
    registry = ToolRegistry()
    register_skill_tools(registry, store)

    def query(text):
        result = asyncio.run(registry.execute("skills_list", {"query": text}))
        assert not result["error"]
        return json.loads(result["output"])["skills"]

    assert query("鲸鱼迁徙") == []
    results = query("debug failure")
    assert 0 < len(results) <= 8 and all(set(r) == {"name", "description"} for r in results)
    assert not any(n in str(results) for n in ("other-scope", "report-export", "local-guide", "BODY_NOT_SUMMARY"))
    assert query("label-printer")[0]["name"] == "label-printer"
    for name, origin in [("label-printer", "auto"), ("report-export", "user"), ("local-guide", "auto")]:
        result = asyncio.run(registry.execute("skill_manage", {"action": "write_file", "name": name,
                             "origin": origin, "file_path": "scripts/blocked.py", "content": "changed"}))
        assert result["error"]
    assert not list(store.root.rglob("blocked.py"))


def test_merging_must_preserve_attachment_paths_and_not_strand_old_links(library):
    store = library
    learned = LearnedSkills(store)
    learned.manage("create", "old-guide", content=skill("old-guide", "[Run](scripts/validate.py)"))
    learned.manage("write_file", "old-guide", file_path="scripts/validate.py", content="print(1)")
    store.create("handbook", skill("handbook", "[Guide](skill://old-guide)"), category="user")
    curator = SkillCurator(None, learned)
    batch = curator.prepare()
    merge = decision("merge", "local-guide", "old-guide", content=skill("local-guide", "[Run](scripts/validate.py)"))
    with learned.locked(), pytest.raises(ValueError, match="old-guide"):
        curator.apply(batch, {"actions": [merge]})
    assert store.view("old-guide", "scripts/validate.py") == "print(1)"
    store.patch("handbook", "skill://old-guide", "skill://local-guide")
    with learned.locked():
        record = curator.apply(batch, {"actions": [merge]})
    assert "old-guide" not in store.catalog_prompt()
    assert record["actions"][0]["names"] == ["local-guide", "old-guide"]
    assert store.view("local-guide", "scripts/validate.py") == "print(1)"
    learned.undo(record["id"])
    assert store.view("old-guide", "scripts/validate.py") == "print(1)"


def test_backend_visibility_preview_confirmation_and_explicit_refresh(library, tmp_path):
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend

    store = library
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, 9, "lifecycle", workdir=tmp_path,
        env_overrides={"AGENT_SKILLS_PATH": str(store.root), "ASTRA_TRUSTED_PROJECTS": str(tmp_path)})

    def command(text):
        proc.stdin.write(json.dumps({"type": "command", "cmd": text}) + "\n")
        proc.stdin.flush()
        result = wait(lambda e: e["type"] == "tool_result" and e["name"] == text.split()[0][1:])
        assert not result["error"], result
        return result["output"]

    try:
        wait(lambda e: e["type"] == "model_info")
        command("/skills")
        original = store.catalog_prompt()
        suggestion = command("/skills dormant label-printer")
        assert store.catalog_prompt() == original
        command(suggestion.splitlines()[-1])
        assert len(store.catalog_prompt()) < len(original)
        assert "[dormant]" in command("/skills")
        assert "label-printer" not in command("/guidance refresh --now")
        command(command("/skills restore label-printer").splitlines()[-1])
        assert store.catalog_prompt() == original
        assert not any(e["type"] == "task_started" for e in seen)
    finally:
        _stop_protocol_backend(proc)
