"""Long checks must not block local reminders or hide missed deliveries."""
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent.runtime.jobs import scheduler
from agent.runtime.jobs.store import BUDGET_NOTICE, JobStore


def test_reminder_is_delivered_while_a_real_check_process_is_waiting(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "home")
    now = time.time()
    check = store.add(name="check", prompt="controlled check", original_request="check",
                      kind="check", model="fixture", workdir=tmp_path, next_at=now - 1,
                      idle_seconds=10, timeout_seconds=15)
    queued_check = store.add(name="queued", prompt="another check", original_request="check",
                             kind="check", model="fixture", workdir=tmp_path, next_at=now - 0.5)
    reminder = store.add(name="notice", prompt="reminder result", original_request="remind",
                         kind="reminder", workdir=tmp_path, next_at=now + 0.4, grace_seconds=1)
    script = """
import json, sys, time
if sys.platform == 'win32' and sys.stdin.buffer.read(1) != b'1': sys.exit(1)
from pathlib import Path
from agent.runtime.jobs.store import JobStore
store = JobStore(Path(sys.argv[1]))
with store.run_lock(sys.argv[2]):
    store.start(sys.argv[2])
    time.sleep(2)
    seen = any(item['job_id'] == sys.argv[3] for item in store.inbox())
    store.finish(sys.argv[2], 'completed', output=json.dumps({'reminder_seen_before_finish': seen}))
"""
    original_popen = subprocess.Popen
    children = []
    def spawn(args, **kwargs):
        identity = args[args.index("--run") + 1]
        child = original_popen([args[0], "-c", script, str(store.home), identity, reminder["id"]], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(scheduler.subprocess, "Popen", spawn)
    result = scheduler.tick(store, max_runs=1)
    assert len(children) == 1 and children[0].poll() is not None
    check_run = store.history(check["id"])[0]
    reminder_run = store.history(reminder["id"])[0]
    assert json.loads(check_run["output"])["reminder_seen_before_finish"] is True
    assert reminder_run["state"] == "completed"
    assert reminder_run["finished_at"] < check_run["finished_at"]
    assert {item["job_id"] for item in result["executed"]} == {check["id"], reminder["id"]}
    assert result["delivered"] == 2
    assert len(store.inbox()) == 2
    assert store.history(queued_check["id"]) == []
    assert store.job(queued_check["id"])["next_at"] == now - 0.5
    store.set_state(queued_check["id"], "paused")
    assert scheduler.tick(store)["delivered"] == 0


def test_missed_reminder_has_visible_outcome_and_one_inbox_receipt(tmp_path):
    store = JobStore(tmp_path / "home")
    job = store.add(name="missed", prompt="reminder", original_request="remind", kind="reminder",
                    workdir=tmp_path, next_at=1000, now=900, grace_seconds=10)
    result = scheduler.tick(store, now=1100)
    assert result["executed"] == []
    assert result["delivered"] == 1
    assert store.job(job["id"])["last_outcome"] == "skipped"
    assert store.jobs()[0]["last_outcome"] == "skipped"
    inbox = store.inbox()
    assert len(inbox) == 1 and inbox[0]["state"] == "skipped" and inbox[0]["skipped_count"] == 1
    assert scheduler.tick(store, now=1101)["delivered"] == 0


def test_latest_outcome_follows_occurrence_order_when_timestamps_tie(tmp_path, monkeypatch):
    from agent.runtime.jobs import store as store_module
    store = JobStore(tmp_path / "home")
    job = store.add(name="repeat", prompt="reminder", original_request="remind", kind="reminder",
                    workdir=tmp_path, next_at=1000, now=900, interval_seconds=60, grace_seconds=10)
    identities = iter(["f" * 32, "0" * 32])
    with monkeypatch.context() as patch:
        patch.setattr(store_module.uuid, "uuid4", lambda: SimpleNamespace(hex=next(identities)))
        run = store.claim_due(now=1061)
    assert run is not None
    assert store.start(run["id"])
    assert store.finish(run["id"], "completed", output="latest slot")
    assert store.job(job["id"])["last_outcome"] == "completed"
    assert store.jobs()[0]["last_outcome"] == "completed"


def _controlled_checks(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "home")
    clock = SimpleNamespace(time=lambda: clock.now, now=1000, strftime=time.strftime, localtime=time.localtime)
    from agent.runtime.jobs import store as store_module

    monkeypatch.setattr(store_module, "time", clock)
    monkeypatch.setattr(scheduler, "time", clock)
    monkeypatch.setattr(scheduler, "budget_exceeded", lambda: False)
    ran = []

    def execute(db, run, *, service_reminders):
        with db.run_lock(run["id"]):
            assert db.start(run["id"])
            ran.append(run["job_id"])
            if len(ran) == 1:
                clock.now += 360
            assert db.finish(run["id"], "completed", output=run["spec"]["name"])

    monkeypatch.setattr(scheduler, "execute", execute)
    return store, ran


def _check(store, when):
    return store.add(name=f"check {when}", prompt="check", original_request="check", workdir=store.home,
                     next_at=when, now=500)["id"]


def test_slow_check_does_not_expire_an_on_time_check_in_the_same_tick(tmp_path, monkeypatch):
    store, ran = _controlled_checks(tmp_path, monkeypatch)
    stale, slow, other = [_check(store, t) for t in (699, 999, 1000)]
    execute = scheduler.execute

    def competing_tick(db, run, **kwargs):
        if not ran:
            code = """
import sys
from pathlib import Path
from agent.runtime.jobs import scheduler
from agent.runtime.jobs.store import JobStore
scheduler.execute = lambda *args, **kwargs: sys.exit(2)
assert scheduler.tick(JobStore(Path(sys.argv[1])), now=1301)["scheduler"] == "busy"
"""
            subprocess.run([sys.executable, "-c", code, str(store.home)], check=True, timeout=20)
        execute(db, run, **kwargs)

    monkeypatch.setattr(scheduler, "execute", competing_tick)
    result = scheduler.tick(store)
    assert ran == [slow, other]
    assert result["delivered"] == 3
    [run] = store.history(other)
    assert (run["state"], run["scheduled_at"], run["created_at"]) == ("completed", 1000, 1360)
    assert store.history(stale)[0]["state"] == "skipped"
    assert not scheduler.tick(JobStore(store.home))["executed"]


def test_waiting_check_survives_tick_limit_and_restart_and_respects_revocation(tmp_path, monkeypatch):
    store, ran = _controlled_checks(tmp_path, monkeypatch)
    slow, other, pause, remove, move = [_check(store, t) for t in range(996, 1001)]
    scheduler.tick(store, max_runs=1)
    assert ran == [slow]
    assert store.history(other) == [] and store.job(other)["state"] == "enabled"
    reopened = JobStore(store.home)
    reopened.set_state(pause, "paused")
    reopened.set_state(remove, "removed")
    reopened.update(move, at=1001, request="change time")
    scheduler.tick(reopened)
    assert ran == [slow, other]
    assert reopened.history(pause) == reopened.history(remove) == []
    assert reopened.history(move)[0]["state"] == "skipped"
    reopened.set_state(pause, "enabled")
    assert not scheduler.tick(JobStore(store.home))["executed"]
    assert reopened.history(pause)[0]["state"] == "skipped"
    assert [r["state"] for r in reopened.history(other)] == ["completed"]


def test_crash_after_claim_does_not_replay_or_discard_the_waiting_check(tmp_path, monkeypatch):
    store, ran = _controlled_checks(tmp_path, monkeypatch)
    first, second = [_check(store, t) for t in (999, 1000)]
    with monkeypatch.context() as patch:
        def fail(db, run, **kwargs):
            assert db.start(run["id"])
            raise RuntimeError("simulated scheduler crash")

        patch.setattr(scheduler, "execute", fail)
        with pytest.raises(RuntimeError, match="simulated"):
            scheduler.tick(store)
    result = scheduler.tick(JobStore(store.home), now=1360)
    assert result["recovered_unknown"] == 1
    assert ran == [second]
    assert [r["state"] for r in store.history(first)] == ["unknown"]
    assert not scheduler.tick(JobStore(store.home), now=1800)["executed"]


def test_waiting_checks_still_obey_current_budget_after_v16_upgrade(tmp_path, monkeypatch):
    store, ran = _controlled_checks(tmp_path, monkeypatch)
    slow, other = [_check(store, t) for t in (999, 1000)]
    with store.transaction() as db:
        db.execute("DROP TABLE IF EXISTS waiting_checks")
        db.execute("PRAGMA user_version=16")
    scheduler.tick(JobStore(store.home), max_runs=1)
    monkeypatch.setattr(scheduler, "budget_exceeded", lambda: True)
    scheduler.tick(JobStore(store.home))
    assert ran == [slow]
    [skipped] = store.history(other)
    assert (skipped["state"], skipped["detail"]) == ("skipped", BUDGET_NOTICE)
    assert [entry["job_id"] for entry in store.inbox()] == [slow]
