"""Versioned receipts, independent outcomes and explicit review attribution."""

import asyncio
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent.cli.skill_commands import execute_skill_command
from agent.core.msg import ContentBlock, Msg
from agent.runtime.react import ReActAgent
from agent.runtime.skill_feedback import task_feedback
from agent.runtime.skill_health import health_report
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skills import SkillStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tool_execution import ExecutionResult
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import skill
from test_skill_visibility import change
from test_tool_disclosure import ScriptedLLM, calls


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def setup_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "full")
    skills = SkillStore(tmp_path / "state/skills")
    skills.create("first", skill("first", "METHOD_V1"))
    skills.create("second", skill("second", "READ_ONLY_B"))
    skills.write_file("first", "references/test.md", "PRIVATE_ATTACHMENT")
    tasks = TaskStore(tmp_path / "state/tasks.db")
    run_id = tasks.start_run("request", "PRIVATE_QUESTION", session_id="s")["id"]
    tools = ToolRegistry()
    register_skill_tools(tools, skills)
    return skills, tasks, run_id, tools


def run_with_switch(setup_run):
    skills, tasks, run_id, tools = setup_run

    def check(method):
        if method == "first":
            skills.patch("first", "METHOD_V1", "METHOD_V2")
            agent.queue_steering("PRIVATE_CORRECTION", request_id="request")
            return ExecutionResult("PRIVATE_FAILURE", {"exit_code": 3})
        return ExecutionResult("PRIVATE_SUCCESS", {"exit_code": 0})

    tools.register(ToolDef("check_method", "test", {"type": "object", "properties": {
        "method": {"type": "string"}}}, check, risk="read"))

    class Model:
        config = SimpleNamespace(model="test", capabilities=frozenset())
        prompts = []

        async def chat_stream(self, messages, tools):
            self.prompts.append(str(messages))
            match len(self.prompts):
                case 1:
                    yield calls(("a", "skill_view", {"name": "first"}), ("b", "skill_view", {"name": "second"}))
                case 2:
                    yield calls(("apply", "check_method", {"method": "first"}))
                case 3:
                    yield calls(("replace", "check_method", {"method": "other"}))
                case _:
                    yield {"type": "done", "content": "completed", "usage": None}

    llm = Model()
    agent = ReActAgent("test", llm, tools, task_store=tasks, skill_store=skills)
    msg = Msg(content=[ContentBlock.text("try a method")], id="request",
              metadata={"request_id": "request", "task_id": run_id})
    asyncio.run(agent.reply(msg))
    assert "METHOD_V1" in llm.prompts[1] and "METHOD_V2" not in llm.prompts[1]
    assert "METHOD_V2" in llm.prompts[2] and "PRIVATE_CORRECTION" in llm.prompts[2]
    tasks.finish_run(run_id, "completed")
    return agent


def test_actual_reads_and_reinjection_are_captured_in_the_existing_steps(setup_run):
    skills, tasks, run_id, _ = setup_run
    original = skills.view("first")
    agent = run_with_switch(setup_run)
    steps = tasks.get_task(run_id)["steps"]
    first = next(s for s in steps if s["name"] == "skill_view" and s["input"]["name"] == "first")
    assert first["output"]["_skill_read"]["version"] == digest(original)
    changes = [stamp for s in steps for stamp in s["input"].get("skill_context", [])]
    assert [(stamp["name"], stamp["version"]) for stamp in changes] == [("first", digest(skills.view("first")))]
    assert "_skill_read" not in str(agent.context.messages) and "_skill_read" not in str(agent.llm.prompts)


def test_attachment_receipt_uses_the_returned_file_not_current_disk(setup_run):
    skills, tasks, run_id, tools = setup_run
    agent = ReActAgent("test", SimpleNamespace(), tools, task_store=tasks, skill_store=skills)
    call = calls(("file", "skill_view", {"name": "FIRST", "file_path": "references/test.md"}))["calls"][0]
    result = asyncio.run(agent._execute_tool_call(call, task_id=run_id))
    assert result["output"] == "PRIVATE_ATTACHMENT" and "_skill_read" not in result
    skills.write_file("first", "references/test.md", "OTHER_VERSION")
    stamp = tasks.get_task(run_id)["steps"][0]["output"]["_skill_read"]
    assert stamp["name"] == "first" and stamp["version"] == digest("PRIVATE_ATTACHMENT")
    assert stamp["file"] == "references/test.md"
    assert "PRIVATE_ATTACHMENT" not in json.dumps(stamp)


def test_programmatic_skill_read_uses_inner_receipt_once(setup_run, monkeypatch):
    from agent.runtime.code_mode import register_run_code_tool

    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    skills, tasks, run_id, tools = setup_run
    llm = ScriptedLLM([calls(("program", "run_code", {
        "code": "return await tools.skill_view(name='first')", "description": "Read selected skill",
    }))])
    llm.config = SimpleNamespace(model="test", capabilities=frozenset())
    agent = ReActAgent("test", llm, tools, task_store=tasks, skill_store=skills, code_mode="code")
    register_run_code_tool(tools, agent_getter=lambda: agent)
    asyncio.run(agent.reply(Msg(content=[ContentBlock.text("read the skill")], metadata={"task_id": run_id})))
    assert "METHOD_V1" in str(llm.calls[-1][0])
    facts = task_feedback(tasks, skills, run_id)
    read, = facts["reads"]
    assert read["event"] == "read" and read["version"] == digest(skills.view("first"))
    assert not facts["steps"]


def test_receipts_do_not_attribute_a_failure_to_the_skills_read(setup_run):
    skills, tasks, run_id, _ = setup_run
    v1 = digest(skills.view("first"))
    run_with_switch(setup_run)
    facts = task_feedback(tasks, skills, run_id)
    assert "PRIVATE_" not in json.dumps(facts) and "METHOD_" not in json.dumps(facts)
    assert facts["task_status"] == "completed"
    first, replacement = facts["steps"]
    assert first["exit_code"] == 3 and replacement["exit_code"] == 0
    assert first["outcome"] == "failed" and replacement["outcome"] == "completed"
    a, changed = [r for r in facts["reads"] if r["name"] == "first"]
    assert a["version"] == v1 and changed["version"] == digest(skills.view("first"))
    assert changed["event"] == "context"
    b, = [r for r in facts["reads"] if r["name"] == "second"]
    assert facts["steering"][0]["count"] == 1
    assert a["at"] <= first["started_at"] <= changed["at"] <= replacement["started_at"]
    assert b["adoption"] == "unknown" and a["adoption"] == "unknown"
    assert task_feedback(TaskStore(tasks.path), SkillStore(skills.root), run_id) == facts


def test_retried_tool_retains_exit_status_but_not_its_text(setup_run):
    skills, tasks, run_id, tools = setup_run
    agent = ReActAgent("test", SimpleNamespace(), tools, skill_store=skills, task_store=tasks)
    asyncio.run(agent._execute_tool_call(calls(("read", "skill_view", {"name": "first"}))["calls"][0], run_id))
    command = {"command": "PRIVATE_COMMAND"}
    original = tasks.claim_tool(run_id, "execute_shell", command, "execute")
    tasks.finish_step(original.step_id, status="failed", output={"execution": {"exit_code": 1},
                      "error_type": "execution_failed", "code": command["command"]}, error="PRIVATE_ERROR")
    retry = tasks.claim_tool(run_id, "execute_shell", command, "execute", rerun_failed=True)
    assert retry.step_id == original.step_id
    previous, running = task_feedback(tasks, skills, run_id)["steps"]
    assert previous["exit_code"] == 1 and running["outcome"] == "running" and "exit_code" not in running
    tasks.finish_step(retry.step_id, output={"execution": {"exit_code": 0}})
    facts = task_feedback(tasks, skills, run_id)
    first, second = facts["steps"]
    assert first["error_code"] == "execution_failed" and first["exit_code"] == 1
    assert (first["attempt"], second["attempt"]) == (1, 2) and second["exit_code"] == 0
    assert "PRIVATE_" not in json.dumps(facts)


def test_two_windows_and_restart_deduplicate_original_receipts(setup_run, tmp_path):
    skills, tasks, run_id, _ = setup_run
    call = calls(("one-original-call", "skill_view", {"name": "first"}))["calls"][0]

    def deliver(_):
        tools = ToolRegistry()
        register_skill_tools(tools, skills)
        agent = ReActAgent("test", SimpleNamespace(), tools, task_store=TaskStore(tasks.path), skill_store=skills)
        return asyncio.run(agent._execute_tool_call(call, run_id))

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert all(not r["error"] for r in workers.map(deliver, range(2)))
    db = TaskStore(tasks.path)
    first = task_feedback(db, skills, run_id)
    assert len(first["reads"]) == 1
    assert not deliver(1)["error"]
    assert task_feedback(TaskStore(tasks.path), skills, run_id) == first
    assert health_report(skills, only_name="first")[0]["reads"] == 1
    assert not task_feedback(db, skills, run_id, tmp_path / "other")
    new_library = SkillStore(tmp_path / "elsewhere")
    new_library.create("first", skill("first"))
    assert not task_feedback(db, new_library, run_id)
    db.finish_run(run_id, "cancelled")
    assert task_feedback(db, skills, run_id)["task_status"] == "cancelled"
    change(skills, "archive", "first")
    assert not task_feedback(db, skills, run_id)
    change(skills, "restore", "first")
    with sqlite3.connect(tasks.path) as conn:
        conn.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
    assert not task_feedback(db, skills, run_id)


def test_pre_receipt_history_never_takes_its_version_from_disk(setup_run):
    skills, tasks, run_id, _ = setup_run
    learned = LearnedSkills(skills)
    learned.manage("create", "legacy", content=skill("legacy", "old"))
    step = tasks.start_step(run_id, "legacy", "tool", name="skill_view", input_value={"name": "legacy"})
    tasks.finish_step(step["id"], output={"tool_output": skills.view("legacy")})
    learned.manage("patch", "legacy", old_string="old", new_string="new")
    assert not task_feedback(tasks, skills, run_id)
    text, error = execute_skill_command(skills, ["feedback", run_id], agent=SimpleNamespace(task_store=tasks))
    assert error and not text and "new" not in error


def test_lookup_tools_and_repeated_descriptions_are_not_new_evidence(setup_run):
    skills, tasks, run_id, tools = setup_run
    agent = ReActAgent("test", SimpleNamespace(), tools, skill_store=skills, task_store=tasks)
    asyncio.run(agent._execute_tool_call(calls(("read", "skill_view", {"name": "first"}))["calls"][0], run_id))
    for i, name in enumerate(("session_search", "memory_search", "tool_search", "context_open", "run_code",
                              "skill_review_snapshot", "memory_inspect", "skills_list", "call_tool", "activity_search")):
        ref = tasks.start_step(run_id, f"copy-{i}", "tool", name=name)
        tasks.finish_step(ref["id"], output={"output": "PRIVATE_QUESTION repeated claim"})
    facts = task_feedback(tasks, skills, run_id)
    assert len(facts["reads"]) == 1 and not facts["steps"]


def test_feedback_command_uses_the_real_backend_without_a_model(setup_run, tmp_path):
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend

    skills, tasks, run_id, _ = setup_run
    run_with_switch(setup_run)
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, 9, "skill-feedback", workdir=tmp_path, env_overrides={
            "AGENT_SKILLS_PATH": str(skills.root), "AGENT_TASK_DB": str(tasks.path),
            "ASTRA_TRUSTED_PROJECTS": str(tmp_path)})
    try:
        wait(lambda e: e["type"] == "model_info")
        proc.stdin.write(json.dumps({"type": "command", "cmd": f"/skills feedback {run_id}"}) + "\n")
        proc.stdin.flush()
        result = wait(lambda e: e["type"] == "tool_result" and e["name"] == "skills")
        assert not result["error"] and "exit 3" in result["output"] and "exit 0" in result["output"]
        assert "PRIVATE_" not in result["output"] and not any(e["type"] == "task_started" for e in seen)
    finally:
        _stop_protocol_backend(proc)


def test_task_without_skill_reads_keeps_scope_and_exact_branch_reply(setup_run, tmp_path):
    import platform

    from agent.runtime.conversation_branches import ConversationBranches
    from agent.runtime.learning_scope import learning_scope, scope_key
    from agent.runtime.message_source import message_source_ref
    from agent.runtime.session_identity import session_key
    from agent.runtime.session_store import SessionStore
    from agent.runtime.skill_provenance import library_id

    skills, tasks, run_id, tools = setup_run
    path = tmp_path / "chat.json"
    original = [{"role": "user", "content": "start"}, {"role": "assistant", "content": "earlier answer"}]
    SessionStore(path).save({"messages": original})
    branches = ConversationBranches(path)
    ref = branches.rewind_page("main")["prompts"][0]["source_ref"]
    branch, rev = branches.create_prompt_fork(ref, branch_id="main", expected_revision=0)
    branches.select_head(branch, branch_id="main", expected_revision=rev)
    llm = ScriptedLLM([])
    llm.config = SimpleNamespace(model="test", capabilities=frozenset())
    agent = ReActAgent("test", llm, tools, task_store=tasks, skill_store=skills)
    agent.context.set_session(str(path), branch_id=branch)
    assert agent.context.load()
    asyncio.run(agent.reply(Msg(content=[ContentBlock.text("new turn")], metadata={"task_id": run_id})))
    tasks.finish_run(run_id, "completed")
    facts = task_feedback(TaskStore(tasks.path), skills, run_id)
    assert facts["reads"] == []
    assert facts["library"] == library_id(skills.root)
    assert facts["scope"] == scope_key(learning_scope(tmp_path))
    assert facts["platform"] == platform.system()
    assert not task_feedback(tasks, skills, run_id, tmp_path / "elsewhere")
    assert not task_feedback(tasks, SkillStore(tmp_path / "unrelated"), run_id)
    saved = SessionStore(path, branch_id=branch).load()["messages"]
    assert saved[-1]["role"] == "assistant" and saved[-1]["content"] == "done"
    assert facts["reply_ref"] == {"session_key": session_key(path), "branch": branch,
                                  **message_source_ref(saved[-1], len(saved) - 1)}
    assert "skill_scope" not in str(saved) and "reply_ref" not in str(saved)
