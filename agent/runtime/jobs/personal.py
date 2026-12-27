"""Durable, local-only receipts for research and prepared assistance."""

from __future__ import annotations

import asyncio
import logging
import time

from agent.cli.followup_preferences import assistance_level, followup_disabled
from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock

from .delivery import THREAD_BUSY_SECONDS, JobDelivery, push_message
from .store import THREAD_TARGET, JobStore

logger = logging.getLogger(__name__)


def _reserve(store: JobStore, push: dict, now: float) -> tuple[str, str]:
    run_id = push["run_id"]
    with store.transaction() as db:
        if followup_disabled(push["spec"]):
            return "followups disabled", ""
        receipt = db.execute("SELECT * FROM personal_receipts WHERE run_id=?", (run_id,)).fetchone()
        if push["target"] == "desktop":
            if push["spec"].get("assistance") and assistance_level() == "off":
                return "assistance disabled", ""
            if not receipt or not receipt["written"]:
                thread = db.execute("SELECT state FROM pushes WHERE run_id=? AND target='thread'", (run_id,)).fetchone()
                return ("busy" if thread and thread[0] == "pending" else "not saved"), ""
            if receipt["read_at"] or receipt["notified"]:
                return "already handled", ""
            db.execute("UPDATE personal_receipts SET notified=? WHERE run_id=?", (now, run_id))
            return "notify", ""
        if receipt:
            return ("sent" if receipt["written"] else "write unknown"), ""
        if push["spec"].get("assistance"):
            from agent.runtime.followups.assistance import reserve_message
            material = reserve_message(store, db, run_id, now)
            if not material:
                return "suppressed", ""
        else:
            material = push["output"]
        prior = db.execute("SELECT read_at FROM assistance_suggestions WHERE run_id=?", (run_id,)).fetchone()
        if prior and prior[0] is not None:
            push["already_read"] = True
        db.execute("INSERT INTO personal_receipts(run_id,read_at) VALUES (?,?)", (run_id, prior[0] if prior else None))
        return "write", material


def _written(store: JobStore, run_id: str, now: float, recorded: bool) -> None:
    with store.transaction() as db:
        if not recorded:  # Refused before writing because a turn holds the conversation.
            db.execute("DELETE FROM personal_receipts WHERE run_id=? AND written IS NULL", (run_id,))
            db.execute("UPDATE assistance SET published=NULL,state='prepared' WHERE run_id=? AND state='writing'", (run_id,))
        else:
            db.execute("UPDATE personal_receipts SET written=? WHERE run_id=?", (now, run_id))
            db.execute("UPDATE assistance SET state='sent',material='',opening='' WHERE run_id=?", (run_id,))


def restored(store: JobStore, ids: list[str]) -> set[str]:
    """An id in the saved conversation proves a write whose acknowledgement was lost."""
    from agent.runtime.followups.suggestions import acknowledge_selection
    with store.transaction() as db:
        for run_id in ids:
            acknowledge_selection(db, run_id, time.time())
            db.execute("UPDATE personal_receipts SET written=? WHERE run_id=? AND written IS NULL", (time.time(), run_id))
            db.execute("UPDATE assistance SET state='sent',material='',opening='' WHERE run_id=? AND state='writing'", (run_id,))
        return {r[0] for r in db.execute("SELECT run_id FROM personal_receipts WHERE read_at IS NULL AND written IS NOT NULL")}


def read(store: JobStore, run_id: str) -> None:
    from agent.runtime.followups.suggestions import mark_viewed
    with store.transaction() as db:
        if not db.execute("UPDATE personal_receipts SET read_at=coalesce(read_at,?) WHERE run_id=?",
                          (time.time(), run_id)).rowcount:
            raise ValueError("Unknown personal result.")
        mark_viewed(db, run_id, time.time())


async def deliver(delivery: JobDelivery, push: dict, now: float, quiet: float | None, expires_at: float) -> int:
    store = delivery.store
    run_id, target = push["run_id"], push["target"]
    # Thread and desktop retries keep the same due time so the thread runs first.
    retry_at = now + THREAD_BUSY_SECONDS

    async def finish(outcome: str, detail: str = "", retry: float | None = None) -> int:
        await asyncio.to_thread(store.mark_push, run_id, target, outcome, now=now, detail=detail,
                                attempted=not retry, next_try=retry)
        return int(outcome == "sent")

    if target not in (THREAD_TARGET, "desktop"):
        return await finish("failed", "personal only")
    if followup_disabled(push["spec"]):
        return await finish("failed", "followups disabled")
    if not push["spec"].get("assistance") and (blocker := await asyncio.to_thread(store.followup_blocker, push)):
        return await finish("failed", blocker)
    if now > expires_at:
        return await finish("failed", "expired")
    if quiet is not None:
        await asyncio.to_thread(store.defer_push, run_id, target, quiet, now)
        return 0
    if target == THREAD_TARGET and not delivery.thread:
        return await finish("pending", "waiting for personal host", retry_at)
    idle = delivery.idle_personal if target == THREAD_TARGET and push["spec"].get("assistance") else None
    intro = None
    if idle:
        from agent.runtime.followups.opening import prepare
        from .calendar import quiet_hours, quiet_until

        if idle() is None:
            return await finish("pending", "waiting for personal thread", retry_at)
        started = time.monotonic()
        intro = await prepare(store, run_id, now, idle)
        now += time.monotonic() - started
        if now > expires_at:
            return await finish("failed", "expired")
        if quiet := quiet_until(await asyncio.to_thread(quiet_hours, store.home), now):
            await asyncio.to_thread(store.defer_push, run_id, target, quiet, now)
            return 0
        if idle() is None:
            return await finish("pending", "waiting for personal thread", retry_at)
    try:
        with InstanceLock(store.root / "personal-delivery.lock"):
            action, text = await asyncio.to_thread(_reserve, store, push, now)
            if action == "write" and delivery.thread:
                title, _ = push_message(push)
                agent = idle() if idle else None
                if idle and agent is None:
                    saved = False
                else:
                    if intro:
                        from agent.runtime.followups.opening import introduce
                        text = introduce(agent, intro, text)
                    saved = await delivery.thread(push, title, text)
                await asyncio.to_thread(_written, store, run_id, now, saved)
                action = "sent" if saved else "busy"
            if action == "busy":
                return await finish("pending", "waiting for personal thread", retry_at)
            if action == "notify" and delivery.desktop:
                delivery.desktop({"type": "job_notification", "personal_result": True, "title": "个人对话有新进展",
                                  "body": "打开 Astra 查看", "job_id": push["job_id"], "run_id": run_id})
                return await finish("sent")
            return await finish("sent" if action == "sent" else "failed", "" if action == "sent" else action)
    except InstanceAlreadyRunning:
        return 0
    except Exception as exc:
        logger.warning("Personal result delivery outcome unknown: %s", type(exc).__name__)
        return await finish("failed", "outcome unknown")
