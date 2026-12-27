"""Scheduled-job results pushed to the desktop and WeChat: once each, in quiet hours or not, and given up in time."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.jobs.calendar import quiet_hours, quiet_until, set_quiet_hours
from agent.runtime.jobs.delivery import INBOX_NOTE, MAX_AGE, RETRY_SECONDS, TEXT_LIMIT, JobDelivery, push_message
from agent.runtime.jobs.store import ACTIVE_MARKER, INACTIVE_SECONDS, NO_UPDATE, JobStore, note_interaction
from agent.runtime.jobs.thread import thread_recorder, thread_text

SINGAPORE = ZoneInfo("Asia/Singapore")


def at(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=SINGAPORE).timestamp()


# These jobs push to both targets unless a test says otherwise; a new job's own default is the desktop only.
BOTH = ["desktop", "weixin"]


def reminder(store: JobStore, tmp_path: Path, *, next_at: float, **kwargs) -> dict:
    kwargs.setdefault("targets", BOTH)
    return store.add(name="喝水", prompt="该喝水了", original_request="每天提醒我喝水", kind="reminder",
                     workdir=tmp_path, next_at=next_at, now=next_at - 60, **kwargs)


def check(store: JobStore, tmp_path: Path, *, next_at: float, **kwargs) -> dict:
    kwargs.setdefault("targets", BOTH)
    return store.add(name="Rust 早报", prompt="看看 Rust 新闻", original_request="每天告诉我 Rust 新闻",
                     workdir=tmp_path, next_at=next_at, model="fixture", now=next_at - 60, **kwargs)


def finish(store: JobStore, now: float, state: str = "completed", output: str = "", **kwargs) -> dict:
    run = store.claim_due(now=now)
    assert run is not None
    store.finish(run["id"], state, output=output, **kwargs)
    store.deliver_pending(now=now)
    return run


class Recorder:
    def __init__(self, failures: int = 0):
        self.desktop: list[dict] = []
        self.weixin: list[str] = []
        self.thread: list[str] = []
        self.thread_busy = False
        self.failures = failures

    async def record(self, push: dict, title: str, body: str) -> bool:
        if self.thread_busy:
            return False
        self.thread.append(thread_text(title, body))
        return True

    def notify(self, event: dict) -> None:
        self.desktop.append(event)

    async def send(self, text: str, _store, _id) -> None:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("WeChat is not online")
        self.weixin.append(text)


def deliver(store: JobStore, recorder: Recorder, now: float, *, weixin: bool = True, thread: bool = True) -> int:
    delivery = JobDelivery(store, desktop=recorder.notify, weixin=recorder.send if weixin else None,
                           thread=recorder.record if thread else None)
    return asyncio.run(delivery.deliver_due(now=now))


@pytest.fixture(autouse=True)
def singapore(monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")


def test_results_are_pushed_once_to_each_target_and_kept_in_the_inbox(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T15:00")
    job = check(store, tmp_path, next_at=now)
    run = finish(store, now, output="Rust 1.92 发布了")
    recorder = Recorder()
    assert deliver(store, recorder, now) == 3
    assert recorder.weixin == ["【定时任务：Rust 早报】\nRust 1.92 发布了"] == recorder.thread
    assert recorder.desktop == [{"type": "job_notification", "title": "定时任务：Rust 早报", "body": "Rust 1.92 发布了",
                                 "job_id": job["id"], "run_id": run["id"]}]
    assert {push["target"]: push["state"] for push in store.pushes(run["id"])} == {
        "desktop": "sent", "weixin": "sent", "thread": "sent"}
    assert deliver(store, recorder, now + 60) == 0
    assert len(recorder.weixin) == 1 and store.inbox()[0]["id"] == run["id"]


@pytest.mark.parametrize(("late", "duration"), [(360, "6 分钟"), (7200, "2 小时"), (3 * 86400, "3 天")])
def test_overdue_reminder_message_uses_the_local_scheduled_time(late, duration):
    scheduled = at("2026-12-24T09:00")
    push = {"spec": {"kind": "reminder", "name": "喝水"}, "run_state": "completed", "output": "该喝水了",
            "detail": "", "scheduled_at": scheduled, "created_at": scheduled + late}
    assert push_message(push) == ("提醒：喝水", f"（原定 12-24 09:00，晚了 {duration}）\n该喝水了")


@pytest.mark.parametrize("source", ["one-minute", "manual", "mail"])
def test_overdue_notice_is_absent_for_small_delay_manual_and_mail(tmp_path, source):
    store = JobStore(tmp_path / "home")
    scheduled = at("2026-12-24T09:00")
    now = scheduled + (60 if source == "one-minute" else 7200)
    if source == "mail":
        job = store.add(name="来信", prompt="来了", original_request="提醒我", workdir=tmp_path,
                        kind="reminder", trigger={"type": "mail"}, now=scheduled)
        assert store.fire(job["id"], [{"type": "mail", "subject": "hello"}], "1", now=scheduled) == 1
    else:
        job = reminder(store, tmp_path, next_at=scheduled)
        if source == "manual":
            store.request_run(job["id"], now=now)
    finish(store, now, output="提醒正文")
    pushes = store.due_pushes(now=now)
    assert pushes and all(push_message(push)[1] == "提醒正文" for push in pushes)


@pytest.mark.parametrize("target", ["weixin", "desktop"])
def test_overdue_reminder_keeps_its_notice_after_truncation(tmp_path, target):
    store = JobStore(tmp_path / "home")
    scheduled = at("2026-12-24T09:00")
    now = scheduled + 7200
    reminder(store, tmp_path, next_at=scheduled, grace_seconds=14400, targets=[target])
    finish(store, now, output="水" * 9000)
    recorder = Recorder()
    assert deliver(store, recorder, now) == 2
    expected = "（原定 12-24 09:00，晚了 2 小时）\n" + "水" * 9000
    if target == "weixin":
        [text] = recorder.weixin
        title, body = text.split("\n", 1)
        assert title == "【提醒：喝水】"
        assert body == expected[:TEXT_LIMIT] + INBOX_NOTE
    else:
        [notification] = recorder.desktop
        assert notification["body"] == expected[:300]


def test_wechat_gets_a_long_result_whole_and_the_desktop_its_start(tmp_path):
    from agent.channels.weixin import plain_text, split_reply

    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T20:00")
    check(store, tmp_path, next_at=now)
    report = "\n\n".join(f"{index}. 第 {index} 条新闻：" + "内容" * 120 for index in range(1, 9))
    finish(store, now, output=report)
    recorder = Recorder()
    assert deliver(store, recorder, now) == 3
    assert recorder.weixin == [f"【定时任务：Rust 早报】\n{report}"] and INBOX_NOTE not in recorder.weixin[0]
    assert len(recorder.desktop[0]["body"]) == 300
    # The channel sends it as few messages as fit (not chat bubbles), none over its limit, nothing left out.
    pieces = split_reply(plain_text(recorder.weixin[0]), 1800)
    assert len(pieces) == 2 and all(len(piece) <= 1800 for piece in pieces)
    assert "".join("".join(pieces).split()) == "".join(recorder.weixin[0].split())


def test_quiet_results_and_missed_slots_are_not_pushed_and_an_unpushed_job_reaches_only_the_thread(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T15:00")
    check(store, tmp_path, next_at=now, notify="on_change")
    quiet = finish(store, now, output=NO_UPDATE, quiet=True)
    inbox_only = reminder(store, tmp_path, next_at=now + 600, targets=[])
    finish(store, now + 600, output="该喝水了")
    repeating = reminder(store, tmp_path, next_at=now, interval_seconds=60, grace_seconds=10)
    store.claim_due(now=now + 3600)
    store.deliver_pending(now=now + 3600)
    missed = next(row for row in store.history(repeating["id"]) if row["state"] == "skipped")
    assert missed["skipped_count"] > 0
    for run_id in (quiet["id"], missed["id"]):
        assert store.pushes(run_id) == []
    [unpushed] = store.history(inbox_only["id"])
    assert [push["target"] for push in store.pushes(unpushed["id"])] == ["thread"]
    assert len(store.inbox()) >= 3


def test_check_results_wait_out_quiet_hours_but_a_timed_reminder_does_not(tmp_path):
    store = JobStore(tmp_path / "home")
    night = at("2026-10-26T23:30")
    check(store, tmp_path, next_at=night)
    result = finish(store, night, output="夜里有新讨论")
    reminder(store, tmp_path, next_at=night + 60)
    finish(store, night + 60, output="该睡觉了")
    recorder = Recorder()
    deliver(store, recorder, night + 60)
    assert recorder.weixin == ["【提醒：喝水】\n该睡觉了"]
    # The thread rings nothing, so it keeps the night's result at once.
    assert recorder.thread == ["【定时任务：Rust 早报】\n夜里有新讨论", "【提醒：喝水】\n该睡觉了"]
    held = {push["target"]: push for push in store.pushes(result["id"])}
    assert held["weixin"]["state"] == "pending" and held["weixin"]["next_try"] == at("2026-10-27T08:00")
    assert held["weixin"]["attempts"] == 0
    deliver(store, recorder, at("2026-10-27T07:59"))
    assert len(recorder.weixin) == 1
    deliver(store, recorder, at("2026-10-27T08:00"))
    assert recorder.weixin[-1] == "【定时任务：Rust 早报】\n夜里有新讨论"
    set_quiet_hours(store.home, None)
    assert quiet_hours(store.home) is None and quiet_until(None, night) is None


@pytest.mark.parametrize("fold", [0, 1])
def test_repeated_hour_defers_checks_until_the_next_end_without_blocking_reminders(tmp_path, monkeypatch, fold):
    tz = "America/New_York"
    monkeypatch.setenv("AGENT_TIMEZONE", tz)
    local = datetime(2026, 11, 1, 1, 15, tzinfo=ZoneInfo(tz), fold=fold)
    now, end = local.timestamp(), local.replace(minute=30).timestamp()
    store = JobStore(tmp_path / "home")
    set_quiet_hours(store.home, {"start": "23:00", "end": "01:30"})
    check(store, tmp_path, next_at=now)
    report = finish(store, now, output="report")
    recorder = Recorder()
    deliver(store, recorder, now)
    pushes = {push["target"]: push for push in store.pushes(report["id"])}
    assert pushes["desktop"]["next_try"] == pushes["weixin"]["next_try"] == end
    assert not store.due_pushes(now=now + 1)
    reminder(store, tmp_path, next_at=now + 60)
    timed = finish(store, now + 60, output="now")
    deliver(store, recorder, now + 60)
    assert [event["run_id"] for event in recorder.desktop] == [timed["id"]]
    deliver(store, recorder, end)
    assert [event["run_id"] for event in recorder.desktop] == [timed["id"], report["id"]]


def test_quiet_hours_are_read_from_the_home_and_validated(tmp_path):
    home = tmp_path / "home"
    assert quiet_hours(home) == {"start": "23:00", "end": "08:00"}
    assert set_quiet_hours(home, {"start": "0:30", "end": "7:00"}) == {"start": "00:30", "end": "07:00"}
    assert quiet_until(quiet_hours(home), at("2026-10-26T06:00")) == at("2026-10-26T07:00")
    assert quiet_until(quiet_hours(home), at("2026-10-26T07:00")) is None
    with pytest.raises(ValueError):
        set_quiet_hours(home, {"start": "25:00", "end": "07:00"})
    output, error = execute_jobs_command(["quiet", "off"], home=home, workdir=tmp_path)
    assert error == "" and json.loads(output) == {"quiet_hours": None}
    output, error = execute_jobs_command(["quiet", "22:00", "07:30"], home=home, workdir=tmp_path)
    assert json.loads(output) == {"quiet_hours": {"start": "22:00", "end": "07:30"}}
    assert execute_jobs_command(["quiet", "22:00"], home=home, workdir=tmp_path)[1]


def test_failed_pushes_are_retried_with_growing_pauses_then_given_up(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T15:00")
    reminder(store, tmp_path, next_at=now, targets=["weixin"])
    run = finish(store, now, output="该喝水了")
    recorder = Recorder(failures=len(RETRY_SECONDS) + 1)
    clock = now
    def weixin_push() -> dict:
        return {push["target"]: push for push in store.pushes(run["id"])}["weixin"]

    for pause in RETRY_SECONDS:
        deliver(store, recorder, clock)
        push = weixin_push()
        assert push["state"] == "pending" and push["next_try"] == clock + pause
        clock += pause
    deliver(store, recorder, clock)
    push = weixin_push()
    assert push["state"] == "failed" and "not online" in push["detail"] and recorder.weixin == []


def test_a_missing_channel_fails_at_once_and_an_old_result_is_not_sent(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T15:00")
    reminder(store, tmp_path, next_at=now)
    run = finish(store, now, output="该喝水了")
    recorder = Recorder()
    deliver(store, recorder, now, weixin=False)
    pushes = {push["target"]: push for push in store.pushes(run["id"])}
    assert pushes["weixin"]["state"] == "failed" and pushes["weixin"]["attempts"] == 1
    assert pushes["desktop"]["state"] == "sent"
    later = reminder(store, tmp_path, next_at=now + 60)
    stale = finish(store, now + 60, output="早就过时了")
    deliver(store, recorder, now + 60 + MAX_AGE + 1)
    # An old result is no news to push, but the thread still keeps it.
    assert {push["target"]: push["state"] for push in store.pushes(stale["id"])} == {
        "desktop": "failed", "weixin": "failed", "thread": "sent"}
    assert all("过时" not in text for text in recorder.weixin) and later["id"]


def test_messages_name_the_job_and_explain_pauses_and_failures(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T15:00")
    job = check(store, tmp_path, next_at=now, interval_seconds=3600)
    for index in range(3):
        finish(store, now + index * 3600, "failed", detail="provider_error")
    pushes = store.due_pushes(now=now + 3 * 3600)
    titles = [push_message(push) for push in pushes if push["target"] == "weixin"]
    assert titles[0] == ("定时任务没能完成：Rust 早报", "这次没能完成：provider_error")
    assert titles[-1] == ("定时任务已暂停：Rust 早报", "连续 3 次没能完成，我先暂停了。最近一次的情况：provider_error")
    store.set_state(job["id"], "enabled", now=now + 4 * 3600)
    note_interaction(store.home, now=now)
    store.claim_due(now=now + INACTIVE_SECONDS + 5 * 3600, last_interaction=now)
    store.deliver_pending(now=now + INACTIVE_SECONDS + 5 * 3600)
    notice = [push for push in store.due_pushes(now=now + INACTIVE_SECONDS + 5 * 3600)
              if push["run_state"] == "skipped" and push["target"] == "weixin"]
    assert push_message(notice[0]) == ("定时任务已暂停：Rust 早报", "你已经 7 天没找我了，我先把它暂停了。要继续就跟我说一声。")
    long = {"spec": {"name": "x", "kind": "check"}, "run_state": "completed", "output": "字" * (TEXT_LIMIT + 50),
            "detail": "", "job_state": "enabled", "paused_reason": ""}
    assert push_message(long)[1].endswith(INBOX_NOTE)
    # A full news report fits whole.
    report = {**long, "output": "\n\n".join(f"{index}. " + "新闻" * 150 for index in range(10))}
    assert push_message(report)[1] == report["output"] and len(report["output"]) > 2000
    # Out of rounds, the check still answered from what it found: that answer is sent, marked as maybe incomplete.
    used_up = {**long, "output": "三条已核实的新闻", "detail": "iteration_budget"}
    assert push_message(used_up) == ("定时任务：x（轮数用完，可能不全）", "三条已核实的新闻")
    repeated = {**used_up, "detail": "repeated_tool_call"}
    assert push_message(repeated) == ("定时任务：x（提前收尾，可能不全）", "三条已核实的新闻")


def test_the_active_marker_follows_jobs_and_pending_pushes(tmp_path):
    store = JobStore(tmp_path / "home")
    marker = store.root / ACTIVE_MARKER
    assert not marker.exists()
    now = at("2026-10-26T15:00")
    job = reminder(store, tmp_path, next_at=now)
    assert marker.exists()
    finish(store, now, output="该喝水了")
    # The one-shot is done, but its pushes still need a host.
    assert store.job(job["id"])["state"] == "completed" and marker.exists()
    deliver(store, Recorder(), now)
    assert not marker.exists()
    paused = reminder(store, tmp_path, next_at=now + 3600, interval_seconds=3600)
    store.set_state(paused["id"], "paused")
    assert not marker.exists()
    store.request_run(paused["id"])
    assert marker.exists()


def test_cli_and_tool_choose_where_results_go(tmp_path):
    output, error = execute_jobs_command(["add", "x", "--after", "60", "--reminder", "--prompt", "x", "--targets", "weixin"],
                                         home=tmp_path / "home", workdir=tmp_path)
    assert error == "" and json.loads(output)["spec"]["targets"] == ["weixin"]
    assert execute_jobs_command(["add", "y", "--after", "60", "--reminder", "--prompt", "y", "--targets", "email"],
                                home=tmp_path / "home", workdir=tmp_path)[1]


def test_a_new_job_pushes_to_the_desktop_and_every_result_waits_for_a_busy_thread(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T15:00")
    job = store.add(name="喝水", prompt="该喝水了", original_request="提醒我喝水", kind="reminder", workdir=tmp_path,
                    next_at=now, now=now - 60)
    assert job["spec"]["targets"] == ["desktop"]
    run = finish(store, now, output="该喝水了")
    recorder = Recorder()
    recorder.thread_busy = True
    assert deliver(store, recorder, now) == 1
    # A turn in progress is waited out without spending a try.
    thread = {push["target"]: push for push in store.pushes(run["id"])}["thread"]
    assert (thread["state"], thread["attempts"], thread["next_try"]) == ("pending", 0, now + 30)
    recorder.thread_busy = False
    assert deliver(store, recorder, now + 30) == 1 and recorder.thread == ["【提醒：喝水】\n该喝水了"]
    # Where no personal thread runs (`astra jobs serve`), the result stays in the inbox.
    reminder(store, tmp_path, next_at=now + 86400)
    later = finish(store, now + 86400, output="该喝水了")
    deliver(store, Recorder(), now + 86400, thread=False)
    thread = {push["target"]: push for push in store.pushes(later["id"])}["thread"]
    assert (thread["state"], thread["detail"]) == ("failed", "no personal thread here")


def test_a_result_joins_the_thread_as_astras_own_words_between_turns():
    class Context:
        def __init__(self):
            self.messages: list[dict] = []
            self.saved = 0

        def add_assistant_raw(self, message: dict) -> None:
            self.messages.append(message)

        async def save_async(self) -> None:
            self.saved += 1

    class Agent:
        context = Context()

    async def scenario() -> tuple[bool, bool, list[dict]]:
        lock, sent = asyncio.Lock(), []
        record = thread_recorder(Agent, lock, sent.append)
        push = {"job_id": "j1", "run_id": "r1", "run_state": "completed"}
        async with lock:
            busy = await record(push, "定时任务：AI 晚报", "三条新闻")
        return busy, await record(push, "定时任务：AI 晚报", "三条新闻"), sent

    busy, recorded, sent = asyncio.run(scenario())
    assert (busy, recorded) == (False, True)
    # The saved message names its run, so the card can still open what the run did after a restart.
    assert Agent.context.messages == [{"role": "assistant", "content": "【定时任务：AI 晚报】\n三条新闻", "provenance": "job:r1"}]
    assert Agent.context.saved == 1
    assert sent == [{"type": "job_result", "title": "定时任务：AI 晚报", "text": "三条新闻", "job_id": "j1",
                     "run_id": "r1", "state": "completed"}]


@pytest.mark.parametrize("fault", ["none", "write_failed", "after_save", "lost_ack"])
def test_ordinary_thread_delivery_has_one_saved_copy(tmp_path, fault, monkeypatch):
    from types import SimpleNamespace
    from agent.runtime.context import AgentContext
    from agent.runtime.session_store import SessionStore

    folder = tmp_path / "state"
    store, now = JobStore(folder), at("2026-10-01 10:00")
    check(store, tmp_path, next_at=now, targets=[])
    run = finish(store, now, output="Synthetic weekly report")
    path = tmp_path / "personal.json"

    def context():
        c = AgentContext(system_prompt="fixture", max_messages=30, max_prompt_tokens=5000)
        c.set_session(str(path))
        if SessionStore(path).exists:
            assert c.load()
        return c

    agent = SimpleNamespace(context=context())
    events = []

    def notify(event):
        if fault == "after_save" and not events:
            events.append("output unavailable")
            raise OSError("fixture event failure")
        events.append(event["type"])

    async def pump():
        delivery = JobDelivery(store, desktop=None, weixin=None, thread=thread_recorder(agent, asyncio.Lock(), notify))
        if fault == "lost_ack":
            def unavailable(*args, **kwargs):
                raise OSError("fixture receipt failure")

            with monkeypatch.context() as m:
                m.setattr(store, "mark_push", unavailable)
                with pytest.raises(OSError):
                    await delivery.deliver_due(now=now)
            agent.context = context()
        elif fault == "write_failed":
            with monkeypatch.context() as m:

                async def disk_error(**kwargs):
                    raise OSError("fixture session failure")

                m.setattr(agent.context, "save_async", disk_error)
                assert await delivery.deliver_due(now=now) == 0
                assert not agent.context.messages
        else:
            await delivery.deliver_due(now=now)
        await delivery.deliver_due(now=now + RETRY_SECONDS[0] + 2)

    asyncio.run(pump())
    messages = SessionStore(path).load(readonly=True)["messages"]
    copies = [m for m in messages if m.get("provenance") == "job:" + run["id"]]
    assert len(store.inbox()) == 1 and store.pushes(run["id"])[0]["state"] == "sent"
    assert len(copies) == 1, (len(copies), events)


@pytest.mark.parametrize("case", ["restart", "offline", "retry", "upgrade", "stale", "no_quiet"])
def test_long_quiet_hours_start_the_result_expiry_clock_at_release(tmp_path, case):
    store = JobStore(tmp_path / "home")
    start, end = at("2026-10-26T18:00"), at("2026-10-27T08:00")
    set_quiet_hours(store.home, None if case == "no_quiet" else {"start": "18:00", "end": "08:00"})
    check(store, tmp_path, next_at=start)
    run = finish(store, start, output="news")
    recorder = Recorder(failures=int(case == "retry"))
    if case not in {"offline", "no_quiet"}:
        deliver(store, recorder, start)
        assert not recorder.weixin and not recorder.desktop and len(recorder.thread) == 1
        held = [p for p in store.pushes(run["id"]) if p["target"] != "thread"]
        assert len(held) == 2 and all(p["next_try"] == end and not p["attempts"] for p in held)
    if case == "upgrade":
        # Reconstruct a v17 queue, where only the pending reason and retry time survived.
        with store.transaction() as db:
            if "quiet_end" in {row["name"] for row in db.execute("PRAGMA table_info(pushes)")}:
                db.execute("ALTER TABLE pushes DROP COLUMN quiet_end")
            db.execute("PRAGMA user_version=17")
    if case in {"retry", "upgrade"}:
        set_quiet_hours(store.home, None)
    first = end + MAX_AGE + 1 if case == "stale" else end
    deliver(JobStore(store.home), recorder, first)
    if case == "retry":
        assert not recorder.weixin and len(recorder.desktop) == 1
    deliver(JobStore(store.home), recorder, first + RETRY_SECONDS[0])
    assert len(recorder.thread) == 1
    if case in {"stale", "no_quiet"}:
        assert not recorder.desktop and not recorder.weixin
        assert {p["detail"] for p in store.pushes(run["id"]) if p["target"] != "thread"} == {"expired"}
    else:
        assert len(recorder.weixin) == len(recorder.desktop) == 1
        assert all(p["state"] == "sent" for p in store.pushes(run["id"]))


@pytest.mark.parametrize("case", [
    "cross_start", "late_queue", "offline_retry", "turned_off", "turned_on", "timed", "next_night", "upgrade_sleep",
])
def test_expiry_respects_when_the_result_actually_entered_quiet_hours(tmp_path, case):
    store = JobStore(tmp_path / "home")
    night, morning = at("2026-10-26T18:00"), at("2026-10-27T08:00")
    window = {"start": "18:00", "end": "08:00"}
    set_quiet_hours(store.home, None if case == "turned_on" else window)
    started = night - 60 if case in {"cross_start", "late_queue", "upgrade_sleep"} else night
    (reminder if case == "timed" else check)(store, tmp_path, next_at=started)
    run = store.claim_due(now=started)
    assert run and store.finish(run["id"], "completed", output="news", now=night + 60)
    store.deliver_pending(now=morning if case == "late_queue" else night + 60)
    if case == "upgrade_sleep":
        # v17 recorded no deferral reason while the host was asleep.
        with store.transaction() as db:
            db.execute("ALTER TABLE pushes DROP COLUMN quiet_end")
            db.execute("PRAGMA user_version=17")
    if case in {"turned_off", "turned_on"}:
        set_quiet_hours(store.home, window if case == "turned_on" else None)
    recorder = Recorder(failures=int(case == "offline_retry"))
    if case == "next_night":
        # Missing the whole first morning must not buy another day of retries.
        deliver(store, recorder, morning + 10 * 3600)
        morning += 24 * 3600
    deliver(JobStore(store.home), recorder, morning)
    if case == "offline_retry":
        assert len(recorder.desktop) == 1 and not recorder.weixin
        set_quiet_hours(store.home, None)
    deliver(JobStore(store.home), recorder, morning + RETRY_SECONDS[0])
    assert len(recorder.thread) == 1
    count = 0 if case in {"turned_on", "timed", "next_night"} else 1
    assert len(recorder.desktop) == len(recorder.weixin) == count
    if not count:
        assert {p["detail"] for p in store.pushes(run["id"]) if p["target"] != "thread"} == {"expired"}


def test_one_invalid_legacy_timestamp_cannot_block_other_deliveries_on_upgrade(tmp_path):
    store = JobStore(tmp_path / "home")
    now = at("2026-10-26T18:00")
    check(store, tmp_path, next_at=now)
    broken = finish(store, now, output="bad time")
    reminder(store, tmp_path, next_at=now + 60)
    ready = finish(store, now + 60, output="on time")
    with store.transaction() as db:
        db.execute("ALTER TABLE pushes DROP COLUMN quiet_end")
        db.execute("UPDATE runs SET finished_at=NULL WHERE id=?", (broken["id"],))
        db.execute("UPDATE pushes SET next_try=? WHERE run_id=?", (1e300, broken["id"]))
        db.execute("PRAGMA user_version=17")
    recorder = Recorder()
    deliver(JobStore(store.home), recorder, now + 60)
    assert [item["run_id"] for item in recorder.desktop] == [ready["id"]]
