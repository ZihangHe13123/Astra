import asyncio
import hashlib
import json
import sqlite3
import sys
from unittest.mock import AsyncMock

import pytest

from agent.runtime.goal_checks import evaluate_checks, parse_gated_goal, verify_with_checks
from agent.runtime.goal_verifier import GoalVerifier
from agent.runtime.task_store import TaskStore
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.goals import register_goal_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox


SHA = "a" * 40
WINDOWS = {"type": "github_job", "repo": "example/project", "id": 472, "sha": SHA}


def shell_result(text, code=0):
    return {"output": text, "execution": {"status": "completed", "exit_code": code}, "error": ""}


def test_real_command_and_artifact_wait_for_pinned_windows_job_before_judgment(tmp_path):
    async def scenario():
        root = tmp_path.resolve()
        store = TaskStore(root / "tasks.sqlite")
        doc = root / "report.txt"
        doc.write_bytes(b"v1")
        spec = parse_gated_goal(json.dumps({"objective": "Produce the report and pass Windows CI", "checks": [
            {"type": "command", "command": "echo test-complete"},
            {"type": "artifact", "path": doc.name, "sha256": hashlib.sha256(b"v1").hexdigest()}, WINDOWS]}))
        goal = store.set_goal("s", **spec, workspace=root)
        registry = ToolRegistry()
        sandbox = LocalSandbox(workdir=str(root), timeout=4)
        register_code_tools(registry, sandbox)
        ci = {"id": 472, "head_sha": SHA, "status": "queued", "conclusion": None}
        command_count = 0

        async def execute(name, args):
            nonlocal command_count
            if args["command"].startswith("gh "):
                assert "repos/example/project/actions/jobs/472" in args["command"]
                return shell_result(json.dumps(ci))
            command_count += 1
            return await registry.execute(name, args)

        model = AsyncMock()
        model.chat_limited.return_value = {"content": '{"met":true,"evidence":"Report and Windows CI verified."}'}
        verifier = GoalVerifier(model)

        async def check(poll=False):
            current = store.get_goal(goal["id"])
            token = store.begin_goal_checks(goal["id"])

            async def save(receipts):
                return store.save_goal_checks(goal["id"], token, receipts)

            verdict = await verify_with_checks(current, [], workspace=lambda: root, execute=execute,
                                               save=save, judge=verifier.verify, poll_ci=poll)
            return verdict, store.record_goal_round(goal["id"], verdict, check_token=token)

        try:
            verdict, current = await check()
            assert verdict["pending_checks"] and verdict["poll_ci"]
            assert current["round"] == 0 and current["status"] == "active"
            assert [r["state"] for r in current["check_receipts"]] == ["passed", "passed", "pending"]
            assert "queued" in TaskStore(store.path).format_goal_status("s")
            assert (await check(True))[1]["round"] == 0 and command_count == 1
            model.chat_limited.assert_not_awaited()
            ci.update(status="completed", conclusion="success")
            doc.write_bytes(b"changed during CI")
            verdict, current = await check(True)
            assert not verdict["met"] and "mismatch" in verdict["evidence"]
            assert current["round"] == 1 and current["status"] == "active"
            model.chat_limited.assert_not_awaited()
            doc.write_bytes(b"v1")
            verdict, current = await check()
            assert current["status"] == "completed" and current["round"] == 2
            model.chat_limited.assert_awaited_once()
            assert "GitHub job completed successfully" in model.chat_limited.call_args.args[0][-1]["content"]
            assert all(r["state"] == "passed" for r in current["history"][-1]["checks"])
        finally:
            await sandbox.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("result,state", [
    (shell_result(json.dumps({"id": 472, "head_sha": "b"*40, "status": "completed", "conclusion": "success"})), "pending"),
    (shell_result(json.dumps({"id": 473, "head_sha": SHA, "status": "completed", "conclusion": "success"})), "pending"),
    (shell_result(json.dumps({"id": 472, "head_sha": SHA, "status": "completed", "conclusion": "skipped"})), "failed"),
    (shell_result("gh unavailable", 127), "pending"),
    ({"output": "success"}, "pending"),
])
def test_ci_requires_the_exact_completed_success(result, state, tmp_path):
    goal = {"workspace": str(tmp_path), "checks": [WINDOWS]}
    rows = asyncio.run(evaluate_checks(goal, lambda: tmp_path, AsyncMock(return_value=result)))
    assert rows[0]["state"] == state


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows check may run in cmd or PowerShell")
@pytest.mark.parametrize("command,state", [
    ("false; echo done", "failed"),
    ("false\necho done", "failed"),
    ("OUT=$(false); echo $OUT", "failed"),
    ("check() { false; echo inside; }; check", "failed"),
    ("false | cat; echo done", "failed"),
    ("false && echo done", "failed"),
    ("true; echo done", "passed"),
    ("false || true; echo done", "passed"),
    ("if false; then echo a; fi; echo done", "passed"),
    ("cat <<END; echo done # note\nbody\nEND", "passed"),
    # A background job reports its result only to a wait that names it.
    ("false & wait $!; echo done", "failed"),
])
def test_a_command_check_fails_when_any_step_fails_unless_the_command_allows_it(tmp_path, command, state):
    async def scenario():
        registry = ToolRegistry()
        sandbox = LocalSandbox(workdir=str(tmp_path), timeout=4)
        register_code_tools(registry, sandbox)
        try:
            [row] = await evaluate_checks({"workspace": str(tmp_path), "checks": [{"type": "command", "command": command}]},
                                          lambda: tmp_path, registry.execute)
        finally:
            await sandbox.close()
        assert (row["state"], row["check"]["command"]) == (state, command)
    asyncio.run(scenario())


def test_a_single_command_check_runs_exactly_as_written(tmp_path):
    execute = AsyncMock(return_value=shell_result("ok"))
    goal = {"workspace": str(tmp_path), "checks": [{"type": "command", "command": "python -m pytest -q"}]}
    asyncio.run(evaluate_checks(goal, lambda: tmp_path, execute))
    assert execute.await_args.args[1]["command"] == "python -m pytest -q"


def test_real_failed_tests_require_repair_and_wrong_workspace_never_executes(tmp_path):
    async def scenario():
        registry = ToolRegistry()
        sandbox = LocalSandbox(workdir=str(tmp_path), timeout=3)
        register_code_tools(registry, sandbox)
        goal = {"workspace": str(tmp_path), "checks": [{"type": "command", "command": "echo success && exit 7"},
                                                      {"type": "artifact", "path": "missing.txt"}]}
        judge = AsyncMock()
        try:
            verdict = await verify_with_checks(goal, [], workspace=lambda: tmp_path, execute=registry.execute,
                                               save=AsyncMock(return_value=True), judge=judge)
            assert not verdict["met"] and "Exit code 7" in verdict["evidence"] and "missing" in verdict["evidence"]
            execute = AsyncMock()
            rows = await evaluate_checks(goal, lambda: tmp_path.parent, execute)
            assert all(r["state"] == "pending" for r in rows)
            execute.assert_not_awaited()
            judge.assert_not_awaited()
        finally:
            await sandbox.close()
    asyncio.run(scenario())


def test_store_fences_old_verdicts_and_model_cannot_weaken_checks(tmp_path):
    store = TaskStore(tmp_path / "tasks.sqlite")
    goal = store.set_goal("s", "Required artifact", checks=[{"type": "artifact", "path": "out.txt"}], workspace=tmp_path)
    ident = goal["id"]
    claim = {"met": True, "evidence": "Looks done"}
    assert store.record_goal_round(ident, claim)["round"] == 0
    receipts = [{"check": goal["checks"][0], "state": "passed", "detail": "5 bytes"}]
    first, second = store.begin_goal_checks(ident), store.begin_goal_checks(ident)
    assert not store.save_goal_checks(ident, first, receipts)
    assert not store.save_goal_checks(ident, second, [])
    assert store.save_goal_checks(ident, second, receipts)
    store.pause_goal("s")
    store.resume_goal("s")
    assert store.record_goal_round(ident, claim, check_token=second)["status"] == "active"
    registry = ToolRegistry()
    register_goal_tools(registry, store, lambda: "s", workspace=lambda: tmp_path)
    for args in ({"action": "set", "objective": "Easier objective"}, {"action": "clear"}):
        result = asyncio.run(registry.execute("goal", args))
        assert result["error"] and store.active_goal_for_session("s")["id"] == ident
    assert store.clear_goal("s", allow_gated=True)["status"] == "cleared"


def test_existing_free_text_goal_survives_migration(tmp_path):
    db_path = tmp_path / "tasks.db"
    with sqlite3.connect(db_path) as db:
        db.execute("""CREATE TABLE session_goals(id TEXT PRIMARY KEY,session_id TEXT,objective TEXT,criteria TEXT,
                   status TEXT,round INTEGER,max_rounds INTEGER,last_verdict_json TEXT,history_json TEXT,
                   created_at TEXT,updated_at TEXT,finished_at TEXT)""")
        db.execute("INSERT INTO session_goals VALUES ('old','s','original','free text','active',1,4,'{}','[]','x','x',NULL)")
    store = TaskStore(db_path)
    restored = store.active_goal_for_session("s")
    assert (restored["round"], restored["checks"], restored["criteria"]) == (1, [], "free text")
    assert store.record_goal_round("old", {"met": True, "evidence": "existing verifier"})["status"] == "completed"


def test_model_proposed_checks_show_the_exact_command_and_workspace_before_creation(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    registry = ToolRegistry()
    register_goal_tools(registry, store, lambda: "s", workspace=lambda: tmp_path)
    approval = AsyncMock(side_effect=["deny", "once"])
    registry.set_approval_handler(approval)
    args = {"action": "set", "objective": "Build the report", "checks": [
        {"type": "artifact", "path": "report.txt"}, {"type": "command", "command": "echo built > report.txt"}]}
    assert asyncio.run(registry.execute("goal", args))["error"]
    assert store.active_goal_for_session("s") is None
    assert not asyncio.run(registry.execute("goal", args))["error"]
    card = approval.call_args.args[0]
    assert card["choices"] == ["once", "deny"]
    assert str(tmp_path) in card["approval_summary"] and "echo built > report.txt" in card["approval_summary"]

    async def verify():
        sandbox = LocalSandbox(workdir=str(tmp_path), timeout=3)
        shell = ToolRegistry()
        register_code_tools(shell, sandbox)
        try:
            return await evaluate_checks(store.active_goal_for_session("s"), lambda: tmp_path, shell.execute)
        finally:
            await sandbox.close()

    rows = asyncio.run(verify())
    assert [r["state"] for r in rows] == ["passed", "passed"]
    assert [r["check"] for r in rows] == args["checks"] and (tmp_path / "report.txt").read_text().strip() == "built"
