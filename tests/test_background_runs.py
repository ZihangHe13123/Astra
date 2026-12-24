"""What background runs did, read as conversations, continued in an ordinary one, and deleted."""

from __future__ import annotations

import json
import time

import pytest

from agent.cli import followup_preferences as prefs
from agent.cli import sessions
from agent.cli.jobs_commands import job_model_key
from agent.runtime.context import AgentContext
from agent.runtime.conversation_branches import _user
from agent.runtime.jobs.scheduler import tick
from agent.runtime.jobs.store import JobStore
from agent.runtime.jobs.transcripts import continue_run, delete
from agent.runtime.learning_evidence import evidence_messages
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.memory import _current_turn
from agent.runtime.wiki.history import Entry, kind, turns
from agent.ui.queries import query
from test_persistent_jobs_worker import environment, provider as provider
from test_proactive_assistance import claim, home as home, propose, worker
from test_proactive_research import SEARCH, SUGGEST, script_server


@pytest.fixture
def place(tmp_path, monkeypatch, provider):
    """An isolated home with a project folder, for this process and the workers it starts."""
    path = tmp_path / "state"
    for key, value in environment(path, provider).items():
        monkeypatch.setenv(key, value)
    folder = path / "live-sessions"
    monkeypatch.setattr(sessions, "SESSION_DIR", folder)
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "notes.txt").write_text("the release is on Friday", encoding="utf-8")
    return JobStore(path)


def check(store, tmp_path, provider, *, name="项目巡检", reply="周五发布", notify="always", job=None):
    """One real scheduled check that reads a file and answers."""
    provider.requests.clear()
    provider.tool_rounds, provider.tool_call = 1, ("read_file", json.dumps({"path": str(tmp_path / "work" / "notes.txt")}))
    provider.reply = reply
    now = time.time()
    job = job or store.add(name=name, prompt="看看发布时间", original_request="每天告诉我进度", workdir=tmp_path / "work",
                           next_at=now + 9e5, notify=notify, model=job_model_key("fixture"), now=now)
    [run] = tick(store, manual_job=job["id"])["executed"]
    run = store.run(run["id"])
    assert run["state"] == "completed", run["detail"]
    return job, run


def groups():
    return {group["id"]: group for group in query({"method": "background_runs"})["groups"]}


def opened(run_id):
    return query({"method": "history", "params": {"name": run_id, "mode": "job"}})


def test_a_check_is_listed_under_its_job_and_reads_from_request_to_answer(place, tmp_path, provider):
    assert groups() == {}
    job, run = check(place, tmp_path, provider)
    [group] = groups().values()
    assert (group["id"], group["name"], group["removed"]) == (job["id"], "项目巡检", False)
    assert [row["id"] for row in group["runs"]] == [run["id"]] and group["runs"][0]["summary"] == "周五发布"

    page = opened(run["id"])
    request, *_, answer = page["messages"]
    assert request["role"] == "user" and "看看发布时间" in request["content"]
    assert answer["role"] == "assistant" and answer["content"] == "周五发布"
    [tool] = page["tool_results"]
    assert tool["name"] == "read_file" and "the release is on Friday" in tool["output"]
    # The call belongs between the request and the answer.
    assert tool["after_message"] == request["id"] and not page["has_more"]
    assert page["run"]["name"] == "项目巡检" and page["run"]["group"] == job["id"]
    assert page["run"]["folder"] == str(tmp_path / "work")
    log = query({"method": "session_log", "params": {"name": run["id"], "mode": "job"}})
    assert "看看发布时间" in str(log) and "read_file" in str(log)

    place.set_state(job["id"], "removed")
    assert groups()[job["id"]]["removed"] and opened(run["id"])["messages"] == page["messages"]


def test_a_run_with_nothing_new_is_told_apart_and_one_still_running_is_not_listed(place, tmp_path, provider):
    job, first = check(place, tmp_path, provider, notify="on_change")
    _, second = check(place, tmp_path, provider, reply="NO_UPDATE", job=job)
    assert [(row["id"], row["quiet"]) for row in groups()[job["id"]]["runs"]] == [(second["id"], True), (first["id"], False)]
    with place.transaction() as db:
        db.execute("UPDATE runs SET state='running' WHERE id=?", (second["id"],))
    assert [row["id"] for row in groups()[job["id"]]["runs"]] == [first["id"]]
    for refused in (lambda: opened(second["id"]), lambda: continue_run(place, second["id"]),
                    lambda: delete(place, run_id=second["id"])):
        with pytest.raises(ValueError):
            refused()
    # Deleting the job's records leaves the run at work alone.
    assert delete(place, group=job["id"]) == {"deleted": 1}
    assert SessionStore(place.run_dir(second["id"]) / "session.json").exists


@pytest.mark.parametrize("name", ["", "../../personal", "f" * 31, "F" * 32, "0" * 32])
def test_only_a_saved_run_opens(place, name):
    with pytest.raises(ValueError):
        opened(name)


def test_continuing_copies_the_run_into_the_jobs_folder_and_leaves_the_original(place, tmp_path, provider):
    job, run = check(place, tmp_path, provider)
    folder = place.run_dir(run["id"])
    before = {path.name: path.read_bytes() for path in folder.glob("session.*")}
    first, second = continue_run(place, run["id"]), continue_run(place, run["id"])
    assert first["session"] != second["session"] and first["workspace"] == str(tmp_path / "work")
    assert first["title"] == second["title"] == "接着聊：项目巡检"
    assert {path.name: path.read_bytes() for path in folder.glob("session.*")} == before
    [entry] = [row for row in query({"method": "sessions"}) if row["name"] == first["session"]]
    assert entry["mode"] == "work" and entry["workspace"] == str(tmp_path / "work")

    context = AgentContext(system_prompt="MY OWN PROMPT")
    context.set_session(str(sessions.session_path(first["session"])))
    assert context.load()
    # The conversation takes its own prompt and tools. The run's read-only rules stay with the run.
    assert context.system_prompt == "MY OWN PROMPT" and not context.guidance_snapshot
    context.add_user("那周五之前要做什么？")
    request, call, result, answer, mine = context.messages
    assert call["tool_calls"][0]["id"] == result["tool_call_id"] and answer["content"] == "周五发布"
    sent = [context._provider_message(message) for message in context.messages]
    assert set().union(*sent) <= {"role", "content", "reasoning_content", "tool_calls", "tool_call_id", "name"}
    assert "the person did not type this request" in sent[0]["content"].lower() and "看看发布时间" in sent[0]["content"]

    # Only what the person types is theirs: for memory, the wiki, skill learning and retries alike.
    assert [message for message in context.messages if message["role"] == "user" and kind(message) == "owner"] == [mine]
    assert _current_turn(context.messages[:-1])[0] == -1 and _current_turn(context.messages)[0] == 4
    assert [m for m in evidence_messages(context.messages) if m["role"] == "user"] == [mine]
    assert [m for m in context.messages if _user(m)] == [mine]
    shown = query({"method": "history", "params": {"name": first["session"], "mode": "work"}})["messages"]
    assert shown[0]["role"] == "system" and shown[0]["content"].startswith("这段对话接着后台任务「项目巡检」")


def test_missing_job_folder_requires_explicit_move_before_continuing_elsewhere(place, tmp_path, provider):
    from agent.runtime.conversation_folder import decide

    _, run = check(place, tmp_path, provider)
    original = tmp_path / "work"
    original.rename(tmp_path / "moved")
    copy = continue_run(place, run["id"])
    assert copy["workspace"] == str(original)
    path = sessions.session_path(copy["session"])
    assert decide(path, str(tmp_path)).code == "workspace_mismatch"
    assert decide(path, str(tmp_path), move_from=str(original)).status == "open"
    assert opened(run["id"])["messages"]


def test_records_are_deleted_by_run_or_job_and_results_stay(place, tmp_path, provider):
    job, first = check(place, tmp_path, provider)
    _, second = check(place, tmp_path, provider, job=job)
    other, third = check(place, tmp_path, provider, name="别的任务")
    opened(first["id"])  # Leaves a display cache behind.
    sized = {group["id"]: group["bytes"] for group in query({"method": "background_runs", "params": {"sizes": True}})["groups"]}
    assert sized[job["id"]] > sized[other["id"]] > 0
    assert delete(place, run_id=first["id"]) == {"deleted": 1}
    assert not (place.root / "runs" / first["id"]).exists()
    with pytest.raises(ValueError, match="已删除"):
        opened(first["id"])
    with pytest.raises(ValueError, match="已删除"):
        continue_run(place, first["id"])
    assert delete(place, group=job["id"]) == {"deleted": 1} and set(groups()) == {other["id"]}
    assert delete(place, group=job["id"]) == {"deleted": 0}
    assert [place.run(run["id"])["output"] for run in (first, second, third)] == ["周五发布"] * 3
    assert opened(third["id"])["messages"]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("final", [SUGGEST, {"action": "silent"}])
def test_proactive_research_is_kept_whatever_it_ends_with(home, provider, monkeypatch, native, final):
    monkeypatch.setattr(sessions, "SESSION_DIR", home.jobs.home / "live-sessions")
    if not native:
        models = home.jobs.home / "models.yaml"
        models.write_text(models.read_text().replace("capabilities: [tools]", "capabilities: []"))
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    script_server(monkeypatch, provider, [SEARCH, final])
    assert worker(home, run)["quiet"] == (final["action"] == "silent")
    group = groups()["assistance"]
    [row] = group["runs"]
    assert group["name"] == "主动调研" and row["title"] == "安排校招投递"
    page = opened(run["id"])
    request, *_, answer = page["messages"]
    assert "确定投递顺序并草拟问题" in request["content"] and "我想决定校招先投哪几家" in request["content"]
    assert not request["content"].startswith("{") and not answer["content"].startswith("{")
    assert ("可以先用同一组任务" in answer["content"]) == (final is SUGGEST)
    assert [tool["name"] for tool in page["tool_results"]] == (["search_web"] if native else [])
    raw = SessionStore(home.jobs.run_dir(run["id"]) / "session.json").load(readonly=True)["messages"]
    assert "papers.test/1" in json.dumps(raw)
    # The model is given exactly what it saw and said, and works in the folder the person has open.
    copied = continue_run(home.jobs, run["id"])
    assert copied["workspace"] == ""
    messages = SessionStore(sessions.session_path(copied["session"])).load(readonly=True)["messages"]
    assert messages[-1]["content"] == raw[-1]["content"] and all(kind(m) != "owner" for m in messages if m["role"] == "user")
    assert not any(turn.start.msg.get("provenance") is None for turn in turns([Entry(i, m) for i, m in enumerate(messages)])[0])


def test_research_that_never_reached_a_model_leaves_no_record(home, provider):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    prefs.set_preference("assistance", "off")
    assert worker(home, run)["quiet"] and not provider.requests
    assert "assistance" not in groups()
