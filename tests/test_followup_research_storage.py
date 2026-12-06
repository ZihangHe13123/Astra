import sqlite3
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.runtime.followups import timing
from agent.runtime.jobs.store import SCHEMA_VERSION, JobStore
from test_followup_planner import ts
from test_followup_storage import DAY, item_values, store_at

TZ = ZoneInfo("Asia/Singapore")
QUIET = {"start": "23:00", "end": "08:00"}


def test_v6_rows_survive_upgrade_and_reopen(tmp_path):
    folder = tmp_path / "jobs"
    folder.mkdir()
    with sqlite3.connect(folder / "jobs.sqlite3") as db:
        db.row_factory = sqlite3.Row
        db.executescript((Path(__file__).parent / "fixtures/jobs-v6.sql").read_text())
        for i, kind in enumerate(("event", "commitment")):
            db.execute("INSERT INTO followups VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (f"f{i}", kind, kind, 900, i, "[]", 800, "push", "mentioned", "", 810,
                        "push", "j", 100, 810))
            db.execute("INSERT INTO followup_events(item_id,at,event) VALUES (?,810,'mentioned')", (f"f{i}",))
        db.execute("INSERT INTO followup_passes(started_at,finished_at,outcome,through) VALUES (100,101,'ok',9)")
        db.execute("INSERT INTO jobs VALUES ('j','test','{}','completed',90,0,30,80,'',80,NULL)")
        db.execute("INSERT INTO runs(id,job_id,scheduled_at,created_at,state,spec,output) "
                   "VALUES ('r','j',90,91,'completed','{}','saved')")
        tables = ("followups", "followup_events", "followup_passes", "jobs", "runs")
        original = {table: [dict(r) for r in db.execute(f"SELECT * FROM {table}")] for table in tables}
    for _ in range(2):
        jobs = JobStore(tmp_path)
        with jobs.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            for table, rows in original.items():
                for row in rows:
                    actual = db.execute(f"SELECT * FROM {table} WHERE id=?", (row["id"],)).fetchone()
                    assert {key: actual[key] for key in row} == row
            item = db.execute("SELECT * FROM followups WHERE id='f0'").fetchone()
            assert [item[key] for key in ("question", "known", "last_report", "closed_run")] == [""] * 4
            assert [item[key] for key in ("waiting", "urgent", "checks_done", "anchor_done")] == [0, 0, 0, 0]
            assert [item[key] for key in ("window_from", "window_to", "last_report_at")] == [None] * 3
            assert db.execute("SELECT meta FROM runs").fetchone()[0] == ""
            assert tuple(db.execute("SELECT prompt_tokens,completion_tokens FROM followup_passes").fetchone()) == (0, 0)
            assert {"followups_plan", "followups_event"} <= {r["name"] for r in db.execute("PRAGMA index_list(followups)")}
            assert any([c["name"] for c in db.execute(f"PRAGMA index_info({r['name']})")] == ["event", "at"]
                       for r in db.execute("PRAGMA index_list(followup_events)"))
    with jobs.transaction() as db:
        db.execute("INSERT INTO followups(id,kind,what,event_at,all_day,evidence,plan_at,plan_how,state,"
                   "created_at,updated_at) VALUES ('fq','followup','问题',900,0,'[]',800,'check','open',100,100)")


def test_closed_research_text_is_pruned_only_at_30_days(tmp_path):
    store = store_at(tmp_path)
    with store.jobs.transaction() as db:
        ids = [store.add_item(db, item_values(100, i), 100) for i in range(2)]
        db.execute("UPDATE followups SET kind='followup',question='q',known='k',last_report='r'")
        store.close_item(db, ids[0], "done", 200)
    for at, expected in [(200 + 30*DAY - 1, ("q", "k", "r")), (200 + 30*DAY, ("", "", ""))]:
        store.record_message("personal", "hello", at=at)
        for ident, fields in zip(ids, (expected, ("q", "k", "r"))):
            item = store.item(ident)
            assert tuple(item[k] for k in ("question", "known", "last_report")) == fields
            assert item["what"] == "复诊"


@pytest.mark.parametrize(("quiet", "start", "expected"), [
    (QUIET, "04 03:10", "04 07:30"), (QUIET, "04 23:00", "05 07:30"),
    (QUIET, "04 07:40", "04 07:40"), (QUIET, "04 12:00", "04 12:00"),
    (None, "04 03:10", "04 03:10"),
    ({"start": "22:00", "end": "07:00"}, "04 03:00", "04 06:30"),
])
def test_first_check_uses_the_remaining_quiet_period(quiet, start, expected):
    assert timing.first_check(ts("2026-12-" + start), quiet, TZ) == ts("2026-12-" + expected)


@pytest.mark.parametrize(("quiet", "urgent", "expected"), [
    (QUIET, False, ["06 07:30", "08 07:30", "12 07:30"]),
    (QUIET, True, ["05 07:30", "06 07:30", "08 07:30"]),
    (None, False, ["06 07:30", "08 07:30", "12 07:30"]),
    ({"start": "22:00", "end": "07:00"}, True, ["05 06:30", "06 06:30", "08 06:30"]),
])
def test_recheck_ceilings_and_local_slots(quiet, urgent, expected):
    first = ts("2026-12-04 14:00")
    for done, value in enumerate(expected, 1):
        target = ts("2026-12-" + value)
        assert timing.next_check(first, done, urgent, target, quiet, TZ) == target
        assert timing.next_check(first, done, urgent, target - 1, quiet, TZ) is None
    assert timing.next_check(first, 4, urgent, first + 28*DAY, quiet, TZ) is None
    assert timing.check_slot(date(2026, 12, 4), quiet, TZ) == ts("2026-12-04 " + expected[0][-5:])
