"""Personal messages, follow-up items and their atomic history in the jobs database."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from agent.channels.approvals import hide_credentials
from agent.runtime.jobs.store import JobConnection, JobStore

DAY = 86_400


def _item(row: sqlite3.Row) -> dict:
    return {**dict(row), "evidence": json.loads(row["evidence"]), "all_day": bool(row["all_day"])}


def _evidence(rows: list[dict]) -> str:
    return json.dumps([{**r, "text": r["text"][:300]} for r in rows], ensure_ascii=False)


class FollowupStore:
    def __init__(self, home: Path | JobStore):
        self.jobs = home if isinstance(home, JobStore) else JobStore(home)
        self.project_scan: tuple[str, dict, dict] | None = None

    @staticmethod
    def mask_saved(db: sqlite3.Connection) -> None:
        """Hide credentials in what earlier versions stored as it was typed."""
        for row in db.execute("SELECT id,text FROM personal_messages").fetchall():
            if (text := hide_credentials(row["text"])) != row["text"]:
                db.execute("UPDATE personal_messages SET text=? WHERE id=?", (text, row["id"]))
        fields = ("what", "question", "known", "last_report")
        for row in db.execute(f"SELECT id,evidence,{','.join(fields)} FROM followups").fetchall():
            changed = {k: text for k in fields if row[k] and (text := hide_credentials(row[k])) != row[k]}
            evidence = json.loads(row["evidence"])
            for entry in evidence:
                if entry.get("text"):
                    entry["text"] = hide_credentials(entry["text"])
            if evidence != json.loads(row["evidence"]):
                changed["evidence"] = json.dumps(evidence, ensure_ascii=False)
            for name, value in changed.items():
                db.execute(f"UPDATE followups SET {name}=? WHERE id=?", (value, row["id"]))

    @staticmethod
    def prune_evidence(db: sqlite3.Connection, now: float) -> None:
        db.execute("UPDATE followups SET question='',known='',last_report='' WHERE state='closed' AND updated_at<=? "
                   "AND (question!='' OR known!='' OR last_report!='')", (now - 30 * DAY,))
        rows = db.execute("SELECT id,evidence FROM followups WHERE state='closed' AND updated_at<=? "
                          "AND json_type(evidence,'$[0].text') IS NOT NULL", (now - 30 * DAY,))
        for row in rows.fetchall():
            stripped = [{"message_id": e["message_id"], "at": e["at"]} for e in json.loads(row["evidence"])]
            db.execute("UPDATE followups SET evidence=? WHERE id=?", (json.dumps(stripped), row["id"]))

    def clear_disabled_copies(self, mode: Callable[[], str] | None = None) -> None:
        """Recheck off after waiting for SQLite unless the caller holds the settings lock."""
        with self.jobs.transaction() as db:
            if mode is None or mode() == "off":
                db.execute("DELETE FROM personal_messages")

    def record_message(self, place: str, text: str, *, at: float, allowed: Callable[[], bool] | None = None) -> int:
        # Everything a background model reads of the person's words comes from this copy. Mask before
        # cutting: half a key at the cut would no longer look like one.
        text = hide_credentials(text)
        with self.jobs.transaction() as db:
            if allowed is not None and not allowed():
                return 0
            db.execute("DELETE FROM personal_messages WHERE at<?", (at - 14 * DAY,))
            self.prune_evidence(db, at)
            row = db.execute("INSERT INTO personal_messages(at,place,text) VALUES (?,?,?) RETURNING id",
                             (at, place, text[:1200])).fetchone()
            mentions = db.execute("""WITH latest AS (
                SELECT item_id,event,at,id,row_number() OVER (PARTITION BY item_id ORDER BY at DESC,id DESC) AS n
                FROM followup_events WHERE at BETWEEN ? AND ? AND
                (event IN ('mentioned','attached') OR (event='check_done' AND CASE WHEN json_valid(detail)
                 THEN json_extract(detail,'$.outcome') END='reported')))
                SELECT item_id,event,at FROM latest m WHERE n=1 AND NOT EXISTS
                (SELECT 1 FROM followup_events e WHERE e.event='engaged' AND e.item_id=m.item_id AND
                 (e.at,e.id)>(m.at,m.id))""", (at - DAY, at)).fetchall()
            for mention in mentions:
                of = "reported" if mention["event"] == "check_done" else mention["event"]
                self.event(db, mention["item_id"], at, "engaged",
                           detail={"after_s": at - mention["at"], "place": place, "of": of})
            return row["id"]

    def messages(self, after: int, *, limit: int = -1) -> list[dict]:
        with self.jobs.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM personal_messages WHERE id>? ORDER BY id LIMIT ?",
                                                (after, limit))]

    def item(self, identity: str) -> dict:
        with self.jobs.connect() as db:
            row = db.execute("SELECT * FROM followups WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("Unknown follow-up ID.")
        return _item(row)

    def list_items(self, now: float | None = None) -> dict[str, list[dict]]:
        with self.jobs.connect() as db:
            db.execute("BEGIN")  # Keep the open and recently closed lists on the same snapshot.
            return self.read_items(db, time.time() if now is None else now)

    @staticmethod
    def read_items(db: sqlite3.Connection, now: float) -> dict[str, list[dict]]:
        open_items = db.execute("SELECT * FROM followups WHERE state!='closed' ORDER BY event_at,id").fetchall()
        closed = db.execute("SELECT * FROM followups WHERE state='closed' AND updated_at>=? "
                            "ORDER BY updated_at DESC,id", (now - 7 * DAY,)).fetchall()
        return {"open": [_item(r) for r in open_items], "closed": [_item(r) for r in closed]}

    @staticmethod
    def event(db: sqlite3.Connection, identity: str, now: float, event: str, reason: str = "", *,
              detail: dict | None = None) -> None:
        if event == "deferred":
            detail = {"reason": reason}
        db.execute("INSERT INTO followup_events(item_id,at,event,reason,detail) VALUES (?,?,?,?,?)",
                   (identity, now, event, reason, json.dumps(detail or {})))

    def add_item(self, db: sqlite3.Connection, values: dict, now: float, *, adjust: list[str] | None = None) -> str:
        identity = "f" + uuid.uuid4().hex[:12]
        db.execute("""INSERT INTO followups(id,kind,what,event_at,all_day,evidence,plan_at,plan_how,state,
                       created_at,updated_at) VALUES (:id,:kind,:what,:event_at,:all_day,:evidence,:plan_at,
                       :plan_how,'open',:now,:now)""",
                   {**values, "id": identity, "now": now, "evidence": _evidence(values["evidence"])})
        if values["kind"] == "followup":
            db.execute("""UPDATE followups SET question=:question,known=:known,window_from=:window_from,
                       window_to=:window_to,waiting=:waiting,urgent=:urgent WHERE id=:id""", {**values, "id": identity})
            detail = {"window_s": values["window_to"] - values["window_from"], "waiting": bool(values["waiting"]),
                      "urgent": bool(values["urgent"])}
        else:
            detail = {"lead_s": values["event_at"] - values["plan_at"], "plan_how": values["plan_how"]}
        self.event(db, identity, now, "added", detail={"kind": values["kind"], "adjust": adjust or [], **detail})
        return identity

    def update_item(self, db: sqlite3.Connection, identity: str, values: dict, now: float, *,
                    event: str = "updated", reason: str = "", detail: dict | None = None) -> bool:
        allowed = {"what", "event_at", "all_day", "evidence", "plan_at", "plan_how", "state", "closed_reason",
                   "mentioned_at", "mentioned_place", "job_id", "question", "known", "window_from", "window_to",
                   "waiting", "urgent", "checks_done", "anchor_done", "last_report", "last_report_at", "closed_run"}
        if not values or not values.keys() <= allowed:
            raise ValueError("Invalid follow-up fields.")
        fields = dict(values)
        fields["updated_at"] = now
        if "evidence" in fields:
            fields["evidence"] = _evidence(fields["evidence"])
        if fields.get("job_id") == "":
            self.jobs.revoke_reminder(db, identity, now)
        assignments = ",".join(f"{key}=?" for key in fields)
        changed = db.execute(f"UPDATE followups SET {assignments} WHERE id=? AND state!='closed'",
                             (*fields.values(), identity)).rowcount
        if changed:
            self.event(db, identity, now, event, reason, detail=detail)
        return bool(changed)

    def close_item(self, db: JobConnection, identity: str, reason: str, now: float, *, run_id: str = "") -> bool:
        item = db.execute("SELECT created_at,state,job_id FROM followups WHERE id=? AND state!='closed'",
                          (identity,)).fetchone()
        if item is None:
            return False
        if item["state"] == "firing":
            job = item["job_id"]
            db.execute("UPDATE jobs SET state='removed' WHERE id=? AND state='enabled' "
                       "AND NOT EXISTS (SELECT 1 FROM runs WHERE job_id=jobs.id)", (job,))
            active = db.execute("SELECT 1 FROM runs WHERE job_id=? AND state IN ('claimed','running')", (job,)).fetchone()
            if active is None:
                self.jobs.settle_followup_work(db, job)
        return self.update_item(db, identity, {"state": "closed", "closed_reason": reason, "closed_run": run_id}, now,
                                event="closed", reason=reason, detail={"reason": reason, "age_s": now - item["created_at"]})

    @staticmethod
    def record_pass(db: sqlite3.Connection, *, started_at: float, finished_at: float, outcome: str,
                    through: int = 0, messages: int = 0, added: int = 0, updated: int = 0, closed: int = 0,
                    rejected: dict | None = None, model: str = "", reasoning: str = "",
                    prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
        db.execute("""INSERT INTO followup_passes(started_at,finished_at,outcome,through,messages,added,updated,
                   closed,rejected,model,reasoning,prompt_tokens,completion_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (started_at, finished_at, outcome, through, messages, added, updated, closed,
                    json.dumps(rejected or {}), model, reasoning, prompt_tokens, completion_tokens))

    def cursor(self) -> int:
        with self.jobs.connect() as db:
            return db.execute("SELECT coalesce(max(through),0) FROM followup_passes WHERE outcome='ok'").fetchone()[0]
