"""Internal follow-up workspaces, per-item rollback, and research check rescheduling."""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent.runtime.followups.store import FollowupStore
from agent.runtime.followups.view import item_view
from agent.runtime.jobs.calendar import set_quiet_hours
from test_followup_delivery import NOW, deliver, fire, seed
from test_followup_planner import ts
from test_followup_research_delivery import claim_check, research_item
from test_followup_storage import DAY, store_at
from test_persistent_jobs_worker import environment, provider  # noqa: F401


@pytest.fixture
def store(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    settings = home / "settings.json"
    settings.write_text('{"selected_model":"fixture"}')
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    return store_at(home)


def run_worker(env, store, run, *, leave_file=False):
    # The marker is written by the worker process in its actual cwd after its scripted model reply.
    script = ("import sys\nfrom pathlib import Path\nfrom agent.cli.jobs_worker import main\n"
              "status = main(sys.argv[1:])\n")
    if leave_file:
        script += ("locks = Path.cwd() / '.astra' / 'turn-changes' / '.locks'\n"
                   "locks.mkdir(parents=True, exist_ok=True)\n(locks / 'marker').write_text('turn change')\n")
    result = subprocess.run([sys.executable, "-c", script + "sys.exit(status)\n",
                             "--home", str(store.jobs.home), "--run", run["id"]],
                            cwd=Path(run["spec"]["workdir"]), env=env, text=True, capture_output=True, timeout=40)
    assert result.returncode == 0, result.stderr
    return store.jobs.run(run["id"])


def test_two_research_workers_leave_files_then_a_reminder_still_pushes(store, provider):  # noqa: F811
    env = environment(store.jobs.home, provider)
    set_quiet_hours(store.jobs.home, None)
    ident = research_item(store)
    provider.reply = 'NO_UPDATE\nMETA: {"answered":false}'
    first = claim_check(store, ident)
    first_dir = Path(first["spec"]["workdir"])
    run_worker(env, store, first, leave_file=True)
    assert (first_dir / ".astra/turn-changes/.locks/marker").is_file()
    fire(store)
    removed_first = not first_dir.exists()
    second_at = store.item(ident)["plan_at"]
    second = claim_check(store, ident, second_at)
    second_dir = Path(second["spec"]["workdir"])
    assert second_dir.is_dir() and not list(second_dir.iterdir())
    if os.name == "posix":
        assert second_dir.stat().st_mode & 0o777 == 0o700
    run_worker(env, store, second, leave_file=True)
    fire(store, second_at)
    assert removed_first and not second_dir.exists() and second_dir != first_dir
    root = store.jobs.root / "followup-work"
    assert [first_dir, second_dir] == [root / r["job_id"] for r in (first, second)]

    legacy = store.jobs.root / "followup-empty"
    legacy.mkdir(exist_ok=True)
    sentinel = legacy / "existing"
    sentinel.write_text("keep")
    later = second_at + 60
    reminder = seed(store, now=later)
    fire(store, later)
    run = store.jobs.claim_due(now=later)
    assert run["job_id"] == store.item(reminder)["job_id"]
    folder = Path(run["spec"]["workdir"])
    assert folder == root / run["job_id"] and not list(folder.iterdir())
    provider.reply = "今天记得复诊。"
    run_worker(env, store, run)
    store.jobs.deliver_pending(now=later)
    fire(store, later)
    assert deliver(store, later)[0] == ["【跟进：复诊】\n今天记得复诊。"]
    assert not folder.exists() and sentinel.read_text() == "keep"


def make_item(store, research, at, end):
    if research:
        return research_item(store, start=at, end=end)
    return seed(store, now=at, event_at=end)


@pytest.mark.parametrize("research", [False, True], ids=["reminder", "research"])
@pytest.mark.parametrize("phase", ["create", "expire", "settle"])
def test_one_failure_rolls_back_only_its_item(store, monkeypatch, caplog, research, phase):
    private = "PRIVATE-followup-exception-183"
    previous = NOW - 60
    settled = make_item(store, research, previous, NOW + 7*DAY)
    bad = make_item(store, research, previous, NOW + 7*DAY) if phase == "settle" else ""
    fire(store, previous)
    for _ in range(2 if bad else 1):
        run = store.jobs.claim_due(now=previous)
        assert run and store.jobs.finish(run["id"], "completed", output="result", quiet=research, now=NOW-1)
    expired = make_item(store, research, previous, NOW-1)
    if phase == "expire":
        bad = make_item(store, research, previous, NOW-1)
    elif phase == "create":
        bad = make_item(store, research, NOW-1, NOW+DAY)
    fresh = make_item(store, research, NOW, NOW+DAY)
    before = store.item(bad)
    if phase == "create":
        name = "add_followup_check" if research else "add_followup"
        add = getattr(store.jobs, name)
        def fail_add(db, row, now, **kwargs):
            job = add(db, row, now, **kwargs)
            if row["id"] == bad:
                raise RuntimeError(private)
            return job
        monkeypatch.setattr(store.jobs, name, fail_add)
    else:
        update = FollowupStore.update_item
        def fail_update(self, db, ident, values, now, **kwargs):
            changed = update(self, db, ident, values, now, **kwargs)
            if ident == bad:
                raise RuntimeError(private)
            return changed
        monkeypatch.setattr(FollowupStore, "update_item", fail_update)
    with caplog.at_level(logging.WARNING):
        fire(store)
    assert store.item(bad) == before
    # A question nobody could look into is not reported as "no news".
    assert store.item(expired)["closed_reason"] == ("unchecked" if research else "expired")
    assert store.item(settled)["state"] == ("open" if research else "mentioned")
    assert store.item(fresh)["state"] == "firing"
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0].getMessage()
    assert private not in caplog.text and not warnings[0].exc_info
    with store.jobs.connect() as db:
        jobs = db.execute("SELECT id FROM jobs WHERE json_extract(spec,'$.followup_id')=?", (bad,)).fetchall()
        history = db.execute("SELECT event FROM followup_events WHERE item_id=? ORDER BY id", (bad,)).fetchall()
    assert [row[0] for row in jobs] == ([before["job_id"]] if phase == "settle" else [])
    assert [row[0] for row in history] == (["added", "check_started" if research else "fired"]
                                            if phase == "settle" else ["added"])
    alive = {store.item(fresh)["job_id"]}
    if phase == "settle":
        alive.add(before["job_id"])
    assert {p.name for p in (store.jobs.root / "followup-work").iterdir()} == alive


def test_moved_anchor_fires_at_the_official_first_slot_and_stops_after_four(store):
    identity = research_item(store)
    times = [NOW, ts("2026-12-07 07:30"), ts("2026-12-08 07:30"), ts("2026-12-10 07:30")]
    for index, at in enumerate(times, 1):
        row = store.item(identity)
        assert (row["state"], row["plan_at"], row["checks_done"]) == ("open", at, index-1)
        run = claim_check(store, identity, at)
        moved = {1: "2026-12-07 03:00", 4: "2026-12-12 10:00"}.get(index)
        store.jobs.finish(run["id"], "completed", quiet=True, output="NO_UPDATE",
                          meta=json.dumps({"next_from": moved}), now=at)
        fire(store, at)
        if index == 1:
            assert store.item(identity)["plan_at"] == times[1]
            assert store.item(identity)["anchor_done"] == 1
    row = store.item(identity)
    assert (row["checks_done"], row["state"], row["closed_reason"], row["closed_run"]) == (4, "closed", "expired", run["id"])
    fire(store, ts("2026-12-12 10:00"))
    assert len(store.jobs.jobs()) == 4


@pytest.mark.parametrize("deferred", [False, True], ids=["window-expired", "deferral-outside-window"])
def test_expiry_label_depends_on_any_previous_news(store, deferred):
    ids = [research_item(store, end=NOW + (60 if deferred else -1), prior=prior) for prior in (False, True)]
    if deferred:
        with store.jobs.transaction() as db:
            for _ in range(5):
                store.event(db, ids[0], NOW-1, "check_started")
    fire(store)
    rows = [store.item(ident) for ident in ids]
    assert [(r["state"], r["closed_reason"], item_view(r)["closed_reason"]) for r in rows] == [
        ("closed", "unchecked", "没查成"), ("closed", "done", "已查到")]
    assert not store.jobs.jobs()


@pytest.mark.parametrize("quiet", [False, True], ids=["news", "quiet"])
@pytest.mark.parametrize("style", ["inline", "bold-label", "fence", "invalid"])
def test_formatted_meta_is_machine_only_in_worker_results(store, provider, style, quiet):  # noqa: F811
    env = environment(store.jobs.home, provider)
    ident = research_item(store)
    run = claim_check(store, ident)
    data = '{"answered": false, "published": "2026-12-04"}'
    last = {"inline": "  \x60META: " + data + "\x60  ", "bold-label": "**META:** " + data,
            "fence": "META: " + data + "\n\x60\x60\x60", "invalid": "  **META:** not-json\n\x60\x60\x60"}[style]
    answer = "NO_UPDATE" if quiet else "价格今天已公布。"
    provider.reply = answer + "\n" + last + "\n  "
    result = run_worker(env, store, run)
    assert result["output"] == answer and bool(result["quiet"]) == quiet
    assert (json.loads(result["meta"]) if result["meta"] else None) == (
        None if style == "invalid" else json.loads(data))
    store.jobs.deliver_pending(now=NOW)
    assert deliver(store)[0] == ([] if quiet else ["【跟进：耳机价格】\n" + answer])


def directory_link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating a directory symlink requires Windows symlink privileges")
        raise


def test_workspace_cleanup_keeps_link_targets_and_other_jobs(store, tmp_path):
    left = seed(store)
    fire(store)
    run = store.jobs.claim_due(now=NOW)
    assert run["job_id"] == store.item(left)["job_id"]
    right = research_item(store)
    fire(store)
    a, b = (store.item(ref)["job_id"] for ref in (left, right))
    folder = Path(store.jobs.job(a)["spec"]["workdir"])
    other = Path(store.jobs.job(b)["spec"]["workdir"])
    assert folder != other
    target = tmp_path / "untouched"
    target.mkdir()
    (target / "marker").write_text("owned elsewhere")
    directory_link(folder / "link", target)
    store.jobs.finish(run["id"], "completed", output="reminder", now=NOW)
    fire(store)
    assert not folder.exists() and other.is_dir()
    assert (target / "marker").read_text() == "owned elsewhere"


@pytest.mark.parametrize("when", ["unclaimed", "running", "finished"])
def test_closure_preserves_running_workspace_until_finish(store, when):
    ident = research_item(store)
    fire(store)
    job = store.item(ident)["job_id"]
    folder = Path(store.jobs.job(job)["spec"]["workdir"])
    run = None
    if when != "unclaimed":
        run = store.jobs.claim_due(now=NOW)
        assert store.jobs.start(run["id"])
        if when == "finished":
            store.jobs.finish(run["id"], "completed", output="news", now=NOW)
    with store.jobs.transaction() as db:
        assert store.close_item(db, ident, "dismissed", NOW)
    if when == "running":
        assert folder.is_dir() and run is not None
        store.jobs.finish(run["id"], "completed", output="news", now=NOW+1)
    fire(store, NOW+1)
    assert not folder.exists() and store.item(ident)["state"] == "closed"


@pytest.mark.parametrize("link", ["job", "parent"])
def test_cleanup_failure_only_warns_and_settlement_commits(store, tmp_path, caplog, link):
    ident = research_item(store)
    run = claim_check(store, ident)
    folder = Path(run["spec"]["workdir"])
    outside = tmp_path / "private-outside"
    outside.mkdir()
    if link == "job":
        folder.rmdir()
        directory_link(folder, outside)
        marker = outside / "marker"
    else:
        parent = store.jobs.root / "followup-work"
        parent.rename(tmp_path / "original-work")
        (outside / run["job_id"]).mkdir()
        directory_link(parent, outside)
        marker = outside / run["job_id"] / "marker"
    marker.write_text("keep")
    store.jobs.finish(run["id"], "completed", output="news", meta='{"answered":true}', now=NOW)
    with caplog.at_level(logging.WARNING):
        fire(store)
    assert store.item(ident)["closed_reason"] == "done" and marker.read_text() == "keep"
    assert caplog.records and "private-outside" not in caplog.text


def test_failed_outer_transaction_keeps_settled_dir_and_discards_uncommitted_work(store, monkeypatch):
    from agent.runtime.followups import delivery

    first = seed(store)
    fire(store)
    run = store.jobs.claim_due(now=NOW)
    store.jobs.finish(run["id"], "completed", output="reminder", now=NOW)
    folder = Path(run["spec"]["workdir"])
    second = seed(store)
    def interrupted(*args):
        raise RuntimeError("interrupt tick before commit")
    with monkeypatch.context() as patch:
        patch.setattr(delivery, "fire_checks", interrupted)
        with pytest.raises(RuntimeError, match="interrupt tick before commit"):
            fire(store)
    assert folder.is_dir() and store.item(first)["state"] == "firing"
    assert store.item(second)["state"] == "open"
    assert list((store.jobs.root / "followup-work").iterdir()) == [folder]
    fire(store)
    assert not folder.exists() and store.item(second)["state"] == "firing"
