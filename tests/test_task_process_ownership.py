"""Opening another conversation must not fence the backend doing the work."""
import multiprocessing
import sqlite3

import pytest

from agent.runtime.agent_team import AgentTeamRuntime, AgentTeamStore
from agent.runtime.task_store import TaskStore


def _start(path, session):
    tasks = TaskStore(path)
    run = tasks.start_run(session, "parent", session_id=session)
    tasks.claim_tool(run["id"], "write_file", {}, "write")
    runtime = AgentTeamRuntime(path)
    team = runtime.store.create_team(run["id"], session_id=session, name="workers", goal="review")
    member = runtime.store.register_agent(
        team["id"], name="worker", role="review", mode="explorer", parent_agent_id=team["lead_agent_id"],
    )
    runtime.store.bind_agent(member["id"], "worker-process")
    runtime.store.start_episode(member["id"], model="fixture", start_turn=0)
    return tasks, runtime, run["id"], team, member["id"]


def _assert_live(tasks, teams, run_id, team, member):
    task = tasks.get_task(run_id)
    assert task["status"] == "running" and task["steps"][0]["status"] == "running"
    assert teams.get_agent(member)["status"] == "running"
    details = teams.get_team(team["id"])
    assert details["status"] == "active"
    assert details["episodes"][0]["outcome"] == "running"


def test_same_process_runtime_preserves_live_conversations(tmp_path):
    path = tmp_path / "tasks.db"
    tasks, first, run, team, member = _start(path, "first")
    other_tasks, second, *_ = _start(path, "second")
    _assert_live(tasks, second.store, run, team, member)
    assert other_tasks.recover_interrupted() == 0
    assert second.store.recover_interrupted() == 0
    first.send(team, target="worker", kind="text", body="continue")
    assert first.store.read_messages(member)[0]["body"] == "continue"


def test_reopening_a_task_store_does_not_interrupt_a_live_claim(tmp_path):
    path = tmp_path / "tasks.db"
    tasks = TaskStore(path)
    run_id = tasks.start_run("one", "write", session_id="scope")["id"]
    claim = tasks.claim_tool(run_id, "edit_file", {}, "write")
    assert TaskStore(path).recover_interrupted(session_id="scope") == 0
    assert tasks.get_task(run_id)["steps"][0]["status"] == "running"
    tasks.finish_step(claim.step_id, output={"output": "done"})
    assert tasks.claim_tool(run_id, "edit_file", {}, "write").action == "cached"


def _other_backend(path, channel):
    with channel:
        tasks, runtime, run, team, member = _start(path, "child")
        channel.send((run, team, member))
        assert channel.recv() == "continue"
        runtime.send(team, target="worker", kind="text", body="still running")
        channel.send(runtime.store.read_messages(member)[0]["body"])
        assert channel.recv() == "finish parent"
        tasks.finish_run(run, "completed")
        follow_up = tasks.start_run("follow-up", "more work", session_id="child")
        tasks.claim_tool(follow_up["id"], "send", {}, "write")
        channel.send(follow_up["id"])
        channel.recv()


def test_another_backend_cannot_recover_or_adopt_live_work_but_recovers_after_a_crash(tmp_path):
    path = tmp_path / "tasks.db"
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_other_backend, args=(path, child))
    process.start()
    child.close()
    try:
        assert parent.poll(15)
        run, team, member = parent.recv()
        tasks, ours, local_run, local_team, local_member = _start(path, "ours")
        _assert_live(tasks, ours.store, run, team, member)
        assert tasks.recover_interrupted(session_id="child", session_path=tmp_path / "child.json") == 0
        assert TaskStore(path).recover_interrupted() == 0
        parent.send("continue")
        assert parent.poll(15) and parent.recv() == "still running"
        parent.send("finish parent")
        assert parent.poll(15)
        pending = parent.recv()

        next_run = tasks.start_run("another", "same session", session_id="child")
        with pytest.raises(ValueError, match="another process"):
            ours.store.resume_team(team["id"], new_owner_task_id=next_run["id"], session_id="child",
                                   live_process_ids=set())
        assert ours.store.get_agent(member)["status"] == "running"
        assert ours.store.get_team(team["id"])["owner_task_id"] == run
    finally:
        if process.is_alive():
            process.kill()
        process.join(10)
        parent.close()
    assert process.exitcode not in (0, None)

    recovered = AgentTeamRuntime(path).store
    assert recovered.get_agent(member)["status"] == "interrupted"
    assert recovered.get_team(team["id"])["episodes"][0]["outcome"] == "interrupted"
    assert recovered.recover_interrupted() == 0
    assert tasks.recover_interrupted(session_id="child") == 1
    assert tasks.get_task(pending)["status"] == "interrupted"
    assert tasks.get_task(pending)["steps"][0]["status"] == "unknown"
    assert tasks.claim_tool(pending, "send", {}, "write").action == "uncertain"
    assert tasks.get_task(next_run["id"])["status"] == "running"
    _assert_live(tasks, recovered, local_run, local_team, local_member)


def test_ownerless_legacy_journals_wait_for_their_conversation(tmp_path):
    path = tmp_path / "tasks.db"
    tasks, _, run, team, member = _start(path, "old")
    with sqlite3.connect(path) as db:
        for table in ("task_runs", "team_agents"):
            if any(row[1] == "owner_process" for row in db.execute(f"PRAGMA table_info({table})")):
                db.execute(f"ALTER TABLE {table} DROP COLUMN owner_process")
    migrated = TaskStore(path)
    other = AgentTeamRuntime(path)
    assert migrated.recover_interrupted() == 0
    _assert_live(tasks, other.store, run, team, member)
    assert migrated.recover_interrupted(session_id="old", session_path=tmp_path / "old.json") == 1
    assert migrated.get_task(run)["steps"][0]["status"] == "unknown"
    next_run = migrated.start_run("continue", "continue", session_id="old")
    adopted = AgentTeamStore(path).resume_team(
        team["id"], new_owner_task_id=next_run["id"], session_id="old", live_process_ids=set(),
    )
    assert adopted["status"] == "active"
    assert other.store.get_agent(member)["status"] == "interrupted"
    assert other.store.get_agent(team["lead_agent_id"])["status"] == "running"


def test_reused_pid_fences_only_the_old_incarnation_and_restart_records_the_new_one(tmp_path, monkeypatch):
    from agent.runtime import process_identity

    path = tmp_path / "tasks.db"
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "before")
    tasks, teams, run, team, member = _start(path, "old")
    # Unknown is not proof of death.
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "")
    assert tasks.recover_interrupted() == 0
    assert teams.store.recover_interrupted() == 0
    _assert_live(tasks, teams.store, run, team, member)

    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "after")
    assert tasks.recover_interrupted() == 1
    assert teams.store.recover_interrupted() == 2
    new = tasks.start_run("another", "continue", session_id="old")
    adopted = teams.store.resume_team(team["id"], new_owner_task_id=new["id"], session_id="old")
    assert "owner_process" not in new
    assert all("owner_process" not in agent for agent in adopted["agents"])
    teams.store.prepare_agent_restart(team["id"], "worker")
    assert teams.store.recover_interrupted() == 0
    assert teams.store.get_agent(member)["status"] == "starting"
    assert tasks.prepare_resume(run)["status"] == "running"
    assert tasks.recover_interrupted() == 0


def test_one_dead_worker_does_not_interrupt_a_live_lead(tmp_path, monkeypatch):
    from agent.runtime import process_identity

    path = tmp_path / "tasks.db"
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "lead")
    runtime = AgentTeamRuntime(path)
    team = runtime.store.create_team("parent", session_id="current", name="team", goal="finish")
    with monkeypatch.context() as patch:
        patch.setattr(process_identity, "_live_start_token", lambda pid: "previous")
        runtime.store.register_agent(
            team["id"], name="worker", role="review", mode="explorer", parent_agent_id=team["lead_agent_id"],
        )
    assert runtime.store.recover_interrupted() == 1
    state = runtime.store.get_team(team["id"])
    assert state["status"] == "active"
    assert {a["name"]: a["status"] for a in state["agents"]} == {"lead": "running", "worker": "interrupted"}


@pytest.mark.parametrize("transition", ["unblock", "verify"])
def test_reactivated_task_records_the_new_owner(tmp_path, monkeypatch, transition):
    from agent.runtime import process_identity

    tasks = TaskStore(tmp_path / "tasks.db")
    with monkeypatch.context() as patch:
        patch.setattr(process_identity, "_live_start_token", lambda pid: "gone")
        run_id = tasks.start_run("parent", "work")["id"]
        if transition == "unblock":
            tasks.block_run(run_id, "input")
        else:
            tasks.finish_run(run_id, "completed")
    if transition == "unblock":
        tasks.unblock_run(run_id)
    else:
        tasks.verify_completion(run_id, passed=False)
    assert tasks.recover_interrupted() == 0
    assert tasks.get_task(run_id)["status"] == "running"


def _legacy_writer(path, channel):
    from agent.ui.session_ownership import claim_session

    with channel:
        lease = claim_session(path)
        channel.send(lease.owns(path))
        channel.recv()


def test_ownerless_legacy_tasks_are_not_recovered_under_another_writer(tmp_path):
    session = tmp_path / "old.json"
    tasks = TaskStore(tmp_path / "tasks.db")
    run = tasks.start_run("previous", "legacy", session_id="old")
    with sqlite3.connect(tasks.path) as db:
        db.execute("UPDATE task_runs SET owner_process=''")
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_legacy_writer, args=(session, child))
    process.start()
    child.close()
    try:
        assert parent.poll(15) and parent.recv()
        assert tasks.recover_interrupted(session_id="old", session_path=session) == 0
        assert tasks.get_task(run["id"])["status"] == "running"
    finally:
        parent.send("end")
        parent.close()
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join(10)
    assert process.exitcode == 0
    assert tasks.recover_interrupted(session_id="old", session_path=session) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_recovery_and_adoption_check_the_session_directory(tmp_path, monkeypatch, legacy):
    from agent.runtime import process_identity
    from agent.runtime.session_identity import session_key
    from agent.runtime.tools.delegate import DelegateMailboxStore

    tasks = TaskStore(tmp_path / "tasks.db")
    teams = AgentTeamStore(tasks.path)
    store = DelegateMailboxStore(tasks.path)
    first = tmp_path / "first" / "work.json"
    other = tmp_path / "other" / "work.json"
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "original")
    run = tasks.start_run("original", "assign", session_id="work", session_path=None if legacy else first)["id"]
    if legacy:
        tasks.checkpoint(run, {"saved_prefix": {"session": session_key(first)}})
    team = teams.create_team(run, session_id="work", name="first", goal="finish")
    worker = teams.register_agent(team["id"], name="worker", role="review", mode="explorer",
                                  parent_agent_id=team["lead_agent_id"])
    teams.bind_agent(worker["id"], "worker")
    teams.set_agent_status(worker["id"], "completed")
    store.upsert(run, {"process_id": "worker", "session_id": "work", "status": "completed",
                       "payload": {"result": "first-only"}})
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "restarted")
    assert not tasks.recover_interrupted(session_id="work", session_path=other)
    assert tasks.recover_interrupted(session_id="work", session_path=first) == 1
    before = store.rows()
    current = tasks.start_run("other", "check", session_id="work", session_path=other)
    with pytest.raises(ValueError, match="another session"):
        teams.resume_team(team["id"], new_owner_task_id=current["id"], session_id="work")
    assert store.rows() == before and teams.get_team(team["id"])["owner_task_id"] == run
    owner = tasks.start_run("correct", "check", session_id="work", session_path=first)
    teams.resume_team(team["id"], new_owner_task_id=owner["id"], session_id="work")
    assert store.rows()[0]["owner_task_id"] == owner["id"]


def test_standalone_team_adoption_uses_checkpoints_before_task_store_migration(tmp_path):
    from agent.runtime.session_identity import session_key
    from agent.runtime.tools.delegate import DelegateMailboxStore

    path = tmp_path / "tasks.db"
    tasks = TaskStore(path)
    teams = AgentTeamStore(path)
    store = DelegateMailboxStore(path)

    def start(folder):
        task = tasks.start_run(folder, "work", session_id="work")["id"]
        tasks.checkpoint(task, {"saved_prefix": {"session": session_key(tmp_path / folder / "work.json")}})
        return task

    original = start("first")
    team = teams.create_team(original, session_id="work", name="first", goal="finish")
    worker = teams.register_agent(team["id"], name="worker", role="review", mode="explorer",
                                  parent_agent_id=team["lead_agent_id"])
    teams.bind_agent(worker["id"], "worker")
    teams.set_agent_status(worker["id"], "completed")
    store.upsert(original, {"process_id": "worker", "session_id": "work", "status": "completed",
                            "payload": {"result": "pending report"}})
    tasks.finish_run(original, "completed")
    other = start("elsewhere")
    current = start("first")
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE task_runs DROP COLUMN session_path_key")
        db.execute("ALTER TABLE task_runs DROP COLUMN owner_process")

    reopened = AgentTeamStore(path)
    with pytest.raises(ValueError, match="another session"):
        reopened.resume_team(team["id"], new_owner_task_id=other, session_id="work")
    assert store.rows()[0]["owner_task_id"] == original
    reopened.resume_team(team["id"], new_owner_task_id=current, session_id="work")
    [report] = store.rows()
    assert report["owner_task_id"] == current and not report["delivered"]
    assert report["payload"]["result"] == "pending report"
