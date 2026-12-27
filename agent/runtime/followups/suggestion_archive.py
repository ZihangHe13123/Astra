"""Local copies of delivered suggestions. Never a source of work or model context."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.runtime.jobs.store import JobStore

PAGE_SIZE = 30
_STATUS = {"adopted": "已继续聊", "ignored": "已忽略", "declined": "不再跟进", "done": "已完成"}
# Why Astra put it away when the person did not. A copy from before the reason was kept has none.
_CLOSED = {"expired": "已过期", "off": "已关闭主动帮助", "revoked": "已撤回授权", "stale": "依据已变化",
           "projects_off": "项目资料设置已变更", "superseded": "有更新的建议"}
_MISSING = "这条归档已删除或不存在。"

# All reads and deletion share the same eligibility check. A promoted suggestion may still
# return to the list. A writer must finish (or roll back) before its copy can be deleted.
_ARCHIVED = """
    FROM assistance_suggestions s JOIN assistance_archive h ON h.run_id=s.run_id
    LEFT JOIN assistance a ON a.run_id=s.run_id
    LEFT JOIN personal_receipts p ON p.run_id=s.run_id
    WHERE (a.id IS NULL OR a.state IN ('ignored','declined','done','silent','sent')
        OR (a.state IN ('suggested','snoozed','prepared') AND a.expires<=:now))
"""


def source(evidence: str | None) -> str:
    if not evidence:
        return ""
    try:
        project = json.loads(evidence).get("project")
        return "跨项目" if project and project.get("theme") else "项目" if project else "个人对话"
    except (ValueError, AttributeError):
        return ""  # Unreadable legacy evidence must not prevent the jobs database from opening.


def save(db: sqlite3.Connection, run_id: str, item: sqlite3.Row) -> None:
    """Snapshot just the published text, in the same transaction as the first offer."""
    summary, separator, body = (item["material"] or "").partition("\n\n")
    if not separator:
        summary, body = "", summary
    db.execute("""INSERT INTO assistance_archive(run_id,source,summary,body) VALUES (?,?,?,?)""",
               (run_id, source(item["evidence"]), summary, body if item["material"] else None))


def install(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS assistance_archive (
        run_id TEXT PRIMARY KEY REFERENCES assistance_suggestions(run_id),
        source TEXT NOT NULL, summary TEXT NOT NULL, body TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS suggestion_order ON assistance_suggestions(created,run_id)")
    # Only on upgrade. Never reconstruct a missing report from a goal, prompt or later conversation.
    rows = db.execute("""SELECT s.run_id,a.evidence,a.material FROM assistance_suggestions s
            LEFT JOIN assistance a ON a.run_id=s.run_id
            WHERE NOT EXISTS (SELECT 1 FROM assistance_archive h WHERE h.run_id=s.run_id)""").fetchall()
    for item in rows:
        save(db, item["run_id"], item)


@contextmanager
def _reader(home: Path):
    path = home / "jobs" / "jobs.sqlite3"
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db if db.execute("PRAGMA user_version").fetchone()[0] >= 14 else None


def listing(home: Path, before: str | None = None) -> dict:
    with _reader(home) as db:
        if db is None:
            return {"items": [], "more": False}
        # Use the immutable offer as cursor, even after its archived body has been deleted.
        cursor = """ AND (s.created,s.run_id) < (SELECT created,run_id FROM assistance_suggestions
                     WHERE run_id=:before)""" if before else ""
        columns = {row["name"] for row in db.execute("PRAGMA table_info(assistance_suggestions)")}
        closed = "s.closed" if "closed" in columns else "''"
        rows = db.execute(f"""SELECT s.run_id,s.created,s.feedback,h.summary,h.source,
                CASE WHEN {closed}='' AND a.expires<=:now THEN 'expired' ELSE {closed} END AS closed,
                h.body IS NOT NULL AS available,p.written
            """ + _ARCHIVED + cursor + " ORDER BY s.created DESC,s.run_id DESC LIMIT :limit",
                          {"now": time.time(), "before": before, "limit": PAGE_SIZE + 1}).fetchall()
        return {"items": [
            {"id": r["run_id"], "created": r["created"], "source": r["source"], "summary": r["summary"],
             "available": bool(r["available"]), "status": _STATUS.get(r["feedback"]) or ("已发送" if r["written"] else _CLOSED.get(r["closed"], "已归档"))}
            for r in rows[:PAGE_SIZE]
        ], "more": len(rows) > PAGE_SIZE}


def detail(home: Path, run_id: str) -> dict:
    with _reader(home) as db:
        if db is None:
            raise ValueError(_MISSING)
        item = db.execute("SELECT h.body " + _ARCHIVED + " AND s.run_id=:id",
                          {"now": time.time(), "id": run_id}).fetchone()
        if not item or item["body"] is None:
            raise ValueError(_MISSING)
        return {"id": run_id, "material": item["body"]}


def delete(jobs: JobStore, run_id: str, now: float) -> dict:
    with jobs.transaction() as db:
        if not db.execute("SELECT 1 " + _ARCHIVED + " AND s.run_id=:id", {"now": now, "id": run_id}).fetchone():
            raise ValueError(_MISSING)
        db.execute("DELETE FROM assistance_archive WHERE run_id=?", (run_id,))
        # Expiry can precede the dispatcher's cleanup. Preserve web accounting and delivery receipts.
        db.execute("""UPDATE assistance SET material='',goal='',step='',state='silent',reason='expired'
                      WHERE run_id=? AND expires<=? AND state IN ('suggested','snoozed','prepared')""", (run_id, now))
        return {"deleted": run_id}
