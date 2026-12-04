import json
import time

import pytest

from agent.cli.jobs_commands import execute_jobs_command
from agent.ui.activity import activity, jobs_overview
from test_followup_delivery import fire, seed
from test_followup_storage import DAY, store_at
from test_jobs_schedule import call, tool


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "preferences.json"))
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    store = store_at(tmp_path / "home")
    now = time.time()
    from agent.runtime.jobs.calendar import set_quiet_hours
    set_quiet_hours(store.jobs.home, None)
    ident = seed(store, now=now, what="下周复诊", event_at=now+DAY)
    fire(store, now)
    return store, ident, store.item(ident)["job_id"]


def test_tool_and_commands_show_items_without_exposing_the_internal_job_or_evidence(tmp_path, live):
    store, ident, job = live
    registry, asks, _ = tool(tmp_path)
    normal = store.jobs.add(name="喝水", prompt="water", original_request="water", workdir=tmp_path,
                            next_at=time.time()+DAY, kind="reminder")
    result = json.loads(call(registry, action="list")["output"])
    assert [j["job_id"] for j in result["jobs"]] == [normal["id"]]
    [item] = result["followups"]
    assert (item["id"], item["kind"], item["what"], item["plan_how"], item["state"]) == (
        ident, "事件", "下周复诊", "到时在个人对话里提", "正在提")
    assert "周" in item["event_at"] and job not in json.dumps(result) and "evidence" not in item
    listed = json.loads(execute_jobs_command(["followups", "list"], home=store.jobs.home)[0])
    assert listed["open"] == [item] and listed["closed"] == []
    for action in ("run", "resume", "update", "remove", "list", "quiet", "add"):
        assert call(registry, action=action, job_id=ident)["error"]
    assert not call(registry, action="pause", job_id=ident)["error"] and asks == []
    assert store.item(ident)["closed_reason"] == "dismissed"
    assert [j["id"] for j in json.loads(execute_jobs_command(["list"], home=store.jobs.home)[0])] == [normal["id"]]


@pytest.mark.parametrize(("action","args"), [
    ("update", ["--iterations","3"]), ("pause", []), ("remove", []), ("resume", []), ("run", ["--queue"]),
    ("run", []),
])
def test_internal_job_id_cannot_be_managed_by_command_or_tool(live, tmp_path, action, args):
    store, _, job = live
    registry, asks, _ = tool(tmp_path)
    result = call(registry, action=action, job_id=job)
    assert "跟进事项" in result["error"] and not asks
    # A fake identifier must not ever dispatch a real model while testing the manual scheduler path.
    from unittest.mock import patch
    with patch("agent.runtime.jobs.scheduler.execute") as execute:
        _, error = execute_jobs_command([action, job, *args], home=store.jobs.home, allow_execution=True)
        assert "跟进事项" in error
        execute.assert_not_called()
    assert store.jobs.job(job)["state"] == "enabled" and not store.jobs.history(job)


def test_overview_inbox_limit_and_activity_with_both_kinds(live, tmp_path):
    store, ident, internal = live
    now = time.time()
    regular = store.jobs.add(name="普通任务", original_request="x", prompt="x", workdir=tmp_path,
                             kind="reminder", next_at=now, now=now)
    first = store.jobs.claim_due(now=now, manual_job=regular["id"])
    store.jobs.finish(first["id"], "completed", output="普通结果", now=now)
    store.jobs.deliver_pending(now=now)
    run = store.jobs.claim_due(now=now)
    assert run["job_id"] == internal
    store.jobs.finish(run["id"], "completed", output="内部结果", now=now+1)
    store.jobs.deliver_pending(now=now+1)
    fire(store, now+2)
    ended = seed(store, now=now, what="结束")
    with store.jobs.transaction() as db:
        store.close_item(db, ended, "cancelled", now)
    view = jobs_overview(store.jobs.home, inbox_limit=1)
    assert [j["id"] for j in view["jobs"]] == [regular["id"]]
    assert [r["id"] for r in view["inbox"]] == [first["id"]]
    assert view["followups"]["open"][0]["id"] == ident and view["followups"]["status"]["open"] == 1
    assert [i["closed_reason"] for i in view["followups"]["closed"]] == ["取消了"]
    assert [r["id"] for r in json.loads(execute_jobs_command(["inbox", "--limit", "1"], home=store.jobs.home)[0])] == [first["id"]]
    assert run["id"] in {r["id"] for r in activity(store.jobs.home, now=now+2)["entries"]}


def test_new_desktop_followup_section_leaves_an_uninitialized_home_empty(tmp_path, monkeypatch):
    home = tmp_path / "never-opened"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    view = jobs_overview(home)
    section = view["followups"]
    assert section["open"] == section["closed"] == [] and section["status"]["model"]["reason"] == "no_model"
    assert not (home / "jobs" / "jobs.sqlite3").exists()
