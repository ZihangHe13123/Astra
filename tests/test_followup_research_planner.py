import json

import pytest

from agent.cli import jobs_commands
from agent.runtime.jobs.calendar import set_quiet_hours
from test_followup_planner import NOW, Script, addition, run_plan, ts
from test_followup_storage import DAY, store_at


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    return store_at(tmp_path / "home")


def research(ref, **changes):
    return {"kind": "followup", "what": "耳机价格", "question": "新耳机多少钱？", "known": "尚未公布",
            "window": {"from": "2026-12-07", "to": "2026-12-11"}, "urgent": True,
            "waiting": True, "evidence": [ref], **changes}


def new_message(store, text="等价格", at=NOW-60):
    return store.record_message("weixin", text, at=at)


def create_research(store, **changes):
    result = run_plan(store, Script({"add": [research(new_message(store), **changes)]}))
    assert result["added"] == 1
    return store.list_items(NOW)["open"][0]


def test_research_input_and_saved_check_plan(store):
    item = create_research(store, event_at="invalid", plan={"how": "invalid"})
    assert (item["event_at"], item["all_day"], item["plan_how"]) == (ts("2026-12-11 23:59:59"), False, "check")
    assert (item["window_from"], item["plan_at"]) == (ts("2026-12-07 00:00"), ts("2026-12-07 07:30"))
    new_message(store)
    script = Script({})
    run_plan(store, script)
    [sent] = script.requests[0][0]["items"]
    assert {k: sent[k] for k in ("question", "known", "waiting", "urgent", "checks_done")} == {
        "question": "新耳机多少钱？", "known": "尚未公布", "waiting": True, "urgent": True, "checks_done": 0}
    assert sent["waiting"] is True and sent["urgent"] is True
    assert sent["window"] == {"from": "2026-12-07 00:00 周一", "to": "2026-12-11 23:59 周五"}


@pytest.mark.parametrize(("change", "reason"), [
    ({"what": ""}, "bad_text"), ({"question": ""}, "bad_text"), ({"question": "字"*201}, "bad_text"),
    ({"known": "字"*301}, "bad_text"), ({"known": "a\tb"}, "bad_text"),
    ({"question": "q\n?"}, "bad_text"), ({"window": {"from": "no", "to": "2026-12-12"}}, "bad_time"),
    ({"window": {"from": "2026-12-02", "to": "2026-12-03"}}, "past_event"),
    ({"window": {"from": "2026-12-11", "to": "2026-12-10"}}, "bad_window"),
    ({"window": {"from": "2027-02-04", "to": "2027-02-05"}}, "too_far"),
    ({"waiting": 1}, "bad_flag"), ({"urgent": None}, "bad_flag"),
    ({"evidence": [-1]}, "bad_evidence"),
])
def test_invalid_research_leaves_valid_sibling_intact(store, change, reason):
    bad = research(new_message(store), **change)
    good = research(new_message(store), what="保留")
    result = run_plan(store, Script({"add": [bad, good]}))
    assert (result["added"], result["rejected"]) == (1, {reason: 1})
    assert [i["what"] for i in store.list_items(NOW)["open"]] == ["保留"]


def test_window_adjustments_and_optional_flags(store):
    op = research(new_message(store), window={"from": "2026-12-04 07:00", "to": "2027-01-16"})
    del op["waiting"], op["urgent"]
    result = run_plan(store, Script({"add": [op]}))
    assert result["rejected"] == {"late_window": 1, "window_clamped": 1}
    [item] = store.list_items(NOW)["open"]
    assert item["window_from"] == item["plan_at"] == NOW+120
    assert item["event_at"] == item["window_to"] == NOW+120+14*DAY
    assert not item["waiting"] and not item["urgent"]
    late = research(new_message(store), window={"from": "2026-12-04 07:00", "to": "2026-12-04 08:01"})
    good = addition(new_message(store))
    result = run_plan(store, Script({"add": [late, good]}))
    assert result["added"] == 1 and result["rejected"] == {"late_window": 1, "past_event": 1}


def test_research_limit_and_duplicate(store):
    for group in range(2):
        ops = [research(new_message(store), question=f"价格 {group}-{i}？") for i in range(5)]
        assert run_plan(store, Script({"add": ops}))["added"] == 5
    one = research(new_message(store))
    reminder = addition(new_message(store))
    result = run_plan(store, Script({"add": [one, reminder, reminder]}))
    assert result["added"] == 1 and result["rejected"] == {"too_many_followups": 1, "duplicate": 1}


def test_edit_window_details_busy_and_four_checks(store):
    set_quiet_hours(store.jobs.home, {"start": "22:00", "end": "07:00"})
    item = create_research(store)
    ident = item["id"]
    def edit(**changes):
        return run_plan(store, Script({"update": [{"id": ident, "evidence": [new_message(store)], **changes}]}))
    with store.jobs.transaction() as db:
        db.execute("UPDATE followups SET checks_done=2,state='firing' WHERE id=?", (ident,))
    assert edit(what="不能改")["rejected"] == {"busy": 1}
    with store.jobs.transaction() as db:
        db.execute("UPDATE followups SET state='open' WHERE id=?", (ident,))
    assert edit(what="新名字", question="价格？", known="", waiting=False, urgent=False)["updated"] == 1
    assert edit(window={"from": "2026-12-09", "to": "2026-12-12"})["updated"] == 1
    item = store.item(ident)
    assert item["anchor_done"] == 2
    assert (item["plan_at"], item["checks_done"], item["question"], item["known"], item["waiting"],
            item["urgent"], item["what"]) == (ts("2026-12-09 06:30"), 2, "价格？", "", False, False, "新名字")
    with store.jobs.transaction() as db:
        db.execute("UPDATE followups SET checks_done=4 WHERE id=?", (ident,))
    assert edit(window={"from": "2026-12-10", "to": "2026-12-13"})["updated"] == 1
    assert store.item(ident)["closed_reason"] == "expired"


def test_research_switch_on_both_command_entry_points(store, capsys):
    def command(*args):
        output, error = jobs_commands.execute_jobs_command(["followups", *args], home=store.jobs.home)
        assert not error
        return json.loads(output)
    assert command("status")["research"] == "on"
    assert jobs_commands.main(["followups", "research", "off"]) == 0
    assert json.loads(capsys.readouterr().out)["research"] == "off"
    assert command("status")["mode"] == "on"
    assert command("research", "on")["research"] == "on"
    assert jobs_commands.execute_jobs_command(["followups", "research", "other"], home=store.jobs.home)[1]
