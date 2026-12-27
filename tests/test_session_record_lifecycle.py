"""File, task, working-memory and archive identities follow one conversation."""

import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent.cli import sessions
from agent.runtime.conversation_branches import ConversationBranches, branch_scope
from agent.runtime.message_source import message_source_ref
from agent.runtime.session_identity import session_key
from agent.runtime.session_recall import SessionRecall
from agent.runtime.session_store import SessionStore
from agent.runtime.task_store import TaskStore
from agent.ui.session_actions import act


@pytest.fixture
def stores(tmp_path, monkeypatch):
    root = tmp_path / "prepared"
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setenv("AGENT_SESSION_DIR", str(root))
    monkeypatch.setenv("AGENT_TASK_DB", str(tmp_path / "tasks.db"))
    monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(sessions, "SESSION_DIR", root)
    tasks = TaskStore()
    recall = SessionRecall()
    recall.init_db()
    with closing(sqlite3.connect(tmp_path / "memory.db")) as db:
        db.execute("CREATE TABLE working_memories (session_id TEXT PRIMARY KEY, data_json TEXT, updated_at TEXT)")
        db.executemany("INSERT INTO working_memories VALUES (?, '{}', 'now')", [("original",), ("sibling",)])
        db.commit()
    try:
        yield SimpleNamespace(tasks=tasks, recall=recall, folder=root, memory=tmp_path / "memory.db")
    finally:
        recall.close()


def work_sessions(stores):
    with closing(sqlite3.connect(stores.memory)) as db:
        return {row[0] for row in db.execute("SELECT session_id FROM working_memories")}


def seed(stores, name="original", *, custom_title=""):
    path = sessions.session_path(name)
    messages = [{"role": "user", "content": name}, {"role": "assistant", "content": "recorded"}]
    SessionStore(path).save({"messages": messages, "workspace": str(path.parent)})
    tasks = stores.tasks
    goal = tasks.set_goal(name, "create " + name)
    task = tasks.start_run("turn-" + name, "request", session_id=name)
    step = tasks.start_step(task["id"], "test", "tool", name="read")
    tasks.finish_step(step["id"], output={"value": name})
    tasks.checkpoint(task["id"], {"phase": "turn_complete", "reply_ref": {"session_key": session_key(path)},
                                  "saved_prefix": {"session": session_key(path), "last": "intact"}})
    tasks.finish_run(task["id"], "completed")
    sid = stores.recall.get_or_create_session(name, title=custom_title or name)
    mid = stores.recall.log_message(sid, "user", "archiveword" + name + " 邮件")
    return SimpleNamespace(path=path, goal=goal["id"], task=task["id"], sid=sid, mid=mid, messages=messages)


@pytest.mark.parametrize("desktop", [True, False])
def test_delete_forgets_task_progress_goals_and_search_without_touching_neighbours(stores, desktop):
    record = seed(stores)
    sibling = seed(stores, "sibling")
    recall, tasks = stores.recall, stores.tasks
    assert recall.search("archivewordoriginal")
    if desktop:
        from test_gui_session_actions import _cli
        assert _cli({"action": "delete", "name": "original", "mode": "work"})["ok"]
    else:
        sessions.delete_session("original")
    assert not SessionStore(record.path).exists
    assert not recall.search("archivewordoriginal")
    assert [row["session_id"] for row in recall.browse()] == [sibling.sid]
    assert not recall.search("邮件", sessions=[record.sid])
    assert not tasks.get_task(record.task) and not tasks.get_goal(record.goal)
    with closing(sqlite3.connect(tasks.path)) as db:
        for table in ("steps", "task_events"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE run_id=?", (record.task,)).fetchone()
    assert tasks.active_goal_for_session("sibling")["id"] == sibling.goal
    assert tasks.get_task(sibling.task)["steps"][0]["status"] == "completed"
    assert work_sessions(stores) == {"sibling"}
    SessionStore(record.path).save({"messages": [{"role": "user", "content": "fresh"}]})
    assert not tasks.active_goal_for_session("original")
    assert not tasks.latest_task_for_session("original")
    assert recall.get_or_create_session("original") != record.sid


@pytest.mark.parametrize("title", ["", "custom label"])
def test_rename_keeps_one_archive_with_the_same_messages_goal_and_task(stores, title):
    record = seed(stores, custom_title=title)
    new = sessions.session_path("新版")
    sessions.rename_session("original", "新版")
    assert not SessionStore(record.path).exists and SessionStore(new).exists
    assert stores.tasks.active_goal_for_session("original") is None
    assert stores.tasks.active_goal_for_session("新版")["id"] == record.goal
    task = stores.tasks.get_task(record.task)
    assert task["session_id"] == "新版"
    assert task["checkpoint"]["reply_ref"]["session_key"] == session_key(new)
    assert task["checkpoint"]["saved_prefix"] == {"session": session_key(new), "last": "intact"}
    assert work_sessions(stores) == {"新版", "sibling"}
    assert stores.recall.get_or_create_session("新版") == record.sid
    assert stores.recall.browse()[0]["title"] == title
    assert stores.recall.search("archivewordoriginal")[0]["message_id"] == record.mid
    assert stores.recall.get_or_create_session("original") != record.sid
    sessions.delete_session("新版")
    assert not stores.tasks.get_task(record.task) and not stores.recall.search("archivewordoriginal")


def test_desktop_preview_and_delete_leave_a_pending_branch_report_with_its_owner(stores):
    from test_gui_session_actions import _cli
    from agent.runtime.tools.delegate import DelegateMailboxStore

    record = seed(stores)
    versions = ConversationBranches(record.path)
    ticket = versions.prepare_retry(message_source_ref(record.messages[-1], 1), branch_id="main", expected_revision=0)
    branch = ticket["candidate_branch_id"]
    alt = ticket["seed"]
    alt["messages"].append({"role": "assistant", "content": "alternate"})
    SessionStore(record.path, branch_id=branch).save(alt)
    versions.finish_candidate(branch)
    scope = branch_scope(record.path, branch)
    owner = stores.tasks.start_run("branch-job", "survey", session_id=scope, session_path=record.path)
    stores.tasks.finish_run(owner["id"], "completed")
    box = DelegateMailboxStore(stores.tasks.path)
    box.upsert(owner["id"], {"process_id": "unread", "session_id": scope, "status": "completed",
                             "payload": {"result": "for the alternate branch"}})
    before = box.rows()
    assert _cli({"action": "export", "name": "original"})["ok"]
    denied = _cli({"action": "delete", "name": "original"})
    assert not denied["ok"] and "background" in denied["error"].lower()
    assert box.rows() == before and SessionStore(record.path, branch_id=branch).exists
    assert stores.tasks.get_goal(record.goal) and stores.recall.search("archivewordoriginal")
    box.mark_delivered(owner["id"], "unread")
    assert _cli({"action": "delete", "name": "original"})["ok"]
    assert not box.rows() and not SessionStore(record.path).exists


@pytest.mark.parametrize("other_directory", [False, True])
def test_delete_removes_version_goals_and_runs_but_no_other_session(stores, other_directory):
    record = seed(stores)
    versions = ConversationBranches(record.path)
    ticket = versions.prepare_retry(message_source_ref(record.messages[-1], 1), branch_id="main", expected_revision=0)
    branch = ticket["candidate_branch_id"]
    alt = ticket["seed"]
    alt["messages"].append({"role": "assistant", "content": "alternate"})
    SessionStore(record.path, branch_id=branch).save(alt)
    versions.finish_candidate(branch)
    version = branch_scope(record.path, branch)
    goal = stores.tasks.set_goal(version, "version only")
    task = stores.tasks.start_run("in-version", "private work", session_id=version)
    stores.tasks.finish_run(task["id"], "completed")
    with closing(sqlite3.connect(stores.memory)) as db, db:
        db.execute("INSERT INTO working_memories VALUES (?, '{}', 'now')", (version,))
    if other_directory:
        remote = stores.folder.parent / "elsewhere" / record.path.name
        SessionStore(remote).save({"messages": record.messages})
        other = stores.tasks.start_run("other", "elsewhere", session_id=record.path.stem, session_path=remote)
        stores.tasks.finish_run(other["id"], "completed")
    unrelated = stores.tasks.set_goal(version + "_extra", "unrelated")
    act({"action": "delete", "name": "original"})
    assert not stores.tasks.get_goal(goal["id"]) and not stores.tasks.get_task(task["id"])
    assert version not in work_sessions(stores)
    if other_directory:
        assert stores.tasks.get_task(other["id"]) and SessionStore(remote).exists
    assert stores.tasks.get_goal(unrelated["id"])


@pytest.mark.parametrize("blocker", ["goal", "archive", "task", "work", "refuse_sql", "bad_media"])
def test_unrelated_destination_or_cleanup_refusal_rolls_back_all_session_state(stores, blocker):
    record = seed(stores)
    if blocker == "goal":
        stores.tasks.set_goal("other", "unrelated")
    elif blocker == "archive":
        stores.recall.get_or_create_session("other")
    elif blocker == "task":
        stores.tasks.start_run("other", "unrelated", session_id="other")
    elif blocker == "work":
        with closing(sqlite3.connect(stores.memory)) as db:
            db.execute("INSERT INTO working_memories VALUES ('other', '{}', 'now')")
            db.commit()
    elif blocker == "refuse_sql":
        with closing(sqlite3.connect(stores.recall.db_path)) as db:
            db.execute("CREATE TRIGGER refuse BEFORE DELETE ON messages BEGIN SELECT raise(ABORT, 'refused'); END")
    else:
        folder = SessionStore(record.path).appshot_media.path
        folder.mkdir(mode=0o700)
        (folder / "unknown.txt").write_text("unowned")
    with pytest.raises((OSError, ValueError)):
        if blocker in {"refuse_sql", "bad_media"}:
            sessions.delete_session("original")
        else:
            sessions.rename_session("original", "other")
    assert SessionStore(record.path).exists and not sessions.session_exists("other")
    assert stores.recall.get_or_create_session("original") == record.sid
    assert stores.recall.search("archivewordoriginal")
    assert stores.tasks.get_goal(record.goal)["session_id"] == "original"
    assert stores.tasks.get_task(record.task)["session_id"] == "original"
    assert "original" in work_sessions(stores)


@pytest.mark.parametrize("reuse", [False, True])
def test_running_backend_renames_active_goal_and_deletes_inactive_work(stores, tmp_path, reuse):
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
    from test_session_lifecycle_protocol import send

    record = seed(stores)
    if reuse:
        previous = stores.recall.get_or_create_session("revised")
        stores.recall.log_message(previous, "user", "retired-only")
    stores.tasks.pause_goal("original")
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, 9, "original", workdir=stores.folder,
        env_overrides={k: os.environ[k] for k in (
            "ASTRA_HOME", "AGENT_MEMORY_PATH", "AGENT_SESSION_DIR", "AGENT_TASK_DB",
            "ASTRA_SESSION_RECALL_DB", "ASTRA_ENV_FILE")})

    def command(text):
        send(proc, {"type": "command", "cmd": text})
        result = wait(lambda e: e["type"] == "tool_result" and e["name"] == text.split()[0][1:])
        assert not result.get("error"), result
        return result["output"]

    try:
        wait(lambda e: e["type"] == "startup_banner")
        output = command("/session rename original revised")
        assert ("全局搜索" in output) == reuse
        assert "create original" in command("/goal")
        assert stores.recall.get_or_create_session("revised") == record.sid
        command("/session separate")
        command("/session delete revised")
        assert bool(stores.recall.search("retired-only")) == reuse
        assert not stores.tasks.get_goal(record.goal) and not stores.tasks.get_task(record.task)
        assert not stores.recall.search("archivewordoriginal")
        command("/session revised")
        assert "create original" not in command("/goal")
    finally:
        _stop_protocol_backend(proc)


@pytest.mark.parametrize("target", ["work", "minimal"])
def test_colliding_work_and_minimal_task_names_are_owned_by_their_physical_sessions(stores, target):
    paths = {"work": sessions.session_path("shared"), "minimal": sessions.minimal_session_path("shared")}
    runs = {}
    for mode, path in paths.items():
        SessionStore(path).save({"messages": [{"role": "user", "content": mode}]})
        runs[mode] = stores.tasks.start_run(mode, mode, session_id="shared", session_path=path)["id"]
        stores.tasks.finish_run(runs[mode], "completed")
    goal = stores.tasks.set_goal("shared", "work goal")
    sid = stores.recall.get_or_create_session("shared")
    stores.recall.log_message(sid, "user", "sharedarchive")
    act({"action": "delete", "name": "shared", "mode": target})
    for mode, path in paths.items():
        assert SessionStore(path).exists == (mode != target)
        assert bool(stores.tasks.get_task(runs[mode])) == (mode != target)
    assert bool(stores.tasks.get_goal(goal["id"])) == (target != "work")
    assert bool(stores.recall.search("sharedarchive")) == (target != "work")


def test_rename_failure_restores_the_original_journal_and_associated_records(stores, monkeypatch):
    record = seed(stores)
    before = {p: p.read_bytes() for p in SessionStore(record.path).related_paths() if p.is_file()}
    header = SessionStore(record.path).header_path
    assert header in before
    rename = type(header).rename

    def fail_after_journal(self, destination):
        if self == header:
            raise OSError("fixture rename failure")
        return rename(self, destination)

    monkeypatch.setattr(type(header), "rename", fail_after_journal)
    with pytest.raises(OSError, match="fixture"):
        sessions.rename_session("original", "other")
    assert not SessionStore(sessions.session_path("other")).exists
    assert {p: p.read_bytes() for p in before} == before
    assert stores.tasks.active_goal_for_session("original")["id"] == record.goal
    assert stores.recall.get_or_create_session("original") == record.sid


@pytest.mark.parametrize("entry", ["staged", "renamed", "closing", "legacy", "snapshot"])
def test_deleted_conversation_cannot_be_revived_by_its_adopted_writer(stores, entry):
    from agent.runtime.context import AgentContext
    from agent.runtime.session_store import SessionWriteConflict

    record = seed(stores)
    context = AgentContext(enforce_session_ownership=False)
    name = "original"
    if entry in {"legacy", "snapshot"}:
        sessions.delete_session(name)
        saved = record.path if entry == "legacy" else SessionStore(record.path).snapshot_path
        saved.write_text('{"messages": [{"role": "user", "content": "original"}]}', encoding="utf-8")
    if entry == "staged":
        context.adopt_session(context.stage_session(str(record.path)))
    else:
        context.set_session(str(record.path))
        assert context.load()
        if entry == "renamed":
            name = "moved"
            sessions.rename_session("original", name)
            context.follow_session_rename(str(sessions.session_path(name)))
        elif entry == "closing":
            context.add_user("start a run")
            context.save()
    path = sessions.session_path(name)
    assert SessionStore(path).exists
    assert context.messages[0]["content"] == "original"
    sessions.delete_session(name)
    context.record_session_end("closed")
    assert not SessionStore(path).exists
    context.add_user("late reply")
    with pytest.raises(SessionWriteConflict):
        context.save()
    assert not SessionStore(path).exists
    assert not stores.recall.search("archivewordoriginal")


def _classic_agent(context):
    from unittest.mock import Mock

    from agent.runtime.llm import LLMClient
    from agent.runtime.react import ReActAgent
    from agent.runtime.tools.registry import ToolRegistry

    agent = ReActAgent("fixture", Mock(spec=LLMClient, config=None), ToolRegistry())
    agent.context = context
    return agent


def test_classic_current_rename_preserves_the_live_history_workspace_and_lifecycle(stores):
    import asyncio

    from agent.cli.main import handle_slash
    from agent.runtime.context import AgentContext
    from agent.ui.session_ownership import session_may_be_in_use

    record = seed(stores)
    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(record.path))
    assert ctx.load()
    ctx.record_session_start()
    ctx.workspace = str(stores.folder)
    ctx.remember_request(list(ctx.messages), [], model="fixture")
    asyncio.run(handle_slash("/session rename original renamed", _classic_agent(ctx)))
    target = sessions.session_path("renamed")
    assert ctx.session_path == str(target)
    assert session_may_be_in_use(target) and not session_may_be_in_use(record.path)
    assert ctx.workspace == str(stores.folder)
    assert ctx.saved_prefix()["count"] == len(record.messages)
    ctx.add_user("continue")
    ctx.save()
    ctx.record_session_end("test")
    assert not SessionStore(record.path).exists
    store = SessionStore(target)
    assert [m["content"] for m in store.load(readonly=True)["messages"]] == ["original", "recorded", "continue"]
    assert [e["type"] for e in store.lifecycle_events()][-2:] == ["session_started", "session_ended"]


def test_legacy_task_with_two_possible_owners_is_not_deleted_by_guessing(stores):
    for path in (sessions.session_path("shared"), sessions.minimal_session_path("shared")):
        SessionStore(path).save({"messages": [{"role": "user", "content": "keep"}]})
    legacy = stores.tasks.start_run("legacy", "old work", session_id="shared")
    with pytest.raises(OSError, match="legacy task"):
        sessions.delete_session("shared")
    assert stores.tasks.get_task(legacy["id"])
    assert sessions.session_exists("shared") and sessions.minimal_session_exists("shared")


@pytest.mark.parametrize("operation", ["delete", "rename"])
def test_case_alias_cannot_orphan_records_or_merge_distinct_names(stores, operation):
    actual = seed(stores, "Casual")
    alias = sessions.session_path("casual")
    sensitive = not SessionStore(alias).exists
    affected = seed(stores, "casual") if sensitive else actual
    if operation == "rename":
        sessions.rename_session("casual", "revised")
        assert stores.tasks.active_goal_for_session("revised")["id"] == affected.goal
        assert stores.tasks.get_task(affected.task)["session_id"] == "revised"
        assert stores.recall.get_or_create_session("revised") == affected.sid
    else:
        sessions.delete_session("casual")
        assert not stores.tasks.get_goal(affected.goal)
        assert not stores.tasks.get_task(affected.task)
        assert not any(r["session_id"] == affected.sid for r in stores.recall.browse())
    assert stores.tasks.active_goal_for_session(affected.path.stem) is None
    if sensitive:
        assert SessionStore(actual.path).exists
        assert stores.tasks.active_goal_for_session("Casual")["id"] == actual.goal
        assert stores.recall.get_or_create_session("Casual") == actual.sid


@pytest.mark.parametrize("action", ["delete", "rename", "open"])
def test_classic_commands_resolve_existing_spelling_before_mutating_a_live_conversation(stores, monkeypatch, action):
    import asyncio

    from agent.cli.main import handle_slash
    from agent.runtime.context import AgentContext
    from agent.ui.session_ownership import session_may_be_in_use

    record = seed(stores, "CaseMixed")
    alias = sessions.session_path("casemixed")
    same = SessionStore(alias).exists
    if not same:
        seed(stores, "casemixed")
    if action == "open":
        monkeypatch.setenv("AGENT_SESSION", "casemixed")
        assert sessions.startup_session_path().stem == ("CaseMixed" if same else "casemixed")
        return

    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(record.path))
    assert ctx.load()
    ctx.record_session_start()
    active = _classic_agent(ctx)
    command = "/session delete casemixed" if action == "delete" else "/session rename casemixed revised"
    asyncio.run(handle_slash(command, active))
    moved = same and action == "rename"
    current = sessions.session_path("revised") if moved else record.path
    assert ctx.session_path == str(current)
    assert SessionStore(current).exists and session_may_be_in_use(current)
    ctx.add_user("still here")
    ctx.save()
    assert [m["content"] for m in SessionStore(current).load(readonly=True)["messages"]] == [
        "CaseMixed", "recorded", "still here"]
    assert SessionStore(record.path).exists == (not moved)
    assert stores.tasks.active_goal_for_session(current.stem)["id"] == record.goal
    if not same:
        assert not SessionStore(alias).exists
        assert sessions.session_exists("revised") == (action == "rename")


@pytest.mark.parametrize("target", ["work", "minimal"])
@pytest.mark.parametrize("field,key", [("reply_ref", "session_key"), ("saved_prefix", "session")])
def test_delete_respects_legacy_task_path_even_if_the_other_journal_is_gone(stores, target, field, key):
    paths = {"work": sessions.session_path("shared"), "minimal": sessions.minimal_session_path("shared")}
    SessionStore(paths[target]).save({"messages": [{"role": "user", "content": "current"}]})
    runs = {}
    for mode, path in paths.items():
        # Pre-upgrade task records can outlive their conversation and only
        # identify its physical session through a checkpoint.
        run = stores.tasks.start_run(mode, mode, session_id="shared")
        runs[mode] = run["id"]
        stores.tasks.checkpoint(run["id"], {field: {key: session_key(path)}})
        stores.tasks.finish_run(run["id"], "completed")

    act({"action": "delete", "name": "shared", "mode": target})
    reopened = TaskStore()
    assert not SessionStore(paths[target]).exists
    for mode, run_id in runs.items():
        assert bool(reopened.get_task(run_id)) == (mode != target)


@pytest.mark.parametrize("failure", ["malformed", "locked", "transaction", "transaction_media"])
def test_failed_delete_preserves_journal_and_owning_records(stores, monkeypatch, failure):
    from contextlib import contextmanager
    from agent.ui import session_actions

    record = seed(stores)
    store = SessionStore(record.path)
    expected_image = None
    if failure == "transaction_media":
        from test_appshot_windows_media import PNG

        if os.name == "nt":
            from pathlib import Path
            helper = os.environ.get("ASTRA_COMPUTER_HELPER_PATH") or (
                Path(__file__).resolve().parents[1] / "native/windows-computer-helper/.build"
                / "x86_64-unknown-windows-msvc/debug/AstraWindowsComputerHelper.exe")
            if not Path(helper).with_name("AstraWindowsNative.dll").is_file():
                pytest.skip("build the native Windows helper for the media case")
            monkeypatch.setenv("ASTRA_COMPUTER_HELPER_PATH", str(helper))
        ref = store.appshot_media.put(PNG, 1, 1)
        record.messages.append({"role": "user", "content": [{"type": "appshot_image", "appshot_image": ref}]})
        store.save({"messages": record.messages, "workspace": str(record.path.parent)})
        expected_image = store.appshot_media.hydrate(ref)

    if failure == "malformed":
        # A folder in place of an optional artifact used to fail after deletion of the main journal.
        store.diagnostic_path.mkdir(parents=True)
    elif failure == "locked":
        # Some platforms refuse moving or deleting a file in use.
        path = store.header_path
        rename, unlink = type(path).rename, type(path).unlink

        def checked(op):
            def call(self, *args, **kwargs):
                if self == path:
                    raise PermissionError("fixture file in use")
                return op(self, *args, **kwargs)
            return call
        monkeypatch.setattr(type(path), "rename", checked(rename))
        monkeypatch.setattr(type(path), "unlink", checked(unlink))
    else:
        transaction = session_actions.session_records

        @contextmanager
        def refuse_commit(*args, **kwargs):
            with transaction(*args, **kwargs):
                yield
                assert not sessions.list_sessions()
                raise OSError("fixture commit refused")
        monkeypatch.setattr(session_actions, "session_records", refuse_commit)

    before = {p: p.read_bytes() for p in store.related_paths() if p.is_file()}
    with pytest.raises(OSError):
        sessions.delete_session("original")
    assert sessions.list_sessions() == ["original"]
    assert SessionStore(record.path).load(readonly=True)["messages"] == record.messages
    assert {p: p.read_bytes() for p in store.related_paths() if p.is_file()} == before
    assert not list(stores.folder.rglob("*.tmp"))
    if failure == "transaction_media":
        assert expected_image is not None
        saved_image = SessionStore(record.path).load(readonly=True)["messages"][-1]["content"][0]["appshot_image"]
        assert SessionStore(record.path).appshot_media.hydrate(saved_image) == expected_image
        assert list(stores.folder.glob("*.appshot-media")) == [store.appshot_media.path]
    assert stores.recall.get_or_create_session("original") == record.sid
    assert stores.recall.search("archivewordoriginal")
    assert stores.tasks.get_goal(record.goal)["session_id"] == "original"
    assert stores.tasks.get_task(record.task)
    assert "original" in work_sessions(stores)


@pytest.mark.skipif(os.name == "nt", reason="inject POSIX unlink and changed-inventory failures")
@pytest.mark.parametrize("fault", ["unlink", "added"])
def test_post_commit_media_failure_keeps_journal_and_media_away_from_reused_name(stores, monkeypatch, fault):
    from contextlib import contextmanager
    from test_appshot_windows_media import PNG

    from agent.runtime.appshot_media import AppshotMediaError
    from agent.ui import session_actions

    record = seed(stores)
    store = SessionStore(record.path)
    ref = store.appshot_media.put(PNG, 1, 1)
    journal = store.jsonl_path.read_bytes()
    original = session_actions.session_records
    unlink = os.unlink

    @contextmanager
    def inject(*args, **kwargs):
        with original(*args, **kwargs):
            yield
        if fault == "added":
            [folder] = stores.folder.glob("*.appshot-media")
            (folder / "other").write_bytes(b"keep")
        else:
            def refuse(name, *args, **kwargs):
                if name == ref["media_id"] + ".png":
                    raise PermissionError("blocked")
                return unlink(name, *args, **kwargs)
            monkeypatch.setattr(os, "unlink", refuse)

    monkeypatch.setattr(session_actions, "session_records", inject)
    with pytest.raises(OSError) as err:
        sessions.delete_session("original")
    assert not sessions.list_sessions() and not stores.tasks.get_task(record.task)
    assert not stores.recall.search("archivewordoriginal")
    [staged] = stores.folder.glob("*.appshot-media")
    assert staged != store.appshot_media.path and staged.stem in str(err.value)
    assert (staged / (ref["media_id"] + ".png")).read_bytes() == PNG
    if fault == "added":
        assert (staged / "other").read_bytes() == b"keep"
    assert journal in [p.read_bytes() for p in stores.folder.glob(staged.stem + "*.tmp")]
    SessionStore(record.path).save({"messages": [{"role": "user", "content": "new"}]})
    with pytest.raises(AppshotMediaError):
        SessionStore(record.path).appshot_media.hydrate(ref)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permits moving a pinned directory")
@pytest.mark.parametrize("when", ["before_preflight", "during_rollback"])
def test_session_deletion_does_not_adopt_a_substituted_screenshot_directory(stores, monkeypatch, when):
    from contextlib import contextmanager
    from test_appshot_windows_media import PNG

    from agent.runtime.appshot_media import AppshotMediaError, AppshotMediaStore
    from agent.ui import session_actions

    record = seed(stores)
    store = SessionStore(record.path)
    original = store.appshot_media.put(PNG, 1, 1)
    journal = store.jsonl_path.read_bytes()
    displaced = stores.folder / "displaced.appshot-media"
    replacements = []

    def replace():
        [staged] = stores.folder.glob("*.appshot-media")
        staged.rename(displaced)
        replacement = AppshotMediaStore(staged.with_suffix(".json"))
        ref = replacement.put(PNG, 1, 1)
        replacements.append(staged / (ref["media_id"] + ".png"))

    if when == "before_preflight":
        preflight = AppshotMediaStore.pending_delete

        def swapped(*args, **kwargs):
            replace()
            return preflight(*args, **kwargs)

        monkeypatch.setattr(AppshotMediaStore, "pending_delete", swapped)
    else:
        transaction = session_actions.session_records

        @contextmanager
        def refused(*args, **kwargs):
            with transaction(*args, **kwargs):
                yield
                replace()
                raise OSError("commit refused")

        monkeypatch.setattr(session_actions, "session_records", refused)

    with pytest.raises(AppshotMediaError, match="session_media_authority"):
        sessions.delete_session("original")
    assert not store.appshot_media.path.exists()
    assert replacements[0].read_bytes() == PNG
    assert (displaced / (original["media_id"] + ".png")).read_bytes() == PNG
    assert store.jsonl_path.read_bytes() == journal and sessions.list_sessions() == ["original"]
    assert not list(stores.folder.rglob("*.tmp"))
    assert stores.tasks.get_goal(record.goal) and stores.tasks.get_task(record.task)
    assert "original" in work_sessions(stores) and stores.recall.search("archivewordoriginal")


@pytest.mark.parametrize("interference", ["renamed", "restored", "cleanup"])
def test_session_deletion_does_not_adopt_or_remove_another_writers_file(stores, monkeypatch, interference):
    from contextlib import contextmanager
    from agent.ui import session_actions

    record = seed(stores)
    store = SessionStore(record.path)
    journal = store.jsonl_path
    identity = journal.stat()
    body = journal.read_bytes()
    retained = stores.folder / "saved-by-fixture"
    transaction = session_actions.session_records
    replacements = []

    def substitute():
        [temp] = [p for p in stores.folder.iterdir() if os.path.samestat(identity, p.lstat())]
        if interference == "restored":
            replacements.append(journal)
        else:
            temp.rename(retained)
            replacements.append(temp)
        replacements[0].write_bytes(b"other writer")

    @contextmanager
    def inject(*args, **kwargs):
        with transaction(*args, **kwargs):
            yield
            if interference != "cleanup":
                substitute()
                raise OSError("fixture: database commit refused")
        substitute()

    monkeypatch.setattr(session_actions, "session_records", inject)
    with pytest.raises(OSError) as failure:
        sessions.delete_session("original")
    assert replacements[0].read_bytes() == b"other writer"
    assert any(p.is_file() and p.read_bytes() == body for p in stores.folder.iterdir())
    if interference == "cleanup":
        assert "已删除" in str(failure.value)
        assert not store.exists and not stores.tasks.get_task(record.task)
    else:
        assert stores.tasks.get_task(record.task)
        assert stores.recall.search("archivewordoriginal")
        assert not journal.exists() or journal.read_bytes() == b"other writer"


def _load_writer(path, staged):
    from agent.runtime.context import AgentContext

    active = AgentContext(enforce_session_ownership=False)
    if staged:
        active.adopt_session(active.stage_session(str(path)))
    else:
        active.set_session(str(path))
        assert active.load()
    return active


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("unreadable", ["snapshot_path", "jsonl_path"])
def test_partial_load_cannot_restore_a_deleted_session(stores, monkeypatch, staged, unreadable):
    from agent.runtime.session_store import SessionWriteConflict

    record = seed(stores)
    unavailable = getattr(SessionStore(record.path), unreadable)
    original = open

    def denied(file, mode="r", *args, **kwargs):
        if file == unavailable and "r" in mode:
            raise PermissionError("temporarily unavailable")
        return original(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", denied)
        active = _load_writer(record.path, staged)
    assert active.messages == record.messages
    sessions.delete_session("original")
    assert sessions.session_msg_count("original") == 0
    assert "original" not in active._session_store.markdown("preview")
    active.add_user("late")
    with pytest.raises(SessionWriteConflict):
        active.save()
    assert not SessionStore(record.path).exists


@pytest.mark.parametrize("staged", [False, True])
def test_foreign_append_during_first_replay_survives_a_late_writer(stores, monkeypatch, staged):
    from agent.runtime.session_store import SessionWriteConflict

    path = sessions.session_path("first-read")
    path.parent.mkdir(exist_ok=True)
    journal = path.with_suffix(".jsonl")

    def append(index, text):
        event = {"type": "message", "index": index, "message": {"role": "user", "content": text}}
        with journal.open("a", encoding="utf-8") as out:
            out.write(json.dumps(event) + "\n")

    append(0, "first")
    replay = SessionStore._replay_jsonl_with_lifecycle

    def append_after_read(self, *args, **kwargs):
        result = replay(self, *args, **kwargs)
        append(1, "external")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(SessionStore, "_replay_jsonl_with_lifecycle", append_after_read)
        active = _load_writer(path, staged)
    assert [m["content"] for m in active.messages] == ["first"]
    assert sessions.session_msg_count("first-read") == 2
    assert "external" in active._session_store.markdown("preview")
    before = journal.read_bytes()
    active.add_user("stale")
    with pytest.raises(SessionWriteConflict):
        active.save()
    assert journal.read_bytes() == before

    assert active.load()
    active.add_user("fresh")
    active.save()
    messages = SessionStore(path).load(readonly=True)["messages"]
    assert [m["content"] for m in messages] == ["first", "external", "fresh"]


@pytest.mark.parametrize("staged", [False, True])
def test_another_local_store_can_reuse_a_name_but_not_inherit_its_first_reader(stores, monkeypatch, staged):
    from agent.runtime.session_store import SessionWriteConflict

    record = seed(stores)
    replacement = [{"role": "user", "content": "different conversation"}]
    replay = SessionStore._replay_jsonl_with_lifecycle

    def reuse_name(self, *args, **kwargs):
        result = replay(self, *args, **kwargs)
        monkeypatch.setattr(SessionStore, "_replay_jsonl_with_lifecycle", replay)
        sessions.rename_session("original", "moved")
        SessionStore(record.path).save({"messages": replacement})
        return result

    monkeypatch.setattr(SessionStore, "_replay_jsonl_with_lifecycle", reuse_name)
    active = _load_writer(record.path, staged)
    assert active.messages == record.messages
    active.add_user("late")
    with pytest.raises(SessionWriteConflict):
        active.save()
    assert SessionStore(record.path).load(readonly=True)["messages"] == replacement
    assert SessionStore(sessions.session_path("moved")).load(readonly=True)["messages"] == record.messages


@pytest.mark.skipif(os.name == "nt", reason="Finder metadata in a POSIX screenshot directory")
@pytest.mark.parametrize("entry", ["finder", "other", "folder", "symlink", "hardlink", "foreign", "public_image"])
def test_session_delete_only_tolerates_ordinary_owned_finder_metadata(stores, monkeypatch, entry):
    import stat
    from agent.runtime.appshot_media import AppshotMediaError
    from test_appshot_windows_media import PNG

    record = seed(stores)
    store = SessionStore(record.path)
    media = store.appshot_media
    ref = media.put(PNG, 1, 1)
    metadata = media.path / ("other.txt" if entry == "other" else ".DS_Store")
    outside = stores.folder / "neighbor"
    outside.write_bytes(b"unchanged")
    if entry == "folder":
        metadata.mkdir()
    elif entry == "symlink":
        metadata.symlink_to(outside)
    elif entry == "hardlink":
        os.link(outside, metadata)
    else:
        metadata.write_bytes(b"metadata")
        metadata.chmod(0o644)
    if entry == "foreign":
        original_stat = os.stat

        def foreign_owner(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == ".DS_Store" and kwargs.get("dir_fd") is not None:
                values = list(info)
                values[stat.ST_UID] += 1
                return os.stat_result(values)
            return info

        monkeypatch.setattr(os, "stat", foreign_owner)
    image = media.path / (ref["media_id"] + ".png")
    if entry == "public_image":
        image.chmod(0o644)

    if entry == "finder":
        sessions.delete_session("original")
        assert not store.exists and not media.path.exists()
        assert not list(stores.folder.glob(".session-delete-*"))
    else:
        with pytest.raises(AppshotMediaError):
            sessions.delete_session("original")
        assert store.exists and metadata.exists() and image.read_bytes() == PNG
        assert stores.recall.search("archivewordoriginal")
    assert outside.read_bytes() == b"unchanged"


@pytest.mark.parametrize("history", ["archive", "task", "both"])
def test_reusing_a_retired_name_isolates_its_original_history(stores, history):
    import time

    from agent.runtime.context_index.query import plan_query
    from agent.runtime.context_index.semantic_index import canonical_items
    from agent.runtime.context_index.session_source import SessionRecommendationSource
    from agent.runtime.context_index.workspace import WorkspaceIdentity
    from datetime import datetime, timezone

    current = seed(stores)
    foreign = seed(stores, "sibling")
    recall, tasks = stores.recall, stores.tasks
    replaced = sessions.session_path("reused")
    if history != "task":
        archived = recall.get_or_create_session("reused", title="reused")
        mid = recall.log_message(archived, "user", "orphanorchid preserved content")
    if history != "archive":
        legacy = tasks.start_run("pre-upgrade", "prior task", session_id="reused")["id"]
        tasks.checkpoint(legacy, {"saved_prefix": {"session": session_key(replaced)}})
        tasks.finish_run(legacy, "completed")
        with closing(sqlite3.connect(tasks.path)) as db, db:
            db.execute("UPDATE task_runs SET owner_process='' WHERE id=?", (legacy,))
    if history == "both":
        previous = tasks.set_goal("reused", "old goal")
        tasks.clear_goal("reused")
        with closing(sqlite3.connect(stores.memory)) as db, db:
            db.execute("INSERT INTO working_memories VALUES ('reused', '{\"old\":true}', 'earlier')")

    notice = sessions.rename_session("original", "reused")
    assert notice
    assert not SessionStore(current.path).exists
    assert SessionStore(replaced).load(readonly=True)["messages"] == current.messages
    assert recall.get_or_create_session("reused") == current.sid
    assert tasks.get_task(current.task)["session_id"] == "reused"
    assert tasks.active_goal_for_session("reused")["id"] == current.goal
    if history != "task":
        assert recall.search("orphanorchid", sessions=[archived]) and not recall.search("orphanorchid", sessions=[current.sid])
        assert {r["session_id"] for r in recall.browse()} >= {archived, current.sid}
        reader = SessionRecommendationSource(recall.db_path, deadline_ms=2000)
        plan = plan_query("orphanorchid", datetime.now(timezone.utc))
        result = reader.recommend(plan.query, WorkspaceIdentity("local", "", "fixture"), "reused", frozenset(),
                                  time.time(), plan)
        assert result.availability == "available"
        assert not any("orphanorchid" in r.description for r in (*result.relevance, *result.recency))
        indexed = {row.item_id for row in canonical_items(recall.db_path, "session")}
        assert str(mid) not in indexed and str(current.mid) in indexed
    if history != "archive":
        retained = tasks.get_task(legacy)
        assert retained["session_id"] != "reused" and retained["input_text"] == "prior task"
        assert retained["checkpoint"]["saved_prefix"]["session"] == session_key(replaced)
    if history == "both":
        assert tasks.get_goal(previous["id"])["session_id"] == retained["session_id"]
        with closing(sqlite3.connect(stores.memory)) as db:
            assert json.loads(db.execute("SELECT data_json FROM working_memories WHERE session_id=?",
                                         (retained["session_id"],)).fetchone()[0]) == {"old": True}
    sessions.delete_session("reused")
    assert not recall.search("archivewordoriginal") and not tasks.get_task(current.task)
    assert tasks.get_task(foreign.task) and recall.search("archivewordsibling")
    if history != "task":
        assert recall.get_or_create_session("reused") != archived and recall.search("orphanorchid")
    if history != "archive":
        assert tasks.get_task(legacy) == retained


def test_retained_archive_is_searchable_but_cannot_trigger_or_feed_idle_consolidation(stores, tmp_path):
    import asyncio
    from unittest.mock import AsyncMock

    from agent.runtime.memory import MemoryStore
    from agent.runtime.memory_proposals import MIN_USER_MESSAGES, consolidate

    recall = stores.recall
    archived = recall.get_or_create_session("reused")
    for _ in range(MIN_USER_MESSAGES):
        recall.log_message(archived, "user", "legacyorchid retired request")
    recall.log_message(archived, "assistant", "legacyorchid retired answer")
    current = seed(stores)
    sessions.rename_session("original", "reused")
    assert recall.search("legacyorchid")
    memory = MemoryStore(tmp_path / "review.db", core_dir=tmp_path / "review-core")
    model = SimpleNamespace(chat_limited=AsyncMock(return_value={"content": '{"proposals": []}'}))

    def review():
        return asyncio.run(consolidate(memory, recall.db_path, lambda: (model, "fixture")))

    assert review().skipped
    model.chat_limited.assert_not_awaited()
    for i in range(MIN_USER_MESSAGES - 1):
        recall.log_message(current.sid, "user", f"currentviolet follow-up {i}")
    assert not review().skipped
    model.chat_limited.assert_awaited_once()
    prompt = model.chat_limited.await_args.args[0][-1]["content"]
    assert "currentviolet" in prompt and "archivewordoriginal" in prompt
    assert "legacyorchid" not in prompt
    assert review().skipped
    model.chat_limited.assert_awaited_once()


@pytest.mark.parametrize("first", ["minimal", "work"])
def test_unknown_completed_task_survives_both_namesakes_and_recreation(stores, first):
    paths = {"work": sessions.session_path("shared"), "minimal": sessions.minimal_session_path("shared")}
    for mode, path in paths.items():
        SessionStore(path).save({"messages": [{"role": "user", "content": mode}]})
    old = stores.tasks.start_run("historical", "unattributed", session_id="shared")["id"]
    stores.tasks.finish_run(old, "completed")
    other = "work" if first == "minimal" else "minimal"
    result = act({"action": "delete", "name": "shared", "mode": first})
    assert result["deleted"] and result["notice"]
    retained = TaskStore().get_task(old)
    assert retained["session_id"] != "shared" and retained["input_text"] == "unattributed"
    assert SessionStore(paths[other]).exists and not SessionStore(paths[first]).exists
    act({"action": "delete", "name": "shared", "mode": other})
    for mode, path in paths.items():
        SessionStore(path).save({"messages": [{"role": "user", "content": "fresh"}]})
        assert not TaskStore().latest_task_for_session("shared", statuses=("completed",), session_path=path)
        act({"action": "delete", "name": "shared", "mode": mode})
    assert TaskStore().get_task(old) == retained


def test_unrelated_minimal_history_does_not_claim_the_work_rename_target(stores):
    current = seed(stores)
    path = sessions.minimal_session_path("reused")
    SessionStore(path).save({"messages": [{"role": "user", "content": "other"}]})
    other = stores.tasks.start_run("other", "separate", session_id="reused", session_path=path)["id"]
    stores.tasks.finish_run(other, "completed")
    before = stores.tasks.get_task(other)
    sessions.rename_session("original", "reused")
    assert stores.tasks.get_task(other) == before and stores.tasks.get_task(current.task)["session_id"] == "reused"
    sessions.delete_session("reused")
    assert stores.tasks.get_task(other) == before and SessionStore(path).exists


def test_a_different_directory_cannot_take_the_archive_or_goal_from_a_known_owner(stores):
    current = seed(stores)
    uncertain = stores.tasks.start_run("unknown", "legacy", session_id="remote")["id"]
    stores.tasks.finish_run(uncertain, "completed")
    owner = seed(stores, "remote")
    remote = stores.folder.parent / "another" / owner.path.name
    SessionStore(remote).save({"messages": owner.messages})
    with closing(sqlite3.connect(stores.tasks.path)) as db, db:
        db.execute("UPDATE task_runs SET session_path_key=? WHERE id=?", (session_key(remote), owner.task))
    # The local file has been reused. The only recorded task belongs to the other directory.
    sessions.delete_session("remote")
    assert stores.recall.search("archivewordremote") and stores.tasks.get_goal(owner.goal)
    assert stores.tasks.get_task(uncertain)["session_id"] != "remote"
    assert stores.tasks.get_task(owner.task)["session_id"] == "remote"
    with pytest.raises(FileExistsError):
        sessions.rename_session("original", "remote")
    assert SessionStore(current.path).exists and SessionStore(remote).exists
    assert stores.recall.get_or_create_session("remote") == owner.sid


@pytest.mark.parametrize("blocker", ["pending", "active", "write_failure"])
def test_reused_name_checks_live_work_and_rolls_back_before_adopting_any_records(stores, blocker):
    from agent.runtime.tools.delegate import DelegateMailboxStore

    current = seed(stores)
    target = sessions.session_path("reused")
    archived = stores.recall.get_or_create_session("reused")
    stores.recall.log_message(archived, "user", "independent record")
    run = stores.tasks.start_run("pending", "review", session_id="reused", session_path=target)["id"]
    if blocker != "active":
        stores.tasks.finish_run(run, "completed")
    store = DelegateMailboxStore(stores.tasks.path)
    if blocker == "pending":
        store.upsert(run, {"session_id": "reused", "process_id": "item", "status": "completed"})
    if blocker == "write_failure":
        with closing(sqlite3.connect(stores.tasks.path)) as db, db:
            db.execute("CREATE TRIGGER stop_move BEFORE UPDATE ON task_runs WHEN OLD.session_id='original' "
                       "BEGIN SELECT raise(ABORT,'refused'); END")
    before = stores.tasks.get_task(run), store.rows()
    with pytest.raises(OSError):
        sessions.rename_session("original", "reused")
    assert SessionStore(current.path).exists and not SessionStore(target).exists
    assert stores.recall.get_or_create_session("original") == current.sid
    assert stores.recall.get_or_create_session("reused") == archived
    assert before == (stores.tasks.get_task(run), store.rows())


def test_an_api_archive_does_not_become_searchable_as_a_local_conversation(stores):
    current = seed(stores)
    remote = stores.recall.get_or_create_session("session_api_remote")
    stores.recall.log_message(remote, "user", "otherendpoint")
    with pytest.raises(FileExistsError):
        sessions.rename_session("original", "session_api_remote")
    assert SessionStore(current.path).exists and stores.recall.get_or_create_session("session_api_remote") == remote
    assert stores.recall.search("otherendpoint", source_type="api")
    assert not stores.recall.search("otherendpoint", source_type="astra")


@pytest.mark.parametrize("team", [False, True])
@pytest.mark.parametrize("live", [False, True])
def test_pre_path_journal_stamps_protect_live_owners_and_release_exited_ones(stores, monkeypatch, team, live):
    from agent.runtime import process_identity
    from agent.runtime.agent_team import AgentTeamStore

    record = seed(stores)
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "previous")
    run = stores.tasks.start_run("older", "historical", session_id="retired")["id"]
    if team:
        crew = AgentTeamStore(stores.tasks.path)
        lead = crew.create_team(run, session_id="retired", name="helpers", goal="", kind="crew")
    stores.tasks.finish_run(run, "completed")
    if live:
        with pytest.raises(FileExistsError):
            sessions.rename_session("original", "retired")
        assert stores.tasks.get_task(run)["session_id"] == "retired" and SessionStore(record.path).exists
        return
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "next")
    assert sessions.rename_session("original", "retired")
    retained = stores.tasks.get_task(run)["session_id"]
    assert retained != "retired" and stores.tasks.get_task(record.task)["session_id"] == "retired"
    if team:
        assert crew.get_team(lead["id"])["session_id"] == retained
