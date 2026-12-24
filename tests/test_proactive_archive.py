"""A delivered suggestion outlives the model's temporary preparation and its evidence."""

import json
import sqlite3
import time

import pytest

from agent.cli import followup_preferences as prefs
from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.followups import suggestion_archive, suggestions
from agent.runtime.followups.delivery import fire_due
from agent.runtime.followups.store import DAY, FollowupStore
from agent.ui.queries import query
from test_followup_planner import Script, run_plan
from test_proactive_assistance import (
    MATERIAL, SUMMARY, claim, close_goal, home as home, propose, provider as provider, worker,
)
from test_proactive_suggestions import make_offer


def history(**params):
    return query({"method": "suggestion_archive", "params": params})


def read(run_id):
    return query({"method": "suggestion_archive_detail", "params": {"id": run_id}})


def remove(home, run_id):
    return execute_jobs_command(["followups", "suggestion-archive-delete", run_id], home=home.jobs.home)


@pytest.mark.parametrize("action", ["ignore", "decline", "done", "expired", "revoked"])
def test_unread_copy_survives_feedback_expiry_restart_and_manual_deletion(home, provider, action):
    run_id = make_offer(home, provider)
    path = home.jobs.home
    now = time.time()
    [original] = suggestions.listing(path)
    assert original["unread"]
    assert history() == {"items": [], "more": False}
    with pytest.raises(ValueError):
        read(run_id)
    assert remove(home, run_id)[1]
    assert suggestions.listing(path) == [original]
    if action == "done":
        msg = home.record_message("personal", "校招已经投完了", at=now+1)
        close_goal(home, now+2, msg)
    elif action == "revoked":
        prefs.set_preference("assistance", "off")
    elif action != "expired":
        suggestions.feedback(home.jobs, run_id, action, now)
    fire_due(home.jobs, now + (8*DAY if action == "expired" else 2))
    assert not suggestions.listing(path)
    [row] = history()["items"]
    assert row["id"] == run_id and row["source"] == "个人对话" and row["created"] == original["created"]
    assert row["summary"] == SUMMARY and row["available"]
    assert "material" not in row and "evidence" not in row and "unread" not in row
    assert MATERIAL not in str(history())
    store = FollowupStore(path)
    fire_due(store.jobs, now + 30*DAY)
    with store.jobs.connect() as db:
        assert not db.execute("SELECT 1 FROM assistance").fetchall()
        assert not db.execute("SELECT 1 FROM assistance_goals").fetchall()
    for _ in range(2):
        assert read(run_id) == {"id": run_id, "material": MATERIAL}
    with pytest.raises(ValueError):
        suggestions.reserve_selection(store.jobs, run_id, now+31*DAY)
    with store.jobs.connect() as db:
        assert db.execute("SELECT read_at FROM assistance_suggestions").fetchone()[0] is None
        assert not db.execute("SELECT 1 FROM personal_receipts").fetchall()
    assert not store.jobs.pushes(run_id) and not store.jobs.claim_due(now=now+31*DAY)
    assert not (path / "personal.json").exists() and len(provider.requests) == 1
    result, error = remove(store, run_id)
    assert not error and json.loads(result) == {"deleted": run_id}
    assert remove(store, run_id)[1]
    fire_due(FollowupStore(path).jobs, now + 32*DAY)
    assert not history()["items"]
    with pytest.raises(ValueError):
        read(run_id)
    with store.jobs.connect() as db:
        assert not db.execute("SELECT * FROM assistance_archive").fetchall()
        assert db.execute("SELECT COUNT(*) FROM assistance_suggestions").fetchone()[0] == 1


def test_expired_before_cleanup_can_be_read_and_deleted_without_reopening(home, provider):
    ident = make_offer(home, provider)
    with home.jobs.transaction() as db:
        db.execute("UPDATE assistance SET expires=?", (time.time() - 1,))
    assert not suggestions.listing(home.jobs.home)
    assert read(ident)["material"] == MATERIAL
    assert not remove(home, ident)[1]
    with home.jobs.connect() as db:
        assert db.execute("SELECT material FROM assistance").fetchone()[0] == ""
    fire_due(home.jobs, time.time())
    assert history() == {"items": [], "more": False}


def test_snooze_and_selection_reservation_are_not_terminal(home, provider):
    ident = make_offer(home, provider)
    now = time.time()
    snooze = suggestions.feedback(home.jobs, ident, "later", now)
    assert not history()["items"] and remove(home, ident)[1]
    fire_due(home.jobs, snooze["due"] + 1)
    suggestions.reserve_selection(home.jobs, ident, snooze["due"] + 2)
    assert not history()["items"] and remove(home, ident)[1]
    suggestions.finish_selection(home.jobs, ident, snooze["due"] + 3, False)
    assert suggestions.listing(home.jobs.home)[0]["id"] == ident
    assert not history()["items"]
    suggestions.reserve_selection(home.jobs, ident, snooze["due"] + 4)
    suggestions.finish_selection(home.jobs, ident, snooze["due"] + 5, True)
    assert history()["items"][0]["status"] == "已继续聊"
    assert read(ident)["material"] == MATERIAL
    assert not remove(home, ident)[1]
    with home.jobs.connect() as db:
        assert db.execute("SELECT written FROM personal_receipts WHERE run_id=?", (ident,)).fetchone()[0]
        assert db.execute("SELECT feedback FROM assistance_suggestions").fetchone()[0] == "adopted"


def test_direct_push_never_entered_suggestions(home, provider):
    now = time.time()
    propose(home, now)
    run = claim(home, now)
    worker(home, run)
    assert home.jobs.pushes(run["id"])
    fire_due(home.jobs, now+9*DAY)
    assert not history()["items"]
    with pytest.raises(ValueError):
        read(run["id"])
    assert remove(home, run["id"])[1]


@pytest.mark.parametrize("version", [12, 13])
@pytest.mark.parametrize("erased", [True, False])
def test_upgrade_preserves_only_the_original_material_if_still_available(home, provider, version, erased):
    ident = make_offer(home, provider)
    if erased:
        suggestions.feedback(home.jobs, ident, "decline", time.time())
    with home.jobs.transaction() as db:
        db.execute("DROP TABLE assistance_archive")
        if version == 12:
            db.execute("DROP TABLE assistance_stops")
        db.execute(f"PRAGMA user_version={version}")
    assert history() == {"items": [], "more": False}
    with home.jobs.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
    upgraded = FollowupStore(home.jobs.home)
    if not erased:
        assert suggestions.listing(home.jobs.home)[0]["unread"]
        assert not history()["items"]
    fire_due(upgraded.jobs, time.time()+9*DAY)
    [row] = history()["items"]
    assert row["id"] == ident and row["available"] is not erased
    if erased:
        assert not row["summary"]
        with pytest.raises(ValueError):
            read(ident)
    else:
        assert read(ident)["material"] == MATERIAL
    assert not remove(upgraded, ident)[1]
    with FollowupStore(home.jobs.home).jobs.connect() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert not history()["items"]


def test_archive_never_enters_planning_or_another_home(home, provider, tmp_path):
    ident = make_offer(home, provider)
    now = time.time()
    suggestions.feedback(home.jobs, ident, "ignore", now)
    assert read(ident)["material"] == MATERIAL
    fresh = FollowupStore(home.jobs.home)
    fresh.record_message("personal", "明天请帮我看看另一个安排", at=now+1)
    script = Script({"help": None})
    run_plan(fresh, script, now=now+2)
    assert len(script.requests) == 1
    assert SUMMARY not in str(script.requests) and MATERIAL not in str(script.requests)
    other = FollowupStore(tmp_path / "other")
    assert not suggestion_archive.listing(other.jobs.home)["items"]
    with pytest.raises(ValueError):
        suggestion_archive.detail(other.jobs.home, ident)
    assert remove(other, ident)[1]
    assert read(ident)["material"] == MATERIAL


def test_snapshot_rollback_and_explicit_delete_are_atomic(home, provider):
    now = time.time()
    propose(home, now)
    run = claim(home, now)
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary=SUMMARY, material=MATERIAL))
    with home.jobs.transaction() as db:
        db.execute("""CREATE TRIGGER no_copy BEFORE INSERT ON assistance_archive
                      BEGIN SELECT RAISE(ABORT, 'copy failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="copy failed"):
        worker(home, run)
    with home.jobs.transaction() as db:
        assert not db.execute("SELECT 1 FROM assistance_suggestions").fetchone()
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == "preparing"
        db.execute("DROP TRIGGER no_copy")
    home.jobs.deliver_pending()
    assert suggestions.listing(home.jobs.home)[0]["id"] == run["id"]
    assert len(provider.requests) == 1
    with home.jobs.transaction() as db:
        db.execute("UPDATE assistance SET expires=?", (time.time()-1,))
        db.execute("""CREATE TRIGGER keep_body BEFORE UPDATE OF material ON assistance
                      BEGIN SELECT RAISE(ABORT, 'clear failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="clear failed"):
        suggestion_archive.delete(home.jobs, run["id"], time.time())
    assert read(run["id"])["material"] == MATERIAL
    with home.jobs.connect() as db:
        assert db.execute("SELECT material FROM assistance").fetchone()[0] == SUMMARY+"\n\n"+MATERIAL


def test_history_pages_stay_stable_across_cursor_deletion(home, provider, monkeypatch):
    monkeypatch.setattr(suggestion_archive, "PAGE_SIZE", 2)
    ident = make_offer(home, provider)
    suggestions.feedback(home.jobs, ident, "ignore", time.time())
    # Equal offer times must not cause a gap at a page boundary.
    ids = [ident] + [f"{i:032x}" for i in range(1, 5)]
    with home.jobs.transaction() as db:
        for i, key in enumerate(ids[1:], 1):
            db.execute("""INSERT INTO runs(id,job_id,scheduled_at,created_at,state,spec)
                       SELECT ?,job_id,scheduled_at+?,created_at,state,spec FROM runs WHERE id=?""",
                       (key, i, ident))
            db.execute("""INSERT INTO assistance_suggestions(run_id,created)
                       SELECT ?,created FROM assistance_suggestions WHERE run_id=?""", (key, ident))
            db.execute("INSERT INTO assistance_archive VALUES (?, '项目', ?, ?)", (key, f"摘要{i}", f"正文{i}"))
    first = history()
    assert first["more"] and len(first["items"]) == 2
    boundary = first["items"][-1]["id"]
    assert not remove(home, boundary)[1]
    second = history(before=boundary)
    assert second["more"] and len(second["items"]) == 2
    last = history(before=second["items"][-1]["id"])
    assert not last["more"] and len(last["items"]) == 1
    rows = first["items"] + second["items"] + last["items"]
    assert [r["id"] for r in rows] == sorted(ids, reverse=True)
    assert "正文" not in str(rows)
    assert read(last["items"][0]["id"])["material"] == "正文1"


def test_migration_failure_keeps_v13_suggestion_and_allows_retry(home, provider, monkeypatch):
    ident = make_offer(home, provider)
    before = suggestions.listing(home.jobs.home)
    with home.jobs.transaction() as db:
        db.execute("DROP TABLE assistance_archive")
        db.execute("PRAGMA user_version=13")
    original = suggestion_archive.save

    def raise_after_snapshot(*args):
        original(*args)
        raise sqlite3.OperationalError("storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(suggestion_archive, "save", raise_after_snapshot)
        with pytest.raises(sqlite3.OperationalError, match="storage unavailable"):
            FollowupStore(home.jobs.home)
    with home.jobs.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='assistance_archive'").fetchone()
    assert suggestions.listing(home.jobs.home) == before
    fresh = FollowupStore(home.jobs.home)
    suggestions.feedback(fresh.jobs, ident, "ignore", time.time())
    assert read(ident)["material"] == MATERIAL


def test_read_only_empty_archive_does_not_create_a_home(tmp_path):
    missing = tmp_path / "no-home"
    assert suggestion_archive.listing(missing) == {"items": [], "more": False}
    with pytest.raises(ValueError):
        suggestion_archive.detail(missing, "a"*32)
    assert not missing.exists()
