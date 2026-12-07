import json

import pytest

from agent.runtime.followups.timing import stamp
from agent.ui.activity import jobs_overview
from test_followup_delivery import NOW, fire
from test_followup_research_delivery import research_item
from test_followup_research_storage import TZ
from test_followup_storage import DAY, store_at
from test_jobs_schedule import call, tool


@pytest.fixture(autouse=True)
def _agent_timezone(monkeypatch):
    # Expected times are built in TZ, so the code under test must use the same zone on any host.
    monkeypatch.setenv("AGENT_TIMEZONE", TZ.key)


@pytest.mark.parametrize("firing", [False, True])
def test_research_in_tool_and_desktop_and_dismiss_by_id(tmp_path, monkeypatch, firing):
    home = tmp_path / "home"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr("time.time", lambda: NOW)
    store = store_at(home)
    ref = research_item(store, done=1, waiting=True, urgent=True, prior=True)
    if firing:
        fire(store)
    registry, asks, _ = tool(tmp_path)
    output = json.loads(call(registry, action="list")["output"])
    [item] = output["followups"]
    view = jobs_overview(home)["followups"]
    assert item == view["open"][0]
    assert view["status"]["research"] == "on" and view["status"]["checks_today"] == int(firing)
    assert item["id"] == ref and item["kind"] == "后台跟进" and item["state"] == ("正在查" if firing else "待查")
    assert item["window"] == {"from": stamp(NOW,TZ), "to": stamp(NOW+10*DAY,TZ)}
    assert item["plan_at"] == stamp(NOW,TZ) and item["plan_how"] == "下次检查"
    assert item["checks"] == "已查 1/4" and item["flags"] == ["你在等它","紧急"]
    assert item["last_report_at"] == stamp(NOW-3600,TZ)
    assert not call(registry, action="pause", job_id=ref)["error"] and not asks
    assert jobs_overview(home)["followups"]["closed"][0]["closed_reason"] == "不用跟了"


@pytest.mark.parametrize(("news", "label"), [(True,"已查到"),(False,"没查到新消息")])
def test_automatic_check_closure_projects_the_outcome(tmp_path, monkeypatch, news, label):
    monkeypatch.setattr("time.time", lambda: NOW)
    store = store_at(tmp_path)
    research_item(store, done=3)
    fire(store)
    run = store.jobs.claim_due(now=NOW)
    store.jobs.finish(run["id"], "completed", output="已公布" if news else "NO_UPDATE", quiet=not news, now=NOW)
    fire(store)
    [item] = jobs_overview(tmp_path)["followups"]["closed"]
    assert item["closed_reason"] == label and item["checks"] == "已查 4/4"
