import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.cli.followup_preferences import set_preference
from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.followups.timing import next_check
from agent.runtime.message_time import strip_leading_message_time_marker
from agent.runtime.jobs.calendar import set_quiet_hours
from agent.runtime.jobs.store import note_interaction
from test_followup_delivery import NOW, deliver, fire, seed
from test_followup_planner import Script, run_plan, ts
from test_followup_research_storage import TZ
from test_followup_storage import DAY, item_values, store_at
from test_persistent_jobs_worker import environment, provider  # noqa: F401


@pytest.fixture(autouse=True)
def _agent_timezone(monkeypatch):
    # Expected times are built in TZ, so the code under test must use the same zone on any host.
    monkeypatch.setenv("AGENT_TIMEZONE", TZ.key)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    return store_at(tmp_path / "home")


def research_item(store, *, start=NOW, end=NOW + 10*DAY, waiting=False, urgent=False, done=0, prior=False):
    with store.jobs.transaction() as db:
        ident = store.add_item(db, {**item_values(start), "kind": "followup", "what": "耳机价格",
                               "question": "耳机多少钱？", "known": "等待发布", "window_from": start,
                               "window_to": end, "event_at": end, "plan_at": start, "plan_how": "check",
                               "waiting": waiting, "urgent": urgent}, start-600)
        db.execute("UPDATE followups SET checks_done=?,last_report=?,last_report_at=? WHERE id=?",
                   (done, "上次的报价" if prior else "", start-3600 if prior else None, ident))
    return ident


def claim_check(store, ident, now=NOW):
    fire(store, now)
    item = store.item(ident)
    assert item["state"] == "firing"
    run = store.jobs.claim_due(now=now)
    assert run and run["job_id"] == item["job_id"]
    return run


@pytest.mark.parametrize(("case", "settle_first", "waiting"), [
    ("answered", True, True), ("answered", False, False), ("reported", True, False), ("quiet", True, True),
    ("invalid_meta", True, False), ("move", True, False), ("invalid_move", True, False),
    ("last_report", True, True), ("last_quiet", True, True), ("last_quiet_after_report", True, False),
])
def test_real_check_worker_and_terminal_receipts(tmp_path, provider, case, settle_first, waiting):  # noqa: F811
    home = tmp_path / "worker-home"
    env = environment(home, provider)
    (home / "settings.json").write_text('{"selected_model":"fixture"}')
    store = store_at(home)
    set_quiet_hours(home, None)
    done = 3 if case.startswith("last_") else 0
    prior = case == "last_quiet_after_report"
    ident = research_item(store, waiting=waiting, done=done, prior=prior)
    run = claim_check(store, ident)
    spec = run["spec"]
    assert (spec["kind"], spec["check"], spec["web"], spec["model"], spec["max_iterations"],
            spec["timeout_seconds"], spec["idle_seconds"]) == ("followup", True, True, "", 15, 900, 180)
    assert spec["targets"] == ["desktop"]
    assert spec["prompt"] == f"跟进事项 {ident} 第 {done+1} 次检查"
    assert spec["original_request"] == f"跟进事项 {ident}：耳机多少钱？"
    assert Path(spec["workdir"]) == store.jobs.root / "followup-work" / run["job_id"]
    quiet = case in ("quiet", "last_quiet", "last_quiet_after_report", "move", "invalid_move")
    meta = {"answered": case == "answered", "published": None,
            "next_from": {"move": "2026-12-11", "invalid_move": "2027-03-01"}.get(case)}
    raw = " **`NO_UPDATE`**. " if quiet else "今天公布了价格。"
    newline = "\r" if case == "invalid_meta" else "\r\n" if case == "quiet" else "\n"
    provider.reply = raw + newline + "META: " + ("not-json" if case == "invalid_meta" else json.dumps(meta)) + "\n  "
    with store.jobs.transaction() as db:
        db.execute("UPDATE followups SET known='运行时的已知信息' WHERE id=?", (ident,))
    output = subprocess.run([sys.executable, "-m", "agent.cli.jobs_worker", "--home", str(home), "--run", run["id"]],
                            env=env, capture_output=True, text=True, timeout=40)
    assert output.returncode == 0, output.stderr
    [request] = provider.requests
    body = request["body"]
    assert {t["function"]["name"] for t in body["tools"]} == {"current_time", "search_web", "fetch_url", "search_status"}
    from agent.runtime.followups.research import CHECK_PROMPT
    assert body["messages"][0]["content"] == CHECK_PROMPT
    authored = next(m["content"] for m in body["messages"] if m["role"] == "user")
    # The worker adds a date line first when the computer's time zone is not the configured one.
    authored = authored.rpartition("[END DATE ANCHOR]")[2].lstrip()
    payload = json.loads(strip_leading_message_time_marker(authored))
    assert payload["now"] and (payload["check"], payload["of"]) == (done+1, 4)
    assert (payload["question"], payload["known"]) == ("耳机多少钱？", "运行时的已知信息")
    assert payload["window"] == {"from": "2026-12-04 10:00 周五", "to": "2026-12-14 10:00 周一"}
    assert payload["noted"][0]["place"] == "微信" and payload["noted"][0]["text"] == "周五复诊"
    assert payload["last_report"] == ({"at": "2026-12-04 09:00 周五", "text": "上次的报价"} if prior else None)
    actual = store.jobs.run(run["id"])
    assert actual["state"] == "completed" and bool(actual["quiet"]) == quiet
    assert actual["output"].strip() == raw.strip()
    assert (json.loads(actual["meta"]) if actual["meta"] else {}) == ({} if case == "invalid_meta" else meta)
    store.jobs.deliver_pending(now=NOW)
    if settle_first:
        fire(store)
    saved, desktop = deliver(store)
    fire(store)
    assert saved == ([] if quiet else ["【跟进：耳机价格】\n今天公布了价格。"])
    assert len(desktop) == int(not quiet)
    if desktop:
        assert desktop[0]["personal_result"] and desktop[0]["run_id"] == run["id"]
        assert raw not in desktop[0]["body"]
    assert deliver(store) == ([], [])
    item = store.item(ident)
    assert item["checks_done"] == done+1
    if not quiet:
        assert item["last_report"] == raw and item["last_report_at"] == NOW
    if done == 3 or case == "answered":
        assert (item["state"], item["closed_reason"], item["closed_run"]) == (
            "closed", "expired" if case == "last_quiet" else "done", run["id"])
    else:
        first = ts("2026-12-11 00:00") if case == "move" else NOW
        assert item["state"] == "open" and item["window_from"] == first
        assert item["plan_at"] == (first if case == "move" else next_check(first, 1, False, item["window_to"], None, TZ))
    with store.jobs.connect() as db:
        assert db.execute("SELECT count(*) FROM followup_events WHERE event='check_started'").fetchone()[0] == 1
        event = db.execute("SELECT * FROM followup_events WHERE event='check_done'").fetchone()
        assert json.loads(event["detail"])["outcome"] == ("quiet" if quiet else "reported")


@pytest.mark.parametrize("owner", ["person", "planner"])
def test_closed_by_person_or_planner_blocks_even_a_completed_check(store, owner):
    ident = research_item(store, waiting=True)
    run = claim_check(store, ident)
    assert store.jobs.start(run["id"])
    if owner == "person":
        assert not execute_jobs_command(["followups", "dismiss", ident], home=store.jobs.home)[1]
    else:
        ref = store.record_message("personal", "已经查到了", at=NOW)
        reply = {"close": [{"id": ident, "reason": "done", "evidence": [ref]}]}
        assert run_plan(store, Script(reply), now=NOW)["closed"] == 1
    store.jobs.finish(run["id"], "completed", output="结果", meta='{"answered":true}', now=NOW)
    store.jobs.deliver_pending(now=NOW)
    fire(store)
    assert deliver(store) == ([], [])
    assert (store.item(ident)["state"], store.item(ident)["closed_run"]) == ("closed", "")
    assert [(p["state"], p["detail"]) for p in store.jobs.pushes(run["id"])] == [("failed", "followup closed")]*2


@pytest.mark.parametrize("outcome", ["failed", "unknown", "skipped", "stalled"])
def test_failed_check_counts_once_and_never_retries_that_job(store, outcome):
    ident = research_item(store)
    fire(store)
    job = store.item(ident)["job_id"]
    if outcome == "stalled":
        fire(store, NOW+7199)
        assert store.item(ident)["state"] == "firing"
        fire(store, NOW+7200)
        assert store.jobs.job(job)["state"] == "removed"
    else:
        run = store.jobs.claim_due(now=NOW, over_budget=outcome == "skipped")
        if outcome != "skipped":
            store.jobs.finish(run["id"], outcome, now=NOW)
        fire(store, NOW+1)
    fire(store, NOW+7201)
    item = store.item(ident)
    assert (item["checks_done"], item["state"], item["plan_at"]) == (1, "open", ts("2026-12-06 07:30"))
    assert len(store.jobs.jobs()) == 1 and store.jobs.claim_due(now=NOW+7201) is None
    with store.jobs.connect() as db:
        event = db.execute("SELECT * FROM followup_events WHERE event='check_done' AND item_id=?", (ident,)).fetchone()
        assert json.loads(event["detail"])["outcome"] == "failed"
        if outcome == "stalled":
            assert event["reason"] == "stalled"


@pytest.mark.parametrize("limit", ["checks", "reports", "inactive"])
@pytest.mark.parametrize("expire", [False, True])
def test_check_deferrals_and_window_end(store, limit, expire):
    ident = research_item(store, end=NOW + (60 if expire else 3*DAY))
    with store.jobs.transaction() as db:
        if limit == "checks":
            for _ in range(5):
                store.event(db, ident, NOW-1, "check_started")
        elif limit == "reports":
            for event, detail in [("fired", "{}")]*2 + [("check_done", '{"outcome":"reported"}')]:
                db.execute("INSERT INTO followup_events(item_id,at,event,detail) VALUES (?,?,?,?)",
                           (ident, NOW-1, event, detail))
        else:
            note_interaction(store.jobs.home, now=NOW-7*DAY)
    fire(store)
    assert not store.jobs.jobs()
    item = store.item(ident)
    if expire:
        # Only an item that a check looked at can close with "nothing new".
        assert (item["state"], item["closed_reason"]) == ("closed", "expired" if limit == "reports" else "unchecked")
    else:
        assert (item["state"], item["plan_at"]) == ("open", ts("2026-12-05 07:30"))
    with store.jobs.connect() as db:
        assert db.execute("SELECT reason FROM followup_events WHERE event='deferred'").fetchone()[0] == (
            "inactive" if limit == "inactive" else "cap")


@pytest.mark.parametrize("in_progress", [False, True])
def test_daily_thread_budget_is_shared_with_reminders(store, in_progress):
    ident = research_item(store)
    with store.jobs.transaction() as db:
        for _ in range(2 if in_progress else 3):
            db.execute("INSERT INTO followup_events(item_id,at,event,detail) VALUES (?,?,'check_done',?)",
                       (ident, NOW, '{"outcome":"reported"}'))
        if in_progress:
            db.execute("UPDATE followups SET state='firing' WHERE id=?", (ident,))
    reminder = seed(store)
    fire(store)
    assert store.item(reminder)["plan_how"] == "attach"


def test_urgent_checks_have_first_choice_and_research_switch_leaves_reminders_running(store):
    regular = research_item(store, end=NOW+DAY)
    urgent = research_item(store, urgent=True, end=NOW+2*DAY)
    expired = research_item(store, end=NOW-1)
    with store.jobs.transaction() as db:
        for _ in range(4):
            store.event(db, regular, NOW-1, "check_started")
    set_preference("research", "off")
    reminder = seed(store)
    fire(store)
    assert store.item(reminder)["state"] == "firing"
    assert [store.item(i)["state"] for i in (regular, urgent, expired)] == ["open"]*3
    set_preference("research", "on")
    fire(store)
    assert store.item(urgent)["state"] == "firing" and store.item(regular)["state"] == "open"
    # Its time passed while checks were off, so nothing can be said about news.
    assert store.item(expired)["closed_reason"] == "unchecked"


def test_only_the_closing_run_can_send_after_quiet_hours(store):
    ident = research_item(store, waiting=True)
    r1 = claim_check(store, ident)
    store.jobs.finish(r1["id"], "completed", output="较早的消息", now=NOW)
    store.jobs.deliver_pending(now=NOW)
    fire(store)
    later = store.item(ident)["plan_at"]
    r2 = claim_check(store, ident, later)
    store.jobs.finish(r2["id"], "completed", output="最终消息", meta='{"answered":true}', now=later)
    store.jobs.deliver_pending(now=later)
    fire(store, later)
    assert deliver(store, later) == ([], [])
    saved, desktop = deliver(store, later+1800)
    assert saved == ["【跟进：耳机价格】\n最终消息"] and len(desktop) == 1
    assert {(p["state"], p["detail"]) for p in store.jobs.pushes(r1["id"])} == {("failed", "followup closed")}


def test_research_waits_out_long_quiet_hours_before_its_age_limit(store):
    ident = research_item(store, waiting=True)
    run = claim_check(store, ident)
    set_quiet_hours(store.jobs.home, {"start": "10:00", "end": "23:00"})
    store.jobs.finish(run["id"], "completed", output="新消息", meta='{"answered":true}', now=NOW)
    store.jobs.deliver_pending(now=NOW)
    fire(store)
    assert deliver(store, NOW) == ([], [])
    end = NOW + 13 * 3600
    saved, desktop = deliver(store_at(store.jobs.home), end)
    assert saved == ["【跟进：耳机价格】\n新消息"] and len(desktop) == 1
    assert deliver(store, end + 60) == ([], [])
