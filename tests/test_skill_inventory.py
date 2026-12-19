"""Scope and read-only preview through the ordinary skills entry points."""

import asyncio
import json
import platform
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent.cli.conversation_commands import register_conversation_tools
from agent.cli.skill_commands import execute_skill_command
from agent.runtime.learning_scope import learning_scope, scoped_skill
from agent.runtime.react import ReActAgent
from agent.runtime.skill_curation import SkillCurator
from agent.runtime.skill_health import health_report, inspect_skills, note_use
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skills import SkillStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import skill


def snapshot(folder):
    return {p.relative_to(folder): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def shared(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    for directory in (a, b):
        (directory / ".git").mkdir(parents=True)
    monkeypatch.chdir(a)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    store = SkillStore(tmp_path / "state" / "skills")
    learned = LearnedSkills(store)
    learned.manage("create", "only-a", content=skill("only-a", "PRIVATE_PROCEDURE"))
    learned.manage("write_file", "only-a", file_path="references/note.md", content="PRIVATE_ATTACHMENT")
    store.create("global-check", skill("global-check", "Shared instructions."), category="user")
    return store, a, b


def test_workspace_comes_from_task_for_react_cli_and_tools(shared):
    store, a, b = shared
    tools = ToolRegistry()
    agent = ReActAgent("test", SimpleNamespace(), tools, skill_store=store)
    register_skill_tools(tools, store, workspace=agent._source_tracking_workdir)
    agent._sandbox = SimpleNamespace(workdir=str(a / "src"))
    agent._ensure_session_guidance()
    assert "only-a" in agent.context.guidance_snapshot["catalog"]
    agent._active_skill_names.add("only-a")
    assert "PRIVATE_PROCEDURE" in agent._active_skill_contract()
    before = snapshot(store.root.parent)

    agent._sandbox.workdir = str(b)
    assert "PRIVATE_PROCEDURE" not in agent._active_skill_contract()
    agent._ensure_session_guidance()
    assert "only-a" not in agent.context.guidance_snapshot["catalog"]
    assert not agent.guidance_status()["pending"]["skills"]
    listing, error = execute_skill_command(store, [], agent=agent)
    assert not error and "only-a" not in listing and "global-check" in listing
    listing = asyncio.run(tools.execute("skills_list", {}))
    assert not listing["error"] and "only-a" not in listing["output"] and "global-check" in listing["output"]
    preview, error = execute_skill_command(store, ["health", "--preview"], agent=agent)
    assert not error and "only-a" not in preview and "PRIVATE_" not in preview
    for file in ("SKILL.md", "references/note.md"):
        result = asyncio.run(tools.execute("skill_view", {"name": "only-a", "file_path": file}))
        assert result["error"] and "PRIVATE_" not in str(result)
        output, error = execute_skill_command(store, ["show", "only-a", file], agent=agent)
        assert error and not output and "PRIVATE_" not in error
    assert not SkillCurator(None, LearnedSkills(store)).prepare(workspace=b)["items"]
    assert snapshot(store.root.parent) == before

    agent._sandbox.workdir = str(a)
    agent._ensure_session_guidance()
    assert "only-a" in agent.context.guidance_snapshot["catalog"]
    result = asyncio.run(tools.execute("skill_view", {"name": "only-a", "file_path": "references/note.md"}))
    assert result["output"] == "PRIVATE_ATTACHMENT"


def test_direct_lookup_checks_header_and_recorded_scope(shared, monkeypatch):
    store, a, b = shared
    store.create("local-note", scoped_skill(skill("local-note"), learning_scope(a)), category="user")
    monkeypatch.chdir(b)
    for name in ("local-note", "only-a"):
        with pytest.raises((ValueError, PermissionError)):
            store.view(name)
    # Removing a scope header outside learning must not publish the protected tree.
    learned = LearnedSkills(store)
    learned._path("only-a").write_text(skill("only-a", "NEW_PRIVATE_TEXT"), encoding="utf-8")
    assert "only-a" not in store.catalog_prompt()
    with pytest.raises((ValueError, PermissionError)):
        store.view("only-a", "references/note.md")
    assert "NEW_PRIVATE_TEXT" in store.view("only-a", workspace=a)
    assert not learned.changeable("only-a", workspace=a)
    assert "Shared instructions" in store.view("global-check")
    registry = ToolRegistry()
    register_skill_tools(registry, store)
    result = asyncio.run(registry.execute("skill_manage", {"action": "write_file", "name": "local-note",
                         "origin": "user", "file_path": "references/note.md", "content": "unrelated"}))
    assert result["error"] and not (store.root / "user/local-note/references/note.md").exists()


def test_revoked_project_access_removes_local_catalog_without_refreshing_tools(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / ".astra"))
    monkeypatch.setenv("AGENT_SKILLS_PATH", str(tmp_path / ".astra/skills"))
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "1")
    monkeypatch.delenv("ASTRA_TRUSTED_PROJECTS", raising=False)
    store = SkillStore()
    store.create("local-only", skill("local-only", "Local instruction."))
    agent = ReActAgent("test", SimpleNamespace(), ToolRegistry(), skill_store=store)
    agent._ensure_session_guidance()
    agent._active_skill_names.add("local-only")
    assert "local-only" in agent.context.guidance_snapshot["catalog"]
    tools = agent.context.guidance_snapshot["tools"] = {"schemas": []}
    monkeypatch.delenv("ASTRA_PROJECT_TRUST")
    agent._ensure_session_guidance()
    assert "local-only" not in agent.context._stable_system_suffix
    assert "local-only" not in agent.context.guidance_snapshot["names"]
    assert "astra-core" in agent.context.guidance_snapshot["catalog"]
    assert agent.context.guidance_snapshot["tools"] is tools
    assert not agent._active_skill_contract()
    assert execute_skill_command(store, ["health", "--preview"], agent=agent)[1]


def test_conversation_review_cannot_request_another_workspaces_procedure(shared):
    store, _, b = shared
    LearnedSkills(store).manage("create", "only-b", content=skill("only-b", "B procedure."), workspace=b)
    tools = ToolRegistry()
    agent = ReActAgent("test", SimpleNamespace(), tools, skill_store=store)
    agent._sandbox = SimpleNamespace(workdir=str(b))
    register_conversation_tools(agent)
    result = asyncio.run(tools.execute("skill_review_snapshot", {}))
    assert not result["error"] and set(json.loads(result["output"])["items"]) == {"only-b"}
    assert "PRIVATE_" not in result["output"] and "only-a" not in result["output"]
    result = asyncio.run(tools.execute("skill_review_snapshot", {"name": "only-a"}))
    assert result["error"] and "PRIVATE_" not in str(result)


@pytest.mark.parametrize("open_wal", [False, True])
def test_inventory_reads_history_without_touching_database_or_sidecars(shared, open_wal):
    store, _, _ = shared
    db = TaskStore(store.root.parent / "tasks.db")
    with db.keep_open() if open_wal else nullcontext():
        task = db.start_run("example", "read skill", session_id="s")
        step = db.start_step(task["id"], "example", "tool", name="skill_view", input_value={"name": "only-a"})
        db.finish_step(step["id"], output={"type": "tool_result", "tool_output": store.view("only-a")})
        before = snapshot(store.root.parent)
        report, error = execute_skill_command(store, ["health", "--preview"])
        assert not error and "only-a [auto] · reads 1" in report and "history only" in report
        assert snapshot(store.root.parent) == before


def test_read_only_inventory_and_exact_group_preview(shared):
    store, a, b = shared
    learned = LearnedSkills(store)
    learned.manage("create", "hand-edited", content=skill("hand-edited"))
    learned._path("hand-edited").write_text(skill("hand-edited", "Edited locally."), encoding="utf-8")
    store.create("legacy-copy", skill("legacy-copy", "Shared instructions."), category="misc")
    note_use(store, "global-check", "write", a)
    store.create("foreign", scoped_skill(skill("foreign", "UNRELATED"), learning_scope(b)))
    (learned.home / "journal.json").write_text("{damaged", encoding="utf-8")
    before = snapshot(store.root.parent)
    report, error = execute_skill_command(store, ["health", "--preview"])
    assert not error and report
    assert execute_skill_command(store, ["health", "--preview"]) == (report, "")
    assert snapshot(store.root.parent) == before
    assert "foreign" not in report and "UNRELATED" not in report and "PRIVATE_" not in report
    assert platform.system() in report
    assert "only-a [auto]" in report and "hand-edited [auto]" in report and "external_change" in report
    assert "legacy-copy [user] · reads unknown" in report
    assert "global-check [user] · reads 0" in report and "tracked since" in report
    assert "references/note.md" in report
    selected, error = execute_skill_command(store, ["health", "--preview", "legacy-copy", "only-a"])
    assert not error and "hand-edited [auto]" not in selected and "only-a [auto]" in selected
    # Removing both entries would also remove the last item in [misc].
    lines = store.catalog_prompt().splitlines()
    kept = "\n".join(line for line in lines if line != "[misc]" and not line.startswith(("- legacy-copy:", "- only-a:")))
    assert f"{len(store.catalog_prompt())} -> {len(kept)}" in selected
    for name in ("foreign", "astra-core", "missing"):
        output, error = execute_skill_command(store, ["health", "--preview", name])
        assert error and not output
    assert snapshot(store.root.parent) == before


def test_inventory_uses_observations_not_author_claims(shared):
    store, a, b = shared
    learned = LearnedSkills(store)
    learned.manage("create", "edited", content=skill("edited"))
    learned._path("edited").write_text(skill("edited", "An outside edit."), encoding="utf-8")
    store.create("old", skill("old").replace("description:", "origin: auto\ndescription:"), "learned")
    note_use(store, "old", "write", a)
    _, rows, _ = inspect_skills(store, a)
    by_name = {row["name"]: row for row in rows}
    assert by_name["edited"]["origin"] == "auto" and not by_name["edited"]["changeable"]
    assert by_name["only-a"]["changeable"]
    assert by_name["old"]["origin"] == "user" and not by_name["old"]["changeable"]
    assert by_name["old"]["tracking_since"] and by_name["old"]["last_write"] and not by_name["old"]["reads"]
    assert not by_name["global-check"]["tracking_since"]
    assert set(SkillCurator(None, learned).prepare(workspace=a)["items"]) == {"only-a"}
    assert not any(r["name"] == "edited" for r in health_report(store, b))


def test_incomplete_metadata_and_missing_usage_do_not_grant_write_access(shared):
    store, a, b = shared
    learned = LearnedSkills(store)
    state = learned._state()
    state["skills"]["global-check"] = "legacy"
    state["skills"]["only-a"].pop("digest")
    learned._json(learned.home / "index.json", state)
    (learned.home / "usage.json").write_text("{invalid", encoding="utf-8")
    report, error = execute_skill_command(store, ["health", "--preview"])
    assert not error and "usage ledger unavailable" in report and "global-check [user]" in report
    assert "model-maintainable" not in report and not SkillCurator(None, learned).prepare(workspace=a)["items"]

    (learned.home / "index.json").write_text("{invalid", encoding="utf-8")
    before = snapshot(store.root.parent)
    report, error = execute_skill_command(store, ["health", "--preview"])
    assert not error and "ownership index unavailable" in report and "only-a [user]" in report
    assert "only-a" not in store.catalog_prompt(workspace=b)
    assert snapshot(store.root.parent) == before


def test_conflicting_scope_and_ambiguous_name_are_not_review_inputs(shared):
    store, a, b = shared
    learned = LearnedSkills(store)
    learned._path("only-a").write_text(scoped_skill(skill("only-a", "PRIVATE_B"), learning_scope(b)), encoding="utf-8")
    duplicate = store.root / "other/global-check"
    duplicate.mkdir(parents=True)
    (duplicate / "SKILL.md").write_text(skill("global-check"), encoding="utf-8")
    for workspace in (a, b):
        assert not health_report(store, workspace)
        assert not SkillCurator(None, learned).prepare(workspace=workspace)["items"]
        for name in ("only-a", "global-check"):
            assert name not in store.catalog_prompt(workspace=workspace)
            with pytest.raises((ValueError, PermissionError)):
                store.view(name, workspace=workspace)
    report, error = execute_skill_command(store, ["health", "--preview"])
    assert not error and "duplicate name" in report and "PRIVATE_B" not in report


def test_script_fingerprints_agree_across_owners_and_binary_assets_are_read_only(shared):
    store, a, _ = shared
    learned = LearnedSkills(store)
    learned.manage("write_file", "only-a", file_path="scripts/check.py", content="print(42)")
    store.write_file("global-check", "scripts/check.py", "print(42)")
    asset = store.root / "user/global-check/assets/icon.bin"
    asset.parent.mkdir()
    asset.write_bytes(b"\xff\x00")
    before = snapshot(store.root.parent)
    _, rows, _ = inspect_skills(store, a)
    assets = {r["name"]: r["attachments"] for r in rows}
    assert assets["only-a"]["scripts/check.py"] == assets["global-check"]["scripts/check.py"]
    assert "assets/icon.bin" in assets["global-check"]
    assert snapshot(store.root.parent) == before


def test_inventory_lists_assets_dependencies_and_skips(shared):
    store, _, _ = shared
    for name in ("export-report", "export-report-windows", "export-copy"):
        store.create(name, skill(name, "Export the selected report."), "user")
    for name, text in (("export-report", "v1"), ("export-copy", "v2")):
        store.write_file(name, "scripts/do.py", text)
    store.create("verify-output", skill("verify-output", "[Guide](skill://export-copy)"), "user")
    store.create("oversize", skill("oversize"), "user")
    (store.root / "user/oversize/assets").mkdir()
    (store.root / "user/oversize/assets/large.bin").write_bytes(b"x" * 200_001)
    (store.root / "invalid").mkdir()
    (store.root / "invalid/SKILL.md").write_bytes(b"\xff")
    before = snapshot(store.root.parent)
    report, error = execute_skill_command(store, ["health", "--preview"])
    assert not error
    assert "export-report-windows" in report and "scripts/do.py" in report
    assert "skill://export-copy" in report
    assert "over_budget" in report and "invalid or unreadable" in report
    selected, error = execute_skill_command(store, ["health", "--preview", "export-copy"])
    assert not error and "verify-output references export-copy" in selected
    assert snapshot(store.root.parent) == before


def test_backend_inventory_is_a_local_command(shared, tmp_path):
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend

    store, a, _ = shared
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, 9, "inventory", workdir=a, env_overrides={"AGENT_SKILLS_PATH": str(store.root)})
    try:
        wait(lambda event: event["type"] == "model_info")
        proc.stdin.write(json.dumps({"type": "command", "cmd": "/skills health --preview only-a"}) + "\n")
        proc.stdin.flush()
        event = wait(lambda e: e["type"] == "tool_result" and e["name"] == "skills")
        assert not event["error"] and "only-a [auto]" in event["output"]
        assert "PRIVATE_ATTACHMENT" not in event["output"]
        assert not any(e["type"] == "task_started" for e in seen)
    finally:
        _stop_protocol_backend(proc)


def test_a_shared_skill_read_cannot_be_counted_in_another_workspace(shared):
    store, a, b = shared
    db = TaskStore(store.root.parent / "tasks.db")
    task = db.start_run("test", "read the shared entry")
    tools = ToolRegistry()
    register_skill_tools(tools, store, workspace=lambda: a)
    agent = ReActAgent("test", SimpleNamespace(), tools, skill_store=store, task_store=db)
    call = {"name": "skill_view", "arguments": '{"name":"global-check"}', "id": "one"}
    result = asyncio.run(agent._execute_tool_call(call, task["id"]))
    assert not result["error"]
    assert health_report(store, a, only_name="global-check")[0]["reads"] == 1
    assert health_report(store, b, only_name="global-check")[0]["reads"] == 0


def test_worker_reads_use_worker_workspace_not_parent_registration(shared, tmp_path, monkeypatch):
    from agent.runtime.tools.files import register_file_tools
    from test_delegate_conversation_resume import Harness, RecordingLLM

    store, a, b = shared
    LearnedSkills(store).manage("create", "only-b", content=skill("only-b", "Worker guide"), workspace=b)
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    tools = ToolRegistry()
    register_file_tools(tools, str(b))
    register_skill_tools(tools, store, workspace=lambda: a)
    calls = [("list", "skills_list", {}), ("body", "skill_view", {"name": "only-a"}),
             ("file", "skill_view", {"name": "only-a", "file_path": "references/note.md"}),
             ("worker", "skill_view", {"name": "only-b"})]
    llm = RecordingLLM([{"content": "", "tool_calls": [
        {"id": id_, "name": name, "arguments": json.dumps(args)} for id_, name, args in calls]}])
    harness = Harness(tmp_path, monkeypatch, llm, registry=tools)
    asyncio.run(harness.call("delegate_task", goal="Inspect the workspace skills", timeout=30))
    results = {m["tool_call_id"]: m["content"] for m in llm.requests[-1] if m["role"] == "tool"}
    assert "only-b" in results["list"] and "only-a" not in results["list"]
    assert "PRIVATE_" not in results["body"] and "PRIVATE_" not in results["file"]
    assert "Worker guide" in results["worker"]


def test_shared_management_uses_worker_scope_for_files_flags_and_provenance(shared):
    from agent.runtime import review_sources
    from agent.runtime.tools.delegate import _build_subagent_registry

    store, a, b = shared
    tools = ToolRegistry()
    tools.yolo = True
    register_skill_tools(tools, store, workspace=lambda: a, session_id=lambda: "parent",
                         messages=lambda: [{"role": "user", "content": "PRIVATE_PARENT"}])
    assert _build_subagent_registry(tools, "worker").get("skill_manage") is None
    messages = [{"role": "user", "content": "worker evidence"}]
    worker = review_sources.WorkerHistory(str(b), messages, "child", "main", review_sources.ReturnIndex(messages))

    def manage(action, name="worker-only", **args):
        with review_sources.dispatch(worker, "skill_manage", action):
            return asyncio.run(tools.execute("skill_manage", {"action": action, "name": name, "origin": "auto", **args}))

    assert manage("flag", "only-a", note="wrong workspace")["error"]
    assert manage("patch", "only-a", old_string="PRIVATE_PROCEDURE", new_string="changed")["error"]
    assert not manage("create", content=skill("worker-only", "Original."))["error"]
    assert "Original." in store.view("worker-only", workspace=b)
    assert not manage("patch", old_string="Original.", new_string="Updated.")["error"]
    assert not manage("write_file", file_path="references/guide.md", content="child data")["error"]
    assert not manage("flag", note="inspect child")["error"]
    assert "Updated." in store.view("worker-only", workspace=b)
    assert store.view("worker-only", "references/guide.md", workspace=b) == "child data"
    assert "worker-only" not in store.catalog_prompt(workspace=a)
    row, = health_report(store, b, only_name="worker-only")
    assert row["writes"] == 3 and any(i["value"] == "inspect child" for i in row["issues"])
    records = LearnedSkills(store).history(workspace=b)
    assert len(records) == 3 and all(r["source"]["session_id"] == "child" for r in records)
    assert "PRIVATE_PARENT" not in str(records) and "worker evidence" in str(records)


def test_history_limit_counts_only_changes_in_the_current_workspace(shared):
    from agent.cli.learning_commands import execute_learning_command
    from agent.runtime.learning import LearningStore

    store, a, b = shared
    learned = LearnedSkills(store)
    learning = LearningStore(store.root.parent / "learning.db")
    learned.manage("create", "only-b", content=skill("only-b"), workspace=b)
    for i in range(20):
        learned.manage("write_file", "only-b", file_path="references/note.md", content=str(i), workspace=b)

    all_changes = learned.history(limit=100)
    for root, name in ((a, "only-a"), (b, "only-b")):
        agent = SimpleNamespace(_source_tracking_workdir=root.resolve)
        text, error = asyncio.run(execute_learning_command(learning, store, ["history"], agent=agent))
        assert not error
        expected = [change["id"] for change in all_changes if name in change["after"]]
        assert [change["id"] for change in json.loads(text)] == expected[:20]
        assert [item["id"] for item in learned.history(limit=1, workspace=root)] == expected[:1]


def test_other_workspace_cannot_inspect_or_undo_a_scoped_learning_run(shared):
    from agent.cli.learning_commands import execute_learning_command
    from agent.runtime.learning import LearningStore

    store, a, b = shared
    learned = LearnedSkills(store)
    saved = learned.manage("patch", "only-a", old_string="PRIVATE_PROCEDURE", new_string="changed",
                           source={"excerpt": "PRIVATE_EVIDENCE"}, workspace=a)
    other = SimpleNamespace(_source_tracking_workdir=lambda: b)
    learning = LearningStore(store.root.parent / "learning.db")

    def command(*args):
        return asyncio.run(execute_learning_command(learning, store, list(args), agent=other))

    before = snapshot(store.root)
    listing, _ = command("history")
    detail, _ = command("history", saved["run_id"])
    _, error = command("undo", saved["run_id"])
    assert "PRIVATE_EVIDENCE" not in (listing + detail)
    assert error and snapshot(store.root) == before
