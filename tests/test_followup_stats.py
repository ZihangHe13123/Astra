import asyncio
import json
from datetime import datetime

import pytest

from agent.cli import jobs_commands
from agent.runtime.followups.delivery import attach_note
from agent.runtime.followups.planner import plan_once
from agent.runtime.followups.turns import followup_turn
from agent.runtime.jobs.calendar import set_quiet_hours
from test_followup_delivery import NOW, fire, seed
from test_followup_planner import Script, addition
from test_followup_research_planner import research
from test_followup_research_storage import TZ
from test_followup_storage import DAY, store_at


@pytest.fixture(autouse=True)
def _agent_timezone(monkeypatch):
    # Expected times are built in TZ, so the code under test must use the same zone on any host.
    monkeypatch.setenv("AGENT_TIMEZONE", TZ.key)


PRIVATE = "独特原文请勿存入试用数据4932"


def events(store):
    with store.jobs.connect() as db:
        return [{**dict(e), "detail": json.loads(e["detail"] or "{}")} for e in
                db.execute("SELECT item_id,event,at,reason,detail FROM followup_events ORDER BY id")]


@pytest.mark.parametrize("kind", ["push", "attach"])
def test_one_engagement_per_mention_in_the_message_transaction(tmp_path, kind):
    store = store_at(tmp_path)
    item = seed(store, plan_how=kind)
    if kind == "push":
        fire(store)
        run = store.jobs.claim_due(now=NOW)
        store.jobs.finish(run["id"], "completed", output=PRIVATE, now=NOW)
        fire(store)
    else:
        with followup_turn("personal"):
            assert attach_note(store, NOW)
    store.record_message("weixin", PRIVATE, at=NOW+1800)
    store.record_message("personal", PRIVATE, at=NOW+1801)
    [engaged] = [e for e in events(store) if e["event"] == "engaged"]
    assert engaged["item_id"] == item and engaged["detail"] == {
        "after_s": 1800, "place": "weixin", "of": "mentioned" if kind == "push" else "attached"}
    with store.jobs.transaction() as db:
        store.event(db, item, NOW+1900, "mentioned")
        store.event(db, item, NOW+1950, "mentioned")
    store.record_message("personal", PRIVATE, at=NOW+1960)
    assert [e["detail"]["after_s"] for e in events(store) if e["event"] == "engaged"] == [1800, 10]
    with store.jobs.transaction() as db:
        store.event(db, item, NOW+2000, "mentioned")
    store.record_message("personal", PRIVATE, at=NOW+2001+DAY)
    assert len([e for e in events(store) if e["event"] == "engaged"]) == 2


def test_usage_saved_for_valid_and_unparseable_responses(tmp_path):
    class UsageScript(Script):
        async def chat_limited(self, messages, **kwargs):
            response = await super().chat_limited(messages, **kwargs)
            return {**response, "usage": {"prompt_tokens": 17, "completion_tokens": 4}}
    store = store_at(tmp_path)
    for i, client in enumerate((UsageScript({}), UsageScript("invalid"), Script({}))):
        store.record_message("personal", PRIVATE, at=NOW+i)
        asyncio.run(plan_once(store, (client, "test", lambda: ""), now=NOW+i))
    with store.jobs.connect() as db:
        assert [tuple(r) for r in db.execute("SELECT outcome,prompt_tokens,completion_tokens FROM followup_passes "
                                             "ORDER BY id")] == [("ok", 17, 4), ("failed", 17, 4), ("ok", 0, 0)]


def test_production_events_and_exact_trial_totals(tmp_path):
    from agent.runtime.followups.stats import stats

    store = store_at(tmp_path)
    set_quiet_hours(tmp_path, None)
    refs = [store.record_message("personal", PRIVATE, at=NOW-3700+i) for i in range(4)]
    ops = [addition(refs[0], what=PRIVATE, event_at="2026-12-04 13:00", plan={"how":"push","at":"2026-12-04 10:00"}),
           addition(refs[1], kind="commitment", event_at="2026-12-04 13:00", plan={"how":"attach","at":"2026-12-04 10:00"}),
           research(refs[2], question=PRIVATE, urgent=False, window={"from":"2026-12-04 10:00","to":"2026-12-18 10:00"}),
           research(refs[3], urgent=3)]
    result = asyncio.run(plan_once(store, (Script({"add": ops}), "test", lambda: ""), now=NOW-3600,
                                   clock=lambda: NOW-3596))
    assert result["added"] == 3
    [q] = [i for i in store.list_items(NOW)["open"] if i["kind"] == "followup"]
    with store.jobs.transaction() as db:
        store.update_item(db, q["id"], {"plan_at": NOW}, NOW-60, event="deferred", reason="cap")
    with followup_turn("personal"):
        assert attach_note(store, NOW)
    fire(store)
    for _ in range(2):
        run = store.jobs.claim_due(now=NOW)
        is_check = run["spec"].get("check", False)
        store.jobs.finish(run["id"], "completed", output="NO_UPDATE" if is_check else PRIVATE, quiet=is_check,
                          usage={"prompt_tokens": 10, "completion_tokens": 2}, now=NOW+60)
    fire(store, NOW+60)
    store.record_message("weixin", PRIVATE, at=NOW+1860)
    for answered in (False, True):
        at = store.item(q["id"])["plan_at"]
        fire(store, at)
        run = store.jobs.claim_due(now=at)
        date = datetime.fromtimestamp(at-3540, TZ).strftime("%Y-%m-%d %H:%M")
        store.jobs.finish(run["id"], "completed", output=PRIVATE, now=at+60, usage={"prompt_tokens": 20,"completion_tokens": 3},
                          meta=json.dumps({"published": date, "answered": answered}))
        fire(store, at+60)
        if answered:
            store.record_message("personal", PRIVATE, at=at+120)
    rows = events(store)
    records = lambda name: [r["detail"] for r in rows if r["event"] == name]
    assert sorted(records("added"), key=lambda d: d["kind"]) == [
        {"kind":"commitment","lead_s":10800,"plan_how":"attach","adjust":[]},
        {"kind":"event","lead_s":10800,"plan_how":"push","adjust":[]},
        {"kind":"followup","window_s":14*DAY,"waiting":True,"urgent":False,"adjust":[]}]
    assert records("fired") == [{"lead_s":10800,"delay_s":0}]
    assert records("mentioned") == [{"place":"personal","delay_s":60}]
    assert records("attached") == [{"place":"personal","delay_s":0}]
    assert records("deferred") == [{"reason":"cap"}]
    assert records("check_started") == [{"n":n,"delay_s":0} for n in (1,2,3)]
    assert records("check_done") == [{"n":1,"outcome":"quiet","seconds":60},
                                    {"n":2,"outcome":"reported","seconds":60,"answered":False,"lateness_s":3600},
                                    {"n":3,"outcome":"reported","seconds":60,"answered":True,"lateness_s":3600}]
    assert all(d["reason"] == "done" and d["age_s"] > 0 for d in records("closed"))
    assert PRIVATE not in json.dumps(rows, ensure_ascii=False)
    report = stats(tmp_path, 14, now=at+121)
    assert report["days"] == 14 and report["from"] < report["to"]
    p, r, qstats = (report[k] for k in ("planner","reminders","research"))
    assert (p["passes"],p["ok"],p["failed"],p["messages"],p["added"],p["updated"],p["closed"],p["rejected"],
            p["prompt_tokens"],p["completion_tokens"],p["median_seconds"]) == (
            1,1,0,4,{"event":1,"commitment":1,"followup":1},0,0,{"bad_flag":1},0,0,4)
    assert (r["created"],r["pushed"],r["attached"],r["skipped_at_fire"],r["push_failed"],r["to_attach"],
            r["quiet_shift"],r["late_plan"],r["median_lead_hours"],r["median_delivery_delay_minutes"],
            r["engaged_2h"],r["closed"]["done"]) == (
            {"event":1,"commitment":1},1,1,0,0,{"cap":0,"quiet":0,"inactive":0},
            0,0,3,0.5,{"personal":0,"weixin":2,"none":0},2)
    assert (qstats["created"], qstats["checks"], qstats["quiet"], qstats["reported"], qstats["failed"],
            qstats["answered"],qstats["deferred"],qstats["window_moves"],qstats["median_lateness_hours"],
            qstats["checks_before_first_report"],qstats["engaged_2h"],qstats["closed"]["done"],
            qstats["tokens"],qstats["median_check_minutes"]) == (
            1,3,1,2,0,1,{"cap":1,"inactive":0},0,1,1,{"personal":1,"weixin":0,"none":1},1,58,1)
    assert PRIVATE not in json.dumps(report, ensure_ascii=False)


def test_stats_commands_are_read_only_even_for_an_empty_home(tmp_path, monkeypatch, capsys):
    home = tmp_path / "empty"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    output, error = jobs_commands.execute_jobs_command(["followups","stats"], home=home)
    assert not error and json.loads(output)["days"] == 14
    assert jobs_commands.main(["followups","stats","--days","90"]) == 0
    assert json.loads(capsys.readouterr().out)["research"]["checks"] == 0
    assert not (home / "jobs").exists()
    for days in ("0", "91", "text"):
        assert jobs_commands.execute_jobs_command(["followups","stats","--days",days],home=home)[1]
