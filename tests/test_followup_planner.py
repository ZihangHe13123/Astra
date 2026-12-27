import asyncio
import json
from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from agent.cli.jobs_commands import execute_jobs_command
from test_followup_storage import DAY, item_values, store_at


def ts(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Asia/Singapore")).timestamp()


NOW = ts("2026-12-04 08:00")


class Script:
    def __init__(self, result):
        self.result = result
        self.requests = []

    async def chat_limited(self, messages, **kwargs):
        self.requests.append((json.loads(messages[1]["content"]), kwargs))
        value = self.result() if callable(self.result) else self.result
        return {"content": json.dumps(value) if isinstance(value, dict) else value}


def addition(msg, **overrides):
    return dict({"kind": "event", "what": "复诊", "event_at": "2026-12-04 10:00",
                 "plan": {"at": "2026-12-04 09:00", "how": "push"}, "evidence": [msg]}, **overrides)


def run_plan(store, script, *, now=NOW, reasoning="high", allowed=lambda: ""):
    from agent.runtime.followups.planner import plan_once

    return asyncio.run(plan_once(store, (script, "test", allowed), now=now, reasoning=reasoning))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    return store_at(tmp_path / "state")


def test_a_credential_never_reaches_the_planner(store):
    key = "sk-ant-api03-" + "Ab1" * 20
    store.record_message("personal", f"用这个 {key} 试一下，明天十点复诊", at=NOW - 60)
    script = Script({})
    run_plan(store, script)
    sent = json.dumps(script.requests[0][0], ensure_ascii=False)
    assert "明天十点复诊" in sent and "Ab1Ab1" not in sent


@pytest.mark.parametrize("reasoning", ["off", "high"])
def test_input_dates_relative_to_sent_jobs_items_and_reasoning(store, tmp_path, reasoning):
    for i in range(13):
        store.record_message("personal", str(i), at=NOW - DAY + i)
    with store.jobs.transaction() as db:
        store.record_pass(db, started_at=NOW-100, finished_at=NOW-100, through=13, outcome="ok")
        identity = store.add_item(db, item_values(NOW - 1), NOW - 1)
    first = store.record_message("weixin", "明天十点", at=ts("2026-12-03 21:10"))
    for name, delay in [("我建的", 500), ("内部", 600), ("太远", DAY * 31)]:
        row = store.jobs.add(name=name, prompt=name, original_request=name, workdir=tmp_path,
                             next_at=NOW + delay, now=NOW, kind="reminder")
        if name == "内部":
            with store.jobs.transaction() as db:
                db.execute("UPDATE jobs SET spec=json_set(spec,'$.kind','followup') WHERE id=?", (row["id"],))
    script = Script({"add": [addition(first)]})
    result = run_plan(store, script, reasoning=reasoning)
    assert result["added"] == 1 and store.cursor() == first
    payload, options = script.requests[0]
    assert payload["now"] == "2026-12-04 08:00 周五" and payload["quiet_hours"] == "23:00-08:00"
    assert "Asia/Singapore" in payload["timezone"] and "+08:00" in payload["timezone"]
    assert len(payload["dates"]) == 14 and payload["dates"][0] == "2026-12-04 周五（今天）"
    assert payload["dates"][-1].startswith("2026-12-17 周四")
    assert [m["id"] for m in payload["earlier_messages"]] == list(range(4, 14))
    assert payload["new_messages"] == [{"id": first, "sent": "2026-12-03 21:10 周四", "place": "微信", "text": "明天十点"}]
    assert [i["id"] for i in payload["items"]] == [identity]
    assert [j["name"] for j in payload["existing_jobs"]] == ["我建的"]
    assert options == dict(max_tokens=2000, temperature=0.1, max_retries=0,
                           **({"disable_thinking": False, "request_timeout": 300, "reasoning_effort": "high"}
                              if reasoning == "high" else {"disable_thinking": True, "request_timeout": 90}))


@pytest.mark.parametrize(("code", "operation", "overrides"), [
    ("bad_evidence", "add", {"evidence": [True]}), ("bad_evidence", "add", {"evidence": [555]}),
    ("no_new_evidence", "add", {"evidence": [1]}), ("bad_kind", "add", {"kind": "routine"}),
    ("bad_text", "add", {"what": "a\u0000b"}), ("bad_time", "add", {"event_at": "Friday"}),
    ("past_event", "add", {"event_at": "2026-12-03"}), ("too_far", "add", {"event_at": "2028-01-01"}),
    ("bad_plan", "add", {"plan": {"at": "2026-12-04 09:55", "how": "push"}}),
    ("bad_plan", "add", {"plan": {"at": "2026-12-04 09:00", "how": "mail"}}),
    ("bad_plan", "add", {"plan": {"at": "2026-12-04 08:01", "how": "attach"}}),
    ("bad_reason", "close", {"reason": "postponed"}), ("unknown_item", "close", {"id": "ended", "reason": "done"}),
    ("busy", "update", {"what": "改期"}), ("duplicate", "add", {}),
])
def test_individual_rejection_keeps_valid_sibling(store, code, operation, overrides):
    old, new, good = [store.record_message("personal", text, at=NOW - 100 + n)
                      for n, text in enumerate(["old", "next", "good"])]
    with store.jobs.transaction() as db:
        store.record_pass(db, started_at=NOW-500, finished_at=NOW-300, outcome="ok", through=old)
        ident = store.add_item(db, {**item_values(NOW, old), "event_at": NOW + 7200}, NOW)
        if code == "busy":
            store.update_item(db, ident, {"state": "firing"}, NOW, event="fired")
        if code == "unknown_item":
            store.close_item(db, ident, "done", NOW)
    bad = addition(new, **overrides) if operation == "add" else {"id": ident, "evidence": [new], **overrides}
    if code == "unknown_item":
        bad["id"] = ident
    reply = {operation: [bad]}
    reply.setdefault("add", []).append(addition(good, what="合法"))
    result = run_plan(store, Script(reply))
    assert result["rejected"] == {code: 1} and (result["added"], result["updated"], result["closed"]) == (1, 0, 0)
    assert any(i["what"] == "合法" for i in store.list_items(NOW)["open"])
    with store.jobs.connect() as db:
        assert json.loads(db.execute("SELECT rejected FROM followup_passes ORDER BY id DESC").fetchone()[0]) == {code: 1}


@pytest.mark.parametrize(("existing", "expected", "code"), [(0, 5, "too_many"), (28, 2, "too_many_open")])
def test_open_and_per_pass_limits(store, existing, expected, code):
    with store.jobs.transaction() as db:
        for i in range(existing):
            store.add_item(db, item_values(NOW, 100+i), NOW)
    additions = [addition(store.record_message("weixin", str(i), at=NOW-10+i), what=f"提醒 {i}") for i in range(6)]
    result = run_plan(store, Script({"add": additions}))
    assert (result["added"], result["rejected"]) == (expected, {code: 6-expected})


@pytest.mark.parametrize("action", ["add", "update"])
@pytest.mark.parametrize("how", ["push", "attach"])
def test_late_plan_keeps_todays_commitment_on_add_and_update(store, action, how):
    now = ts("2026-12-04 10:00")
    ref = store.record_message("personal", "我周五前把季度报告发给老板", at=ts("2026-11-30 10:00"))
    plan = {"at": "2026-12-03 10:00", "how": how}
    op = addition(ref, kind="commitment", what="交季度报告", event_at="2026-12-04", plan=plan)
    target = None
    if action == "update":
        with store.jobs.transaction() as db:
            previous = {**item_values(now), "kind": "commitment", "what": "交季度报告"}
            target = store.add_item(db, previous, now - DAY)
            store.update_item(db, target, {"state": "mentioned"}, now - 1, event="mentioned")
        op = {"id": target, "event_at": "2026-12-04", "plan": plan, "evidence": [ref]}

    result = run_plan(store, Script({action: [op]}), now=now)
    assert result["added" if action == "add" else "updated"] == 1
    assert result["rejected"] == {"late_plan": 1}
    [item] = store.list_items(now)["open"]
    assert target is None or item["id"] == target
    assert (item["state"], item["plan_at"], item["plan_how"]) == ("open", now + 120, how)
    assert item["all_day"] and item["event_at"] == ts("2026-12-04 00:00")
    with store.jobs.connect() as db:
        assert json.loads(db.execute("SELECT rejected FROM followup_passes").fetchone()[0]) == {"late_plan": 1}


@pytest.mark.parametrize(("event_at", "final_how", "final_time", "quiet_reason"), [
    ("2026-12-05 10:00", "push", "2026-12-05 08:00", "quiet_shift"),
    ("2026-12-05 07:55", "attach", "2026-12-04 23:01", "quiet_to_attach"),
])
def test_late_push_uses_quiet_hours_at_the_adjusted_time(store, event_at, final_how, final_time, quiet_reason):
    now = ts("2026-12-04 22:59")
    ref = store.record_message("weixin", "明早去医院", at=now-300)
    op = addition(ref, event_at=event_at, plan={"at": "2026-12-04 20:00", "how": "push"})
    result = run_plan(store, Script({"add": [op]}), now=now)
    assert result["rejected"] == {"late_plan": 1, quiet_reason: 1}
    [item] = store.list_items(now)["open"]
    assert (item["plan_how"], item["plan_at"]) == (final_how, ts(final_time))


def test_late_plan_for_an_imminent_event_attaches_now_but_a_time_after_the_event_is_rejected(store):
    now = ts("2026-12-04 10:00") + 30
    valid_ref = store.record_message("weixin", "五分钟后复诊", at=now-300)
    bad_ref = store.record_message("personal", "马上交报告", at=now-200)
    valid = addition(valid_ref, event_at="2026-12-04 10:05", plan={"at": "2026-12-03 10:00", "how": "push"})
    invalid = addition(bad_ref, event_at="2026-12-04 10:01", plan={"at": "2026-12-04 10:02", "how": "push"})
    inside_cutoff = addition(bad_ref, event_at="2026-12-04 10:05", plan={"at": "2026-12-04 10:00", "how": "push"})
    result = run_plan(store, Script({"add": [invalid, inside_cutoff, valid]}), now=now)
    assert result["added"] == 1 and result["rejected"] == {"bad_plan": 2, "late_plan": 1}
    [item] = store.list_items(now)["open"]
    assert (item["plan_how"], item["plan_at"]) == ("attach", now)
    assert [e["message_id"] for e in item["evidence"]] == [valid_ref]


def _planned_event(store, *, state="open"):
    old = store.record_message("weixin", "周五复诊", at=NOW - 4000)
    new = store.record_message("personal", "改一下提醒", at=NOW - 60)
    planned = ts("2026-12-10 10:00") if state == "open" else NOW - 3600 + 37
    with store.jobs.transaction() as db:
        store.record_pass(db, started_at=NOW-500, finished_at=NOW-300, outcome="ok", through=old)
        ident = store.add_item(db, {**item_values(NOW, old), "event_at": ts("2026-12-11 10:00"),
                                    "plan_at": planned}, NOW - 4000)
        if state == "mentioned":
            store.update_item(db, ident, {"state": state, "mentioned_at": NOW - 3000,
                                          "mentioned_place": "push", "job_id": "old-job"}, NOW - 3000,
                              event="mentioned")
        elif state == "firing":
            store.update_item(db, ident, {"state": state}, NOW - 100, event="fired")
    return ident, new


@pytest.mark.parametrize(("state", "how", "when", "expected", "adjustments"), [
    ("open", "push", "2026-12-09 20:00", "2026-12-09 20:00", {}),
    ("open", "attach", "2026-12-10 10:00", "2026-12-10 10:00", {}),
    ("mentioned", "push", "2026-12-10 09:00", "2026-12-10 09:00", {}),
    ("open", "push", "2026-12-09 23:20", "2026-12-10 08:00", {"quiet_shift": 1}),
])
def test_plan_only_update_reopens_event_and_preserves_event_time(store, state, how, when, expected, adjustments):
    ident, new = _planned_event(store, state=state)
    op = {"id": ident, "evidence": [new], "plan": {"at": when, "how": how}}
    if how == "attach":
        op["event_at"] = "2026-12-11 10:00"
    result = run_plan(store, Script({"update": [op]}))
    assert result["updated"] == 1 and result["rejected"] == adjustments
    item = store.item(ident)
    assert (item["event_at"], item["all_day"]) == (ts("2026-12-11 10:00"), False)
    assert (item["plan_how"], item["plan_at"]) == (how, ts(expected))
    assert (item["state"], item["mentioned_at"], item["mentioned_place"], item["job_id"]) == ("open", None, "", "")
    assert [e["message_id"] for e in item["evidence"]] == [new]


def test_plan_only_update_repeating_past_minute_keeps_mention_and_only_edits_text(store, monkeypatch):
    from agent.runtime.followups import decisions

    ident, new = _planned_event(store, state="mentioned")
    before = store.item(ident)
    planner = Mock(wraps=decisions._plan)
    monkeypatch.setattr(decisions, "_plan", planner)
    op = {"id": ident, "evidence": [new], "what": "牙科复诊", "plan": {"at": "2026-12-04 07:00", "how": "push"}}
    result = run_plan(store, Script({"update": [op]}))
    assert result["updated"] == 1 and not result["rejected"]
    item = store.item(ident)
    assert item["what"] == "牙科复诊"
    assert all(item[key] == before[key] for key in (
        "state", "event_at", "all_day", "plan_at", "plan_how", "mentioned_at", "mentioned_place", "job_id", "evidence"))
    planner.assert_not_called()


@pytest.mark.parametrize(("state", "plan", "reason"), [
    ("open", None, "bad_plan"),
    ("open", {"at": "2026-12-09", "how": "push"}, "bad_plan"),
    ("open", {"at": "2026-12-10 10:00", "how": "mail"}, "bad_plan"),
    ("firing", {"at": "2026-12-10 10:00", "how": "push"}, "busy"),
])
def test_plan_only_update_rejects_invalid_or_busy_without_changing_item(store, state, plan, reason):
    ident, new = _planned_event(store, state=state)
    before = store.item(ident)
    op = {"id": ident, "evidence": [new], "what": "不要保存", "plan": plan}
    result = run_plan(store, Script({"update": [op]}))
    assert not result["updated"] and result["rejected"] == {reason: 1}
    assert store.item(ident) == before


def test_quiet_adjustments_and_reschedule_a_mentioned_item(store):
    first, second = [store.record_message("weixin", str(i), at=NOW-10+i) for i in range(2)]
    result = run_plan(store, Script({"add": [addition(first, event_at="2026-12-05 10:00",
                        plan={"at": "2026-12-04 23:30", "how": "push"}),
                        addition(second, event_at="2026-12-05 07:55", plan={"at": "2026-12-05 04:00", "how": "push"})]}))
    assert result["rejected"] == {"quiet_shift": 1, "quiet_to_attach": 1}
    attached, shifted = store.list_items(NOW)["open"]
    assert (attached["plan_how"], attached["plan_at"]) == ("attach", ts("2026-12-05 04:00"))
    assert (shifted["plan_how"], shifted["plan_at"]) == ("push", ts("2026-12-05 08:00"))
    with store.jobs.transaction() as db:
        store.update_item(db, shifted["id"], {"state": "mentioned", "mentioned_at": NOW, "mentioned_place": "push"},
                          NOW, event="mentioned")
    nxt = store.record_message("personal", "改期", at=NOW)
    result = run_plan(store, Script({"update": [{"id": shifted["id"], "evidence": [nxt], "event_at": "2026-12-08",
                                       "plan": {"at": "2026-12-08 09:00", "how": "attach"}}],
                                    "close": [{"id": attached["id"], "reason": "cancelled", "evidence": [nxt]}]}))
    assert result["updated"] == result["closed"] == 1
    moved = store.item(shifted["id"])
    assert moved["state"] == "open" and moved["all_day"] and moved["event_at"] == ts("2026-12-08")
    assert store.item(attached["id"])["closed_reason"] == "cancelled"


def test_failures_keep_cursor_and_revocation_prevents_dispatch(store):
    store.record_message("weixin", "约定", at=NOW-10)
    script = Script("not JSON")
    assert run_plan(store, script, allowed=lambda: "mode_off")["skipped"] == "mode_off"
    assert not script.requests
    assert run_plan(store, script)["outcome"] == "failed" and store.cursor() == 0
    with store.jobs.connect() as db:
        assert [r[0] for r in db.execute("SELECT outcome FROM followup_passes")] == ["failed"]


@pytest.mark.parametrize("state", ["empty", "off", "daily_cap", "stopped"])
def test_idle_ticks_bound_settings_and_database_reads(store, monkeypatch, state):
    from agent.cli.followup_preferences import load_followups_mode, set_preference
    from agent.runtime.followups import planner as planning

    clock = [NOW - 600]
    settings_reads, status_reads = [], []
    script = Script({})
    route = Mock(return_value=(script, "fake", lambda: ""))
    status = planning.planning_status
    if state == "off":
        set_preference("off")
        store.record_message("personal", "约定", at=NOW - 1200)
    elif state == "stopped":
        store.record_message("personal", "约定", at=NOW - 4 * 3600)
    with store.jobs.transaction() as db:
        if state == "daily_cap":
            for _ in range(24):
                store.record_pass(db, started_at=NOW - 600, finished_at=NOW - 600, outcome="ok")
        elif state == "stopped":
            for i in range(3):
                store.record_pass(db, started_at=NOW - 3 * 3600 + i, finished_at=NOW - 3 * 3600 + i, outcome="failed")

    def read_mode():
        settings_reads.append(clock[0])
        # Bound the real file/SQLite I/O on a regression as well as in normal runs.
        if clock[0] < NOW + 7200:
            assert len(settings_reads) <= 240
        return load_followups_mode()

    def read_status(*args):
        status_reads.append(clock[0])
        if clock[0] < NOW + 7200:
            assert len(status_reads) <= 240
        return status(*args)

    connections = Mock(wraps=store.jobs.connect)
    monkeypatch.setattr(store.jobs, "connect", connections)
    monkeypatch.setattr(planning, "planning_status", read_status)
    planner = planning.FollowupPlanner(store, route=route, mode=read_mode, clock=lambda: clock[0])

    async def run():
        for index in range(2 * 3600 * 4):
            clock[0] = NOW + index / 4
            await planner.tick(False)
        route.assert_not_called()
        assert not script.requests and settings_reads[0] == NOW
        assert connections.call_count == len(status_reads)
        assert all(b - a >= 30 for a, b in zip(settings_reads, settings_reads[1:]))
        if state == "off":
            assert not status_reads
        else:
            assert status_reads == settings_reads
        if state == "daily_cap":
            midnight = ts("2026-12-05 00:00")
            store.record_message("weixin", "下一批", at=NOW + 7200)
            clock[0] = midnight - 0.25
            await planner.tick(False)
            assert settings_reads == status_reads == [NOW]
            clock[0] = midnight
            await planner.tick(False)
            assert planner.task is not None
            await planner.task
            assert settings_reads == status_reads == [NOW, midnight]
            assert len(script.requests) == 1

    asyncio.run(run())


def test_recent_message_is_checked_at_its_ten_minute_deadline(store, monkeypatch):
    from agent.runtime.followups import planner as planning

    clock = [NOW - 600]
    latest = NOW - 5
    store.record_message("weixin", "约定", at=latest)
    script = Script({})
    check = Mock(wraps=planning.planning_status)
    monkeypatch.setattr(planning, "planning_status", check)
    mode = Mock(return_value="on")
    planner = planning.FollowupPlanner(store, route=lambda: (script, "fake", lambda: ""), mode=mode, clock=lambda: clock[0])

    async def run():
        clock[0] = NOW
        for _ in range(int((latest + 600 - NOW) * 4)):
            await planner.tick(False)
            clock[0] += 0.25
        assert mode.call_count == check.call_count == 1 and not script.requests
        await planner.tick(False)
        assert planner.task is not None
        await planner.task
        assert mode.call_count == check.call_count == 2 and len(script.requests) == 1

    asyncio.run(run())


def test_request_now_wakes_the_next_idle_tick_after_route_or_batch_waits(store):
    from agent.runtime.followups.planner import FollowupPlanner

    clock = [NOW]
    entered, release = asyncio.Event(), asyncio.Event()

    class Held(Script):
        async def chat_limited(self, messages, **options):
            entered.set()
            await release.wait()
            return await super().chat_limited(messages, **options)

    script = Held({})
    route = Mock(return_value=(None, "no_model", ""))
    store.record_message("personal", "新约定", at=NOW)
    planner = FollowupPlanner(store, route=route, clock=lambda: clock[0])

    async def run():
        planner.request_now()
        await planner.tick(False)
        route.assert_called_once()
        route.return_value = (script, "fake", lambda: "")
        planner.request_now()
        clock[0] += 0.25
        await planner.tick(False)
        assert planner.task is not None
        await asyncio.wait_for(entered.wait(), timeout=2)
        store.record_message("personal", "又一条", at=clock[0])
        planner.request_now()  # The finishing pass will schedule a 120-second batch wait.
        release.set()
        await planner.task
        clock[0] += 0.25
        await planner.tick(False)
        await planner.task
        assert [len(payload["new_messages"]) for payload, _ in script.requests] == [1, 1]

    asyncio.run(run())


def test_scheduler_idle_batch_wait_failures_pause_and_request_now(store):
    from agent.runtime.followups.planner import FollowupPlanner

    async def scenario():
        clock = [NOW]
        script = Script("unreadable")
        route = Mock(return_value=(script, "fake", lambda: ""))
        planner = FollowupPlanner(store, route=route, clock=lambda: clock[0])
        async def tick(after=0, busy=False):
            clock[0] += after
            await planner.tick(busy)
            if planner.task:
                await planner.task
        for _ in range(24):
            await tick(3600)
        assert not script.requests
        store.record_message("weixin", "约定", at=clock[0])
        await tick(busy=True)
        await tick(599)
        assert not script.requests
        await tick(1)
        assert len(script.requests) == 1
        await tick(1799)
        assert len(script.requests) == 1
        await tick(1)
        await tick(3599)
        assert len(script.requests) == 2
        await tick(1)
        await tick(7200)
        planner.request_now()
        await tick()
        assert len(script.requests) == 3
        store.record_message("weixin", "新消息", at=clock[0])
        script.result = {"add": []}
        planner.request_now()
        await tick()
        assert len(script.requests) == 4 and store.cursor() == 2
        for i in range(62):
            store.record_message("personal", str(i), at=clock[0])
        planner.request_now()
        await tick()
        assert len(script.requests[-1][0]["new_messages"]) == 60
        await tick(119)
        assert len(script.requests) == 5
        await tick(1)
        assert len(script.requests) == 6 and store.cursor() == 64
        store.record_message("personal", "超过上限", at=clock[0])
        with store.jobs.transaction() as db:
            for _ in range(24):
                store.record_pass(db, started_at=clock[0], finished_at=clock[0], outcome="failed")
        planner.request_now()
        await tick()
        assert len(script.requests) == 6

    asyncio.run(scenario())


def test_scheduler_serializes_calls_and_respects_route_pause(store):
    from agent.runtime.followups.planner import FollowupPlanner

    async def scenario():
        clock = [NOW]
        store.record_message("personal", "约定", at=NOW-1000)
        entered, release = asyncio.Event(), asyncio.Event()

        class Held(Script):
            async def chat_limited(self, messages, **kwargs):
                entered.set()
                await release.wait()
                return await super().chat_limited(messages, **kwargs)

        client = Held({})
        route = Mock(return_value=(None, "no_model", ""))
        planner = FollowupPlanner(store, route=route, clock=lambda: clock[0])
        planner.request_now()
        await planner.tick(False)
        if planner.task:
            await planner.task
        clock[0] += 119
        await planner.tick(False)
        assert route.call_count == 1
        clock[0] += 1
        route.return_value = (client, "fake", lambda: "")
        await planner.tick(False)
        await asyncio.wait_for(entered.wait(), 3)
        await planner.tick(False)
        release.set()
        await planner.task
        assert len(client.requests) == 1
    asyncio.run(scenario())


def test_followup_commands_consent_sources_and_counts(store, tmp_path, monkeypatch):
    from agent.cli import connections, followup_preferences as prefs, memory_consolidation_preferences as mem

    models = tmp_path / "models.json"
    profile = {"provider": "openai-compatible", "base_url": "https://one.invalid/v1", "api_key_env": "FOLLOWUP_TEST_KEY"}
    other = {**profile, "base_url": "https://two.invalid/v1"}
    models.write_text(json.dumps({"version": 1, "providers": {"one": profile, "two": other},
                                 "models": {"first": profile, "second": other}}))
    monkeypatch.setenv("AGENT_MODELS_FILE", str(models))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "missing"))
    monkeypatch.setenv("FOLLOWUP_TEST_KEY", "fixture-only")
    monkeypatch.setattr(connections, "is_local_url", lambda _: False)
    def cmd(*args):
        output, error = execute_jobs_command(["followups", *args], home=store.jobs.home)
        assert not error
        return json.loads(output)
    assert cmd("status")["model"]["reason"] == "no_model"
    mem.save_consolidation_model("one::first")
    mem.allow_consolidation_egress(mem.consolidation_model_status("review").destination_id)
    mem.save_memory_consolidation_mode("off")
    assert cmd("status")["following"] and cmd("status")["model"]["ready"]
    client, _, check = prefs.followup_route()
    assert client is not None and check() == ""
    cmd("off")
    assert check() == "mode_off"
    cmd("on")
    cmd("model", "two::second")
    assert check() == "model_changed" and prefs.followup_route()[0] is None
    state = cmd("status")
    cmd("allow", state["model"]["destination_id"])
    client, _, check = prefs.followup_route()
    assert client is not None and check() == ""
    cmd("revoke")
    assert check() == "consent_revoked"
    cmd("model", "default")
    saved = json.loads(mem.consolidation_settings_path().read_text())["memory_consolidation_egress"]
    inherited = cmd("revoke")
    assert inherited["grant_source"] == "consolidation"
    assert inherited["message"] == "当前沿用记忆整理的授权；要停止跟进，请关闭跟进"
    assert json.loads(mem.consolidation_settings_path().read_text())["memory_consolidation_egress"] == saved
    assert cmd("status")["model"]["ready"] and cmd("reasoning", "off")["reasoning"] == "off"
    assert cmd("reasoning", "high")["reasoning"] == "high"
    with store.jobs.transaction() as db:
        import time
        now = time.time()
        ident = store.add_item(db, item_values(now), now)
        store.record_pass(db, started_at=now, finished_at=now, outcome="ok", through=1, added=1)
    assert cmd("list")["open"][0]["id"] == ident
    status = cmd("status")
    assert (status["open"], status["attempts_today"], status["pushes_today"], status["last_pass"]["added"]) == (1,1,0,1)
    cmd("dismiss", ident)
    assert store.item(ident)["closed_reason"] == "dismissed"
    assert execute_jobs_command(["followups", "now"], home=store.jobs.home)[1]


def test_planning_backoff_and_three_failures_survive_backend_restarts(store):
    from agent.runtime.followups.planner import FollowupPlanner

    async def scenario():
        clock = [NOW]
        script = Script("invalid")
        def route():
            return script, "fake", lambda: ""
        store.record_message("personal", "约定", at=NOW-1000)
        async def restart_tick(after):
            clock[0] += after
            planner = FollowupPlanner(store, route=route, clock=lambda: clock[0])
            planner.request_now()
            await planner.tick(False)
            if planner.task:
                await planner.task
        await restart_tick(0)
        await restart_tick(1799)
        assert len(script.requests) == 1
        await restart_tick(1)
        await restart_tick(3600)
        await restart_tick(7200)
        assert len(script.requests) == 3
        store.record_message("weixin", "新的话", at=clock[0])
        await restart_tick(1)
        await restart_tick(1799)
        assert len(script.requests) == 4
        script.result = {}
        await restart_tick(1)
        assert len(script.requests) == 5 and store.cursor() == 2
    asyncio.run(scenario())


def test_character_limit_keeps_whole_messages_and_bounds_copied_evidence(store):
    for i in range(11):
        store.record_message("personal", str(i) * 1200, at=NOW-20+i)
    script = Script({"add": [addition(1)]})
    assert run_plan(store, script)["through"] == 10
    batch = script.requests[0][0]["new_messages"]
    assert [m["id"] for m in batch] == list(range(1, 11))
    assert sum(len(m["text"]) for m in batch) == 12_000
    assert store.list_items(NOW)["open"][0]["evidence"][0]["text"] == "0" * 300
    assert run_plan(store, Script({}))["through"] == 11

def test_one_message_can_support_distinct_commitments_and_repeat_safely(store):
    ref = store.record_message("personal", "今天十点面试，下午三点交论文，四点还有个面试", at=NOW-800)
    interview = addition(ref, what="面试")
    paper = addition(ref, kind="commitment", what="交论文", event_at="2026-12-04 15:00")
    later = addition(ref, what="面试", event_at="2026-12-04 16:00")
    response = run_plan(store, Script({"add": [interview, paper, later, interview]}))
    assert response["rejected"] == {"duplicate": 1}
    assert [(r["what"], r["event_at"]) for r in store.list_items(NOW)["open"]] == [
        ("面试", NOW+2*3600), ("交论文", NOW+7*3600), ("面试", NOW+8*3600)]


@pytest.mark.parametrize(("event_at", "explicit", "expected", "adjustments"), [
    ("2026-12-13 10:00", "", "2026-12-12 10:00", {}),
    ("2026-12-09 10:00", "", "2026-12-08 10:00", {}),
    ("2026-12-13 12:30", "", "2026-12-12 12:30", {}),
    ("2026-12-13 23:30", "", "2026-12-13 08:00", {"quiet_shift": 1}),
    ("2026-12-04 10:00", "", "2026-12-04 08:02", {"late_plan": 1}),
    ("2026-12-13 10:00", "2026-12-13 09:30", "2026-12-13 09:30", {}),
])
def test_rescheduling_inherits_the_lead_time_unless_a_new_plan_is_given(store, event_at, explicit, expected, adjustments):
    ident, new = _planned_event(store)
    change = {"id": ident, "evidence": [new], "event_at": event_at}
    if explicit:
        change["plan"] = {"how": "push", "at": explicit}
    outcome = run_plan(store, Script({"update": [change]}))
    assert outcome["updated"] == 1 and outcome["rejected"] == adjustments
    saved = store_at(store.jobs.home).item(ident)
    assert (saved["event_at"], saved["plan_at"], saved["plan_how"]) == (ts(event_at), ts(expected), "push")


def test_rescheduling_an_all_day_event_keeps_its_same_day_local_reminder(store):
    ident, new = _planned_event(store)
    with store.jobs.transaction() as db:
        store.update_item(db, ident, {"event_at": ts("2026-12-11 00:00"), "all_day": True,
                                      "plan_at": ts("2026-12-11 09:30")}, NOW - 100)
    outcome = run_plan(store, Script({"update": [{"id": ident, "evidence": [new], "event_at": "2026-12-14"}]}))
    assert outcome["updated"] == 1
    saved = store_at(store.jobs.home).item(ident)
    assert saved["all_day"] and saved["plan_at"] == ts("2026-12-14 09:30")
