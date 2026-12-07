import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from agent.cli.skill_commands import execute_skill_command
from agent.runtime.learning_scope import learning_scope, scope_key
from agent.runtime.skill_curation import SkillCurator
from agent.runtime.skill_health import health_report, note_use
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skills import SkillStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_skill_curation import skill


def test_health_command_and_review_share_ranked_local_evidence_without_modifying_skills(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = SkillStore(tmp_path / "skills")
    learned = LearnedSkills(store)
    names = ["a-seasonal", "b-occasional", "c-other", "x-broken", "y-popular", "z-flagged"]
    for name in names:
        learned.manage("create", name, content=skill(name, {
            "x-broken": "[Missing guide](references/lost.md)\nUse tool \x60retired_tool\x60.",
            "y-popular": "[Missing document](references/manual.md)",
        }.get(name, "Reusable seasonal instructions.")))
    store.create("user-only", skill("user-only", "[Missing](references/user.md)"), category="user")
    registry = ToolRegistry()
    register_skill_tools(registry, store)

    def call(tool, **args):
        result = asyncio.run(registry.execute(tool, args))
        assert not result["error"], result
        return result["output"]

    for _ in range(3):
        call("skill_view", name="y-popular")
    flag = json.loads(call("skill_manage", action="flag", name="z-flagged", note="The documented option was renamed."))
    agent = SimpleNamespace(tools=registry, task_store=None, _source_tracking_workdir=lambda: tmp_path)
    before = {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    index = (learned.home / "index.json").read_bytes()
    report, error = execute_skill_command(store, ["health"], agent=agent)
    line = next(i for i, s in enumerate(store.view("x-broken").splitlines(), 1) if "references/lost.md" in s)
    assert not error and f"SKILL.md:{line}" in report and "references/lost.md" in report and "retired_tool" in report
    assert report.index("z-flagged") < report.index("y-popular") < report.index("x-broken")
    assert "y-popular [auto] · reads 3" in report and "user-only [user]" in report
    batch = SkillCurator(None, learned).prepare(tools=registry.tool_names)
    assert list(batch["items"])[:3] == ["z-flagged", "y-popular", "x-broken"]
    assert "user-only" not in batch["items"] and batch["remaining"] == 2
    assert before == {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    assert index == (learned.home / "index.json").read_bytes()
    with learned.locked():
        SkillCurator(None, learned).apply(batch, {"actions": [
            {"action": "keep", "names": [name], "reason": "Reviewed by user"} for name in batch["items"]]})
    next_batch = SkillCurator(None, LearnedSkills(store)).prepare(tools=registry.tool_names)
    assert set(next_batch["items"]) == set(names) - set(batch["items"])
    assert next_batch["remaining"] == 0
    _, error = execute_skill_command(store, ["resolve", "z-flagged", flag["issue_id"]], agent=agent)
    assert not error
    assert not next(r for r in health_report(store) if r["name"] == "z-flagged")["issues"]


def test_health_ignores_examples_external_links_and_other_workspaces(tmp_path, monkeypatch):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    store = SkillStore(tmp_path / "skills")
    monkeypatch.chdir(first)
    learned = LearnedSkills(store)
    body = """[Okay](references/real.md) [Web](https://example.invalid/guide)
[Home](~/doc.md) [Pattern](docs/step?.md) [Fragment](#anchor)
\x60path/to/example.py\x60 [Parameter](docs/<project>.md)
\x60\x60\x60md
[Example](references/illustrative.md)
\x60\x60\x60
Tools: tool \x60available_tool\x60. See \x60src/util.py\x60."""
    learned.manage("create", "only-one", content=skill("only-one", body))
    learned.manage("write_file", "only-one", file_path="references/real.md", content="Nested [lost](nested.md)")
    (first / "src").mkdir()
    (first / "src/util.py").write_text("# example")
    rows = health_report(store, first, {"available_tool"})
    assert rows[0]["issues"] == [{"kind": "missing_reference", "file": "references/real.md", "line": 1, "value": "nested.md"}]
    assert not health_report(store, second, {"available_tool"})
    assert not SkillCurator(None, learned).prepare(workspace=second)["items"]


def test_a_completed_review_in_one_workspace_does_not_skip_issues_in_another(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    store = SkillStore(tmp_path / "shared-skills")
    learned = LearnedSkills(store)
    for root, name in [(first, "middle"), (second, "a-broken"), (second, "z-clean")]:
        learned.manage("create", name, workspace=root, content=skill(name,
            "[Missing](references/file.md)" if name == "a-broken" else "Verified procedure."))
    curator = SkillCurator(None, learned)
    batch = curator.prepare(workspace=first)
    with learned.locked():
        curator.apply(batch, {"actions": [{"action": "keep", "names": ["middle"], "reason": "Reviewed."}]})
    assert list(curator.prepare(workspace=second)["items"]) == ["a-broken", "z-clean"]


def test_health_counts_attributable_history_once_and_preserves_a_read_on_ledger_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = SkillStore(tmp_path / "skills")
    learned = LearnedSkills(store)
    learned.manage("create", "used", content=skill("used"))
    body = store.view("used")
    db = TaskStore(tmp_path / "tasks.db")

    def record(key, text):
        task = db.start_run(key, "read a skill", session_id="s")
        step = db.start_step(task["id"], key, "tool", name="skill_view", input_value={"name": "used"})
        db.finish_step(step["id"], output={"type": "tool_result", "tool_output": text})

    record("historical", body)
    record("foreign", body.replace(scope_key(learning_scope()), "another-scope"))
    note_use(store, "used", "read")
    record("recorded-live", body)
    assert health_report(store)[0]["reads"] == health_report(store)[0]["reads"] == 2
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: note_use(store, "used", "read"), range(12)))
    assert health_report(store)[0]["reads"] == 14
    usage = learned.home / "usage.json"
    usage.write_text("{invalid")
    registry = ToolRegistry()
    register_skill_tools(registry, store)
    response = asyncio.run(registry.execute("skill_view", {"name": "used"}))
    assert not response["error"] and "name: used" in response["output"]
    assert usage.read_text() == "{invalid"


def test_backend_health_and_learning_status_work_without_a_model(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    store = SkillStore(tmp_path / "installed")
    LearnedSkills(store).manage("create", "seasonal", content=skill("seasonal", "[Checklist](references/absent.md)"))
    proc, _, seen, wait = _start_question_protocol_backend(tmp_path, 9, "health-only", workdir=workspace,
        env_overrides={"ASTRA_HOME": str(tmp_path / "state"), "AGENT_SKILLS_PATH": str(store.root)})
    try:
        wait(lambda event: event.get("type") == "model_info")
        for name, command in [("skills", "/skills health"), ("learn", "/learn status")]:
            proc.stdin.write(json.dumps({"type": "command", "cmd": command}) + "\n")
            proc.stdin.flush()
            result = wait(lambda event, n=name: event.get("type") == "tool_result" and event.get("name") == n)
            assert not result["error"]
            if name == "skills":
                assert "seasonal [auto]" in result["output"] and "references/absent.md" in result["output"]
            else:
                assert "1 of 1" in result["output"]
        assert not any(event.get("type") == "task_started" for event in seen)
    finally:
        _stop_protocol_backend(proc)
