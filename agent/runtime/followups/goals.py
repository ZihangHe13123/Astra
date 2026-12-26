"""Short-lived planning evidence and longer-lived goals have separate lifetimes."""

import json
import uuid

from . import projects
from .store import DAY
from .timing import local_zone, stamp


def adopt(db, permit):
    """Carry goals and settled or unstarted work over to the current settings.

    A withdrawn permission carries nothing over. Work in progress keeps its old epoch, which stops it.
    """
    withdrawn, epoch = permit
    if withdrawn is None:
        db.execute("DELETE FROM assistance_goals")
        return
    same = "substr(epoch,1,max(0,instr(epoch,':')-1))=?"
    db.execute(f"DELETE FROM assistance_goals WHERE NOT {same}", (withdrawn,))
    if epoch:
        db.execute("UPDATE assistance_goals SET epoch=? WHERE epoch!=?", (epoch, epoch))
        db.execute(f"""UPDATE assistance SET epoch=? WHERE epoch!=? AND {same}
                       AND state NOT IN ('preparing','prepared','writing')""", (epoch, epoch, withdrawn))


def active(db, now, epoch):
    # Undated goals use their expiry as due. Ordering by that timestamp would
    # give the oldest goals precedence over the work the user just discussed.
    return [dict(r) for r in db.execute("""SELECT * FROM assistance_goals WHERE expires>? AND epoch=?
        ORDER BY (state='open' AND due<=?) DESC, state IN ('open','offered','snoozed') DESC,
                 updated DESC, rowid DESC LIMIT 60""", (now, epoch, now))]


def present(rows, review, now, history):
    scope = review["scope"] if review else None
    keys = review["records"] if review else {}
    tz = local_zone()
    result = []
    for item in rows:
        if item["scope"] not in ("personal", scope):
            continue
        ref = json.loads(item["evidence"])
        project = ref.get("project")
        if (project and (not review or project["epoch"] != review["epoch"]
                         or not set(project["anchors"]).intersection(keys))) or not set(ref["ids"]) <= history.keys():
            continue
        result.append({"id": item["id"], "goal": item["goal"], "step": item["step"], "state": item["state"],
                       "item": item["last_item"], "due": item["state"] == "open" and item["due"] <= now,
                       "evidence": ref["ids"], "project_evidence": [k for k in project["refs"] if k in keys] if project else []})
        if item["state"] in ("open", "snoozed") and now < item["due"] < item["expires"]:
            result[-1]["recheck"] = stamp(item["due"], tz)
        if ref.get("missing"):
            result[-1]["missing"] = ref["missing"]
        if item.get("attempt_stopped"):
            result[-1]["attempt_stopped"] = True
    return result


def retire_item(db, item, reason, now):
    """Supersede unpublished work. A running worker checks its goal at settlement."""
    from .assistance import silence
    from .suggestions import apply_feedback

    if not item:
        return
    if item["state"] in ("suggested", "snoozed") and reason in ("done", "declined"):
        apply_feedback(db, item, reason, now, None)
    elif item["state"] in ("waiting", "ready", "prepared", "suggested", "snoozed"):
        silence(db, item["id"], reason)


def quoted(text):
    return text.strip().startswith((">", "“", "「", "~~~", "```"))


def _supports_stop(stop, goal, batch):
    ids, refs = stop.get("evidence"), stop.get("project_evidence")
    if goal["evidence"]:
        return (not refs and isinstance(ids, list)
                and all(type(k) is int and k in batch["rows"] and not quoted(batch["rows"][k]["text"]) for k in ids)
                and any(k > max(goal["evidence"]) for k in ids))
    if ids or not goal["project_evidence"] or not isinstance(refs, list):
        return False
    records = batch["project"]["records"]
    return (all(isinstance(k, str) and k in records for k in refs)
            and any((records[k]["kind"] == "message" and k not in goal["project_evidence"])
                    or records[k].get("status") in {"cleared", "completed", "cancelled"} for k in refs))


def review_done(db, batch, reply, now):
    review = batch.get("project")
    projects.record_review(db, review, now, reply.get("project_themes"))
    # Consume this scope's timer even if its original source is no longer visible.
    # Only a new, validated recheck below can schedule the goal again.
    db.executemany("UPDATE assistance_goals SET due=expires WHERE id=? AND state='open' AND due<=?",
                   [(identity, now) for identity in batch["rechecks"]])
    stops = reply.get("stop_help")
    for goal in batch["goals"]:
        for stop in stops if isinstance(stops, list) else []:
            if (not isinstance(stop, dict) or not stop.get("id") or stop["id"] not in (goal["id"], goal["item"])
                    or stop.get("reason") not in ("done", "declined") or not _supports_stop(stop, goal, batch)):
                continue
            if db.execute("""UPDATE assistance_goals SET state=?,updated=? WHERE id=? AND last_item=?
                    AND epoch=? AND state IN ('open','offered','snoozed')""",
                          (stop["reason"], now, goal["id"], goal["item"], batch["epoch"])).rowcount:
                item = db.execute("SELECT * FROM assistance WHERE id=?", (goal["item"],)).fetchone()
                retire_item(db, item, stop["reason"], now)
            break


def bind(db, batch, candidate, ref, goal, step, now):
    """Only a presented identifier can redirect a goal. Evidence can support distinct goals."""
    project = ref.get("project", {})
    scope = project.get("scope", "personal")
    known = candidate.get("goal_id")
    presented = {g["id"] for g in batch["goals"]}
    if known is not None and (not isinstance(known, str) or known not in presented):
        return None, "invalid_goal"
    # Consuming a due timer can change the window ordering. Look up the actual
    # row instead of rebuilding the planner's bounded view after that update.
    row = db.execute("""SELECT * FROM assistance_goals WHERE scope=? AND epoch=? AND expires>?
                        AND (id=? OR (? IS NULL AND goal=? AND step=?)) ORDER BY updated DESC LIMIT 1""",
                     (scope, batch["epoch"], now, known, known, goal, step)).fetchone()
    if row:
        if row["id"] not in presented:
            return None, "duplicate"
        if row["state"] in ("declined", "done", "adopted"):
            return None, "declined" if row["state"] == "declined" else "closed"
        if row["state"] == "snoozed" and row["due"] > now and not candidate.get("recheck"):
            return None, "snoozed"
        if row["state"] == "ignored" and row["step"] == step:
            return None, "ignored"
        old = json.loads(row["evidence"])
        fresh = known and (not set(project["anchors"]).issubset(old["project"]["anchors"]) if project
                           else any(k > max(old["ids"]) for k in ref["ids"]))
        if row["state"] == "open" and now < row["due"] < row["expires"] and not fresh:
            # Repeating an old request cannot bring a scheduled review forward.
            return None, "waiting"
        if old.get("missing") and not fresh:
            return None, "missing_material"
        if (row["last_item"] and row["state"] == "open" and row["step"] == step
                and old.get("project", {}).get("refs") == project.get("refs")
                and old["hash"] == ref["hash"] and old.get("version") == ref.get("version")
                and not db.execute("SELECT 1 FROM assistance WHERE id=?", (row["last_item"],)).fetchone()):
            return None, "duplicate"
    elif known:
        return None, "invalid_goal"
    ref["goal_id"] = row["id"] if row else uuid.uuid4().hex
    return row, ""


def save(db, ref, goal, step, epoch, now, *, item="", due=None):
    scope = ref.get("project", {}).get("scope", "personal")
    # due is non-null. A goal due at expiry never wakes the planner on its own.
    expires = now + (30 if scope != "personal" else 14) * DAY
    db.execute("""INSERT INTO assistance_goals(id,scope,goal,step,state,evidence,epoch,updated,due,expires,last_item)
        VALUES(?,?,?,?,'open',?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET goal=excluded.goal,step=excluded.step,
        evidence=excluded.evidence,state='open',updated=excluded.updated,due=excluded.due,expires=excluded.expires,
        last_item=excluded.last_item""",
               (ref["goal_id"], scope, goal, step, json.dumps(ref), epoch, now, due or expires, expires, item))
