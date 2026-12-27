"""The desktop's jobs and activity views: read-only, across stores, and what each row says."""

from __future__ import annotations

import json
import time

import pytest

from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.jobs.store import NO_UPDATE, JobStore
from agent.runtime.task_store import TaskStore
from agent.ui.activity import activity, jobs_overview
from agent.ui.queries import query


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_TASK_DB", str(tmp_path / "tasks.db"))
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(tmp_path / "approvals.db"))
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    return home


def test_views_of_an_empty_home_create_nothing(home, tmp_path):
    view = jobs_overview(home)
    assert {key: view[key] for key in ("jobs", "inbox", "quiet_hours")} == {
        "jobs": [], "inbox": [], "quiet_hours": {"start": "23:00", "end": "08:00"}}
    # The page names the model a check following the default would use.
    assert isinstance(view["default_model"], str)
    assert activity(home)["entries"] == []
    assert not home.exists() and not (tmp_path / "tasks.db").exists()


def test_jobs_overview_lists_jobs_results_and_where_they_went(home, tmp_path):
    store = JobStore(home)
    now = time.time()
    job = store.add(name="Rust 早报", prompt="看看 Rust 新闻", original_request="每天告诉我", workdir=tmp_path,
                    calendar={"time": "08:00", "tz": "Asia/Singapore"}, notify="on_change", web=True, model="fixture",
                    targets=["weixin"], now=now)
    store.request_run(job["id"])
    first = store.claim_due(now=now)
    store.finish(first["id"], "completed", output="两条新讨论", usage={"prompt_tokens": 90})
    store.deliver_pending()
    store.mark_push(first["id"], "weixin", "sent")
    store.request_run(job["id"])
    second = store.claim_due(now=now)
    store.finish(second["id"], "completed", output=NO_UPDATE, quiet=True)
    store.deliver_pending()
    removed = store.add(name="旧的", prompt="x", original_request="x", kind="reminder", workdir=tmp_path,
                        next_at=now + 60, now=now)
    store.set_state(removed["id"], "removed")
    view = query({"method": "jobs"})
    assert [item["name"] for item in view["jobs"]] == ["Rust 早报"]
    [row] = view["jobs"]
    assert row["schedule"] == "每天 08:00（Asia/Singapore）" and row["targets"] == ["weixin"] and row["web"]
    assert row["next_at"] and row["notify"] == "on_change"
    assert row["model"] == "fixture" and isinstance(view["default_model"], str)
    by_id = {item["id"]: item for item in view["inbox"]}
    assert by_id[first["id"]]["sent"] == ["weixin"] and by_id[first["id"]]["usage"] == {"prompt_tokens": 90}
    assert by_id[second["id"]]["quiet"] and by_id[second["id"]]["sent"] == []
    assert not by_id[first["id"]]["read"]


def test_activity_keeps_the_original_choice_and_shows_the_recorded_scope(home, tmp_path):
    tasks = TaskStore(tmp_path / "tasks.db")
    run = tasks.start_run("test", "写入", session_id="s", source="desktop")
    tasks.finish_run(run["id"], "completed")
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    for scope in ("session", "always", None):
        request = inbox.create({"tool_name": "write_file"}, session_id="s", task_id=run["id"], surface="gui")
        inbox.resolve(request.request_id, "always")
        if scope:
            assert inbox.record_grant_scope(request.request_id, scope) == "s"
            assert inbox.record_grant_scope(request.request_id, "always") is None  # A late duplicate cannot replace a downgrade.
    inbox.close()
    [entry] = activity(home)["entries"]
    assert [(a["decision"], a.get("grant_scope")) for a in entry["approvals"]] == [
        ("always", "session"), ("always", "always"), ("always", None)]


def test_activity_lists_effects_approvals_and_job_runs_across_surfaces(home, tmp_path):
    tasks = TaskStore(tmp_path / "tasks.db")
    desk = tasks.start_run("r1", "整理下载文件夹", session_id="session_20000101_000000_1", source="desktop")
    tasks.start_step(desk["id"], "s1", "tool", name="read_file", risk="read", input_value={"path": "a.txt"})
    write = tasks.start_step(desk["id"], "s2", "tool", name="write_file", risk="write", input_value={"path": "notes.md"})
    tasks.finish_step(write["id"], status="completed", output={})
    tasks.finish_run(desk["id"], "completed")
    chat = tasks.start_run("r2", "你好", session_id="channel_weixin_private_abc", source="weixin")
    tasks.finish_run(chat["id"], "completed")
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    inbox.create({"approval_title": "写入 notes.md", "tool_name": "write_file"}, request_id="approval-1",
                 session_id="session_20000101_000000_1", task_id=desk["id"], surface="gui")
    inbox.resolve("approval-1", "once")
    store = JobStore(home)
    job = store.add(name="喝水", prompt="该喝水了", original_request="提醒我", kind="reminder", workdir=tmp_path,
                    next_at=time.time(), now=time.time())
    run = store.claim_due()
    store.finish(run["id"], "completed", output="该喝水了")
    entries = query({"method": "activity", "params": {"days": 7}})["entries"]
    assert [entry["kind"] for entry in entries].count("job") == 1
    desktop = next(entry for entry in entries if entry["id"] == desk["id"])
    assert desktop["source"] == "desktop" and desktop["title"] == "整理下载文件夹"
    assert desktop["effects"] == [{"name": "write_file", "risk": "write", "status": "completed", "summary": "notes.md"}]
    assert desktop["approvals"] == [{"title": "写入 notes.md", "decision": "once"}]
    weixin = next(entry for entry in entries if entry["id"] == chat["id"])
    assert weixin["source"] == "weixin" and weixin["effects"] == []
    reminder = next(entry for entry in entries if entry["kind"] == "job")
    assert reminder["title"] == "喝水" and reminder["summary"] == "该喝水了" and reminder["job_id"] == job["id"]
    assert entries == sorted(entries, key=lambda entry: entry["time"], reverse=True)
    assert activity(home, now=time.time() + 30 * 86400)["entries"] == []


def test_queue_run_leaves_the_occurrence_to_the_scheduler(home, tmp_path):
    output, error = execute_jobs_command(["add", "x", "--after", "3600", "--reminder", "--prompt", "x"],
                                         home=home, workdir=tmp_path)
    job = json.loads(output)
    queued, error = execute_jobs_command(["run", job["id"], "--queue"], home=home, workdir=tmp_path)
    assert error == "" and json.loads(queued)["run_requested_at"]
    store = JobStore(home)
    assert store.history(job["id"]) == []
    assert store.claim_due()["job_id"] == job["id"]
    # Without --queue, running here stays a terminal's job.
    assert "separate terminal" in execute_jobs_command(["run", job["id"]], home=home, workdir=tmp_path)[1]


def test_activity_matches_the_exact_conversation_and_branch_and_masks_before_clipping(home, tmp_path, monkeypatch):
    from agent.cli import sessions
    from agent.runtime.context import AgentContext
    from agent.runtime.conversation_branches import ConversationBranches, branch_scope

    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr(sessions, "SESSION_DEFAULT", tmp_path / "sessions/default.json")
    for name in ("demo", "demo-extra"):
        context = AgentContext(system_prompt="test")
        context.set_session(str(sessions.session_path(name)))
        context.add_user("example")
        context.add_assistant("answer")
        context.save()
    tasks = TaskStore(tmp_path / "tasks.db")
    path = sessions.session_path("demo-extra")
    versions = ConversationBranches(path)
    page = versions.rewind_page("main")
    branch, revision = versions.create_prompt_fork(page["prompts"][0]["source_ref"], branch_id="main",
                                                   expected_revision=page["revision"])
    versions.select_head(branch, branch_id="main", expected_revision=revision)
    scope = branch_scope(path, branch)
    marker = "sk-" + "Test012345" * 4
    source = "x" * 100 + " " + marker
    run = tasks.start_run("r1", source, session_id=scope, source="desktop")
    step = tasks.start_step(run["id"], "edit", "tool", name="write_file", risk="write",
                            input_value={"path": marker})
    tasks.finish_step(step["id"])
    tasks.finish_run(run["id"], "completed")
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    try:
        request = inbox.create({"approval_title": marker, "tool_name": "write_file"}, session_id=scope,
                               task_id=run["id"], surface="gui")
        inbox.resolve(request.request_id, "once")
    finally:
        inbox.close()
    unknown = tasks.start_run("r2", "other", session_id="demo-invented", source="desktop")
    tasks.finish_run(unknown["id"], "completed")
    rows = {entry["id"]: entry for entry in activity(home)["entries"]}
    entry = rows[run["id"]]
    assert (entry["session"], entry["mode"], entry["branch_id"]) == ("demo-extra", "work", branch)
    history = query({"method": "history", "params": {"name": entry["session"], "mode": entry["mode"],
                                                        "branch_id": entry["branch_id"]}})
    assert history["branch_id"] == branch and history["messages"] == []
    assert not rows[unknown["id"]].get("session")
    for preview in (entry["title"], entry["approvals"][0]["title"], entry["effects"][0]["summary"]):
        assert marker[:16] not in preview
    saved = tasks.get_task(run["id"])
    assert saved is not None and saved["input_text"] == source


def test_activity_masks_credentials_before_the_title_cuts_through_them(home, tmp_path):
    tasks = TaskStore(tmp_path / "tasks.db")
    prefix = "a" * 99 + " "
    expected = {}
    for kind, size in [("AIza", 35), ("glpat-", 20), ("hf_", 30), ("npm_", 36), ("ghs_", 36),
                       ("AKID", 28), ("whsec_", 24), ("sk_live_", 16), ("eyJ", 22)]:
        value = kind + ("UnitFixture9456" * 4)[:size]
        if kind == "eyJ":
            value += ".eyJ" + "A" * 10 + "." + "b" * 10
        run = tasks.start_run(kind, prefix + value, session_id="demo")
        tasks.finish_run(run["id"], "completed")
        expected[run["id"]] = prefix + value[:8]
    ordinary = tasks.start_run("ordinary", prefix + "ordinary-text-for-a-preview", session_id="demo")
    tasks.finish_run(ordinary["id"], "completed")
    rows = {row["id"]: row["title"] for row in activity(home)["entries"]}
    for run_id, start in expected.items():
        masked_before_clipping = rows[run_id].startswith(start) and len(rows[run_id]) <= len(start) + 1
        assert masked_before_clipping
    assert rows[ordinary["id"]] == prefix + "ordinary-text-for-a" + "…"


@pytest.mark.parametrize("prefix", ["sk-test0000-", "glpat-test0000-", "xoxa-test0000-", "AIza" + "T" * 27 + "-"])
def test_activity_masks_the_entire_overlap_before_clipping(home, tmp_path, prefix):
    tasks = TaskStore(tmp_path / "tasks.db")
    # Same overlapping shapes as the chat scanner. All values are synthetic.
    jwt = "eyJ" + "Test0123456789ABCDEF" + ".eyJ" + "PayloadFixture0" * 3 + ".SignatureFixture01"
    source = "demo " + prefix + jwt + " after"
    run = tasks.start_run("preview", source, session_id="example", source="desktop")
    step = tasks.start_step(run["id"], "edit", "tool", name="write_file", risk="write",
                            input_value={"path": "x" * 64 + " " + prefix + jwt})
    tasks.finish_step(step["id"])
    tasks.finish_run(run["id"], "completed")
    [entry] = activity(home)["entries"]
    assert entry["title"] == "demo " + prefix[:8] + "… after"
    assert entry["effects"][0]["summary"] == "x" * 64 + " " + prefix[:8] + "…"
    assert tasks.get_task(run["id"])["input_text"] == source


@pytest.mark.parametrize("label,prefix", [("TEST1", ""), ("RSA", "sk-Test01234567890123456-")])
def test_activity_masks_a_private_block_even_if_a_token_ends_in_its_header(home, tmp_path, label, prefix):
    tasks = TaskStore(tmp_path / "tasks.db")
    marker = "ExampleFixtureOnly"
    text = prefix + f"-----BEGIN {label} PRIVATE KEY-----\n{marker}\n-----END {label} PRIVATE KEY-----"
    run = tasks.start_run("preview", text + " after", session_id="example", source="desktop")
    tasks.finish_run(run["id"], "completed")
    [entry] = activity(home)["entries"]
    assert marker not in entry["title"] and entry["title"].endswith(" after")
    assert tasks.get_task(run["id"])["input_text"] == text + " after"


def test_activity_hides_passwords_even_when_an_empty_username_url_is_cut_before_the_at_sign(home, tmp_path):
    tasks = TaskStore(tmp_path / "tasks.db")
    prefix = "x" * 97 + " redis://:"
    marker = "MARKER012345"
    value = prefix + marker + "@example.invalid"
    run = tasks.start_run("connection", value, session_id="example", source="desktop")
    step = tasks.start_step(run["id"], "edit", "tool", name="write_file", risk="write", input_value={"url": value})
    tasks.finish_step(step["id"])
    tasks.finish_run(run["id"], "completed")
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    try:
        request = inbox.create({"approval_title": value, "tool_name": "write_file"}, session_id="example",
                               task_id=run["id"], surface="gui")
        inbox.resolve(request.request_id, "deny")
    finally:
        inbox.close()

    [entry] = activity(home)["entries"]
    for preview in (entry["title"], entry["effects"][0]["summary"], entry["approvals"][0]["title"]):
        assert preview.startswith(prefix + "…@") and marker not in preview
    assert tasks.get_task(run["id"])["input_text"] == value
