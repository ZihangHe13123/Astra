"""Explicit, merge-only recovery of rejected claims. The original pass and digests remain immutable."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
import json
import os
import sqlite3
from uuid import uuid4

from ..instance_lock import InstanceAlreadyRunning, InstanceLock
from ..token_estimator import estimate_value_tokens
from ..usage import UsagePreferences, request_cost
from .common import GRADES, SECTIONS, compact, local_day
from .losses import SourceChecks, digest_id, inventory, normalized
from .model import contains_key
from .pages import PAGE_CHARS, _leaks, address, line_grade, page_claims, render, string, version_error
from .preferences import Paused
from .prompts import RECOVERY_PROMPT
from .store import _claim, iso, page_conflict
from .writer import LIMIT, ModelFailure, StageRun, _io


def _rows(storage, job):
    with storage.repo.core_transaction(write=False) as db:
        return [dict(r) for r in db.execute("SELECT * FROM wiki_recovery_items WHERE run_id=? ORDER BY rowid", (job,))]


def latest(storage):
    with storage.repo.core_transaction(write=False) as db:
        row = db.execute("SELECT * FROM wiki_recovery_runs ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else {}


def _counts(counts):
    return "、".join(f"{key} {n}" for key, n in sorted(counts.items()) if n) or "无"


def progress(storage):
    job = latest(storage)
    if not job:
        return "暂无历史恢复任务。"
    items = _rows(storage, job["id"])
    states = Counter(i["state"] for i in items)
    reasons = Counter(i["reason"] for i in items if i["reason"])
    passes = sorted({i["pass_id"] for i in items if i["pass_id"] is not None})
    pending = [f"{i['claim_id']}@{i['page']}" for i in items if i["state"] == "retry"]
    retry = ("\n待重试 " + "、".join(pending[:30]) + ("…" if len(pending) > 30 else "")) if pending else ""
    with storage.repo.core_transaction(write=False) as db:
        row = db.execute("SELECT page,detail FROM wiki_recovery_checks WHERE run_id=? ORDER BY id DESC LIMIT 1",
                         (job["id"],)).fetchone()
    if row:
        check = json.loads(row["detail"])
        retry += (f"\n最近版本纠错 {row['page']} · 期望 v{check['expected_version']} · "
                  f"收到 {check.get('received_version', check['received_type'])} · {check['cause']} · "
                  f"{check['attempts']} 次 {check['result']}")
    return (f"恢复 #{job['id']} · {job['state']} {job['reason']} · 共 {len(items)} 条 · merge 请求 {job['requests']} 次"
            f" · {_counts(states)} · 原因 {_counts(reasons)} · 写入批次 {','.join(map(str, passes)) or '无'}{retry}")


def _selection_keys(writer):
    prefs = writer.preferences
    settings = prefs.settings()
    return tuple(s.api_key for stage in ("merge", "digest")
                 if len((s := prefs.selection(settings, stage)).api_key) >= 8)


def inspect(writer):
    return inventory(writer.storage, writer.clock(), keys=_selection_keys(writer), source_checks=SourceChecks(writer.source))


def _packet(head, entries, old):
    """Never send unrelated projects, old tool excerpts, sessions or local workspace keys."""
    page = head.metadata["page"]
    workspace = entries[0].claim.workspace
    lines = {}
    for section in SECTIONS:
        for i, line in enumerate(page[section]):
            ids = line.get("cites", [])
            if ids and all(k in old and old[k].workspace == workspace for k in ids):
                lines[f"{section}:{i}"] = {"text": line["text"], "grade": line_grade(line, old),
                                          "date": line.get("date", "")}
    # A global page can aggregate multiple workspaces. Never project its mixed summary to a single group.
    evidence = [{"id": c.id, "date": c.date, "kind": c.kind, "grade": c.grade, "subject": c.subject, "text": c.text}
                for item in entries if (c := item.claim)]
    packet = {"address": address(page), "existing": lines, "claims": evidence,
              "remaining_rendered_chars": max(0, PAGE_CHARS - len(head.content))}
    if page["scope"] == "project" or all(old[k].workspace == workspace for k in page_claims(page) if k in old):
        packet.update(title=page["title"], summary=page["summary"])
    return packet


def preview(writer, report):
    groups = list(report.groups())
    counts = report.counts
    covered = counts["covered"] + counts["recovered"]
    unavailable = len(report.losses) - counts["ready"] - covered
    settings = writer.preferences.settings()
    key = writer.preferences.model(settings, "merge")
    pricing = UsagePreferences(writer.preferences.path)
    rates = pricing.prices()
    prices = rates.get(key, rates.get(key.split("::")[-1], {}))
    total = 0.0
    cost = "未配置价格，费用未知"
    if groups and prices:
        old = {c.id: c for row in report.rows.values() for raw in json.loads(row["claims"]) if (c := _claim(raw))}
        for group in groups:
            packet = _packet(report.heads[group[0].page], group, old)
            tokens = estimate_value_tokens(RECOVERY_PROMPT) + estimate_value_tokens(compact(packet))
            amount = request_cost(prices, tokens, 32_000, 0)
            if amount is None:
                break
            total += amount
        else:
            cost = f"按估算输入、每次 32000 输出、无缓存估算 {pricing.currency()} {total:.6f}，不含纠错"
    if not groups:
        cost = "预计费用 0"
    remaining = max(0, writer.storage.available("merge", local_day(writer.clock()), LIMIT["merge"]))
    return (f"历史跳过引用 {report.attempts} 次 · 去重 ID {len(report.losses)} · 可恢复 {counts['ready']} · "
            f"已覆盖 {covered} · 不可恢复或无需重放 {unavailable}\n{_counts(counts)}\n"
            f"预计 merge 请求 {len(groups)} 次（每组至多另纠错 1 次），digest 0 次 · 今日剩余 {remaining} 次 · {cost}")


def backup(storage):
    """SQLite online backup includes committed WAL contents. Never replace an existing file."""
    path = storage.repo.path
    folder = path.parent / "wiki-backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.resolve().parent != path.parent.resolve():
        raise ValueError("不安全的备份目录。")
    dest = folder / f"memory-{uuid4().hex}.db"
    os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(dest)) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("备份校验失败。")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest


def rollback(storage, job_id, now):
    """Reverse only our own writes, in reverse commit order. A conflict aborts the entire rollback."""
    with storage.repo.core_transaction() as db:
        job = db.execute("SELECT * FROM wiki_recovery_runs WHERE id=?", (job_id,)).fetchone()
        if not job or job["state"] in ("queued", "running", "rolled_back"):
            raise ValueError("没有可回滚的恢复任务。")
        ids = [r[0] for r in db.execute("""SELECT DISTINCT pass_id FROM wiki_recovery_items
            WHERE run_id=? AND pass_id IS NOT NULL AND state!='rolled_back' ORDER BY pass_id DESC""", (job_id,))]
        for pid in ids:
            if storage.undo_in(db, pid, now):
                raise ValueError(f"批次 #{pid} 之后页面有变化，已取消整次回滚。")
        db.execute("UPDATE wiki_recovery_runs SET state='rolled_back',reason='' WHERE id=?", (job_id,))
        db.execute("UPDATE wiki_recovery_items SET state='rolled_back',reason='undo' WHERE run_id=?", (job_id,))
    return f"已回滚恢复 #{job_id} 的 {len(ids)} 个批次，原摘要状态保持不变。"


def schedule(writer, resume: bool, extra: int):
    storage = writer.storage
    current = latest(storage)
    if current.get("state") == "queued":
        return progress(storage)
    if resume:
        if current.get("state") not in {"paused", "running", "retry"}:
            return "暂无等待续跑的恢复任务。\n" + progress(storage)
    elif current.get("state") in {"paused", "running", "retry"}:
        return progress(storage) + "\n请用 /memory wiki recover resume 继续。"
    report = inspect(writer)
    todo = [i for i in report.losses.values() if i.state == "ready"]
    if not resume and not todo:
        return preview(writer, report) + "\n" + progress(storage)
    access = writer.preferences.routes()["merge"]
    now = writer.clock()
    day = local_day(now)
    with storage.repo.core_transaction() as db:
        spent = storage._meta(db, "wiki_budget:" + day, {}).get("merge", {}).get("requests", 0)
        ceiling = max(LIMIT["merge"], spent) + extra
        params = (access.key, access.previous_authorization, day, ceiling)
        if resume:
            job = current["id"]
            db.execute("""UPDATE wiki_recovery_runs SET state='queued',reason='',model=?,authorization=?,day=?,
                          ceiling=? WHERE id=?""", (*params, job))
            db.execute("""UPDATE wiki_recovery_items SET state='queued',reason='' WHERE run_id=?
                          AND state IN ('inflight','retry','queued')""", (job,))
        else:
            job = db.execute("""INSERT INTO wiki_recovery_runs(created_at,state,model,authorization,day,ceiling)
                                VALUES (?,'queued',?,?,?,?)""", (iso(now), *params)).lastrowid
            db.executemany("""INSERT INTO wiki_recovery_items(run_id,claim_id,source_pass,page,state)
                              VALUES (?,?,?,?,'queued')""", [(job, i.cid, i.origin, i.page) for i in todo])
        access.still_allowed()
    writer.next_after = writer.next_check = 0
    return f"已安排恢复 #{job}，下次空闲时只运行 merge。本次当日额外授权 {extra} 次。\n" + progress(storage)


def command(writer, args):
    if args == ["--dry-run"]:
        return preview(writer, inspect(writer)), ""
    if args == ["status"]:
        return progress(writer.storage) + "\n" + preview(writer, inspect(writer)), ""
    try:
        with InstanceLock(writer.storage.repo.path.parent / ".wiki.lock"):
            if args == ["backup"]:
                return f"备份已校验，包含完整记忆库，请妥善保管。\n{backup(writer.storage)}", ""
            if len(args) == 2 and args[0] == "rollback":
                return rollback(writer.storage, int(args[1].lstrip("#")), writer.clock()), ""
            if len(args) == 2 and args[0] == "ignore":
                job = latest(writer.storage)
                with writer.storage.repo.core_transaction() as db:
                    if not job or not db.execute("""UPDATE wiki_recovery_items SET state='ignored',reason='user'
                            WHERE run_id=? AND state='retry' AND claim_id=?""", (job["id"], args[1])).rowcount:
                        return "", "只能忽略当前恢复任务中等待重试的单条 claim。"
                    if not db.execute("""SELECT 1 FROM wiki_recovery_items WHERE run_id=?
                            AND state IN ('retry','inflight','queued')""", (job["id"],)).fetchone():
                        db.execute("UPDATE wiki_recovery_runs SET state='completed',reason='' WHERE id=?", (job["id"],))
                return progress(writer.storage), ""
            resume = args[:1] == ["resume"]
            rest = args[1:] if resume else args
            extra = 0
            if rest:
                if len(rest) != 2 or rest[0] != "--extra-requests" or not rest[1].isascii() or not rest[1].isdigit():
                    return "", "用法 /memory wiki recover [resume] [--extra-requests 1..40]"
                extra = int(rest[1])
                if not 1 <= extra <= LIMIT["merge"]:
                    return "", "单次额度扩展须在 1 到 40 次之间。"
            return schedule(writer, resume, extra), ""
    except InstanceAlreadyRunning:
        return "", "Wiki 正在运行，请等当前批次结束后再试。"
    except Paused as exc:
        return "", f"恢复暂停 · {exc}"


class RecoveryBatch:
    def __init__(self, writer, job, entries, checks, keys):
        self.writer, self.job, self.entries = writer, job, entries
        self.checks, self.keys = checks, keys
        self.page = entries[0].page
        self.claims = {item.cid: item.claim for item in entries}
        self.dispositions = {}
        self.digests = []
        self.snapshot = None

    def prepare(self, report):
        for row_id in sorted({digest_id(k) for k in self.claims}):
            row = report.rows[row_id]
            selected = [raw for raw in json.loads(row["claims"]) if raw["id"] in self.claims]
            self.digests.append({**row, "claims": compact(selected)})
        snapshot = self.writer.storage.snapshot(self.digests, only_page=self.page)
        snapshot.exclude_credentials(self.keys)
        self.snapshot = snapshot
        self.head = snapshot.heads.get(self.page)
        if (not self.head or self.head != report.heads[self.page] or snapshot.dropped
                or not page_claims(self.head.metadata["page"]) <= snapshot.wiki.claims.keys()):
            raise Paused("stale_snapshot")
        self.prior = self.head.metadata["page"]
        if render(self.prior, snapshot.wiki.claims).partition("\n出处\n")[0] != self.head.content.partition("\n出处\n")[0]:
            raise Paused("stale_snapshot")
        self.packet = _packet(self.head, self.entries, snapshot.wiki.claims)
        if _leaks(self.packet) or contains_key(self.packet, self.keys):
            raise Paused("sensitive")
        return compact(self.packet)

    def _check_sources(self):
        self.checks.validate(self.entries, {d["id"]: d for d in self.digests})
        if any(item.state != "ready" for item in self.entries):
            raise Paused("source_changed")

    def validate_in(self, db, *, full=True):
        if conflict := page_conflict(db, self.head):
            raise Paused(conflict)
        for item in self.entries:
            if not db.execute("SELECT 1 FROM wiki_recovery_items WHERE run_id=? AND claim_id=? AND state='inflight'",
                              (self.job, item.cid)).fetchone():
                raise Paused("stale_snapshot")
        # Only sends and commits need to reconcile coverage and withdrawals across all pages.
        if not full:
            self._check_sources()
            return
        report = inventory(self.writer.storage, self.writer.clock(), keys=self.keys, source_checks=self.checks,
                           only=self.claims, connection=db)
        if any(report.losses.get(item.cid) != item for item in self.entries):
            raise Paused("source_changed")

    def validate(self, *, full=True):
        with self.writer.storage.repo.core_transaction(write=False) as db:
            self.validate_in(db, full=full)

    def log_check(self, detail):
        with self.writer.storage.repo.core_transaction() as db:
            db.execute("INSERT INTO wiki_recovery_checks(run_id,page,checked_at,detail) VALUES(?,?,?,?)",
                       (self.job, self.page, iso(self.writer.clock()), compact(detail)))

    def translate(self, items):
        """Only append validated, dated history. The model never supplies a replacement for current state."""
        assert self.snapshot is not None
        if len(items) != 1 or not isinstance(items[0], dict):
            raise Paused("invalid_recovery_output")
        op = items[0]
        if (op.get("op") != "update" or op.get("page") != self.page
                or op.get("target") != address(self.prior)["target"] or version_error(op, self.prior)
                or op.keys() - {"op", "page", "version", "target", "history", "duplicates", "obsolete"}
                or any(not isinstance(op.get(k, []), list) for k in ("history", "duplicates", "obsolete"))
                or _leaks(op)):
            raise Paused("invalid_recovery_output")
        existing = self.packet["existing"]
        for pair in op.get("duplicates", []):
            if (not isinstance(pair, dict) or set(pair) != {"claim", "line"} or not isinstance(pair["line"], str)
                    or pair["line"] not in existing or not isinstance(pair["claim"], str)
                    or pair["claim"] not in self.claims or pair["claim"] in self.dispositions):
                raise Paused("invalid_duplicate")
            if GRADES.index(existing[pair["line"]]["grade"]) < GRADES.index(self.claims[pair["claim"]].grade):
                raise Paused("unverified_duplicate")
            self.dispositions[pair["claim"]] = "duplicate"
        for cid in op.get("obsolete", []):
            if not isinstance(cid, str) or cid not in self.claims or cid in self.dispositions:
                raise Paused("invalid_obsolete")
            self.dispositions[cid] = "obsolete"
        additions = []
        page = self.prior
        texts = {normalized(line["text"]) for line in existing.values()}
        for line in op.get("history", []):
            if not isinstance(line, dict) or set(line) != {"text", "date", "cites"} or not string(line["text"]):
                raise Paused("invalid_line")
            ids = line["cites"]
            if (not isinstance(ids, list) or not ids or any(not isinstance(k, str) or k not in self.claims
                    or k in self.dispositions for k in ids) or len(set(ids)) != len(ids)
                    or line["date"] != max(self.claims[k].date for k in ids)):
                raise Paused("invalid_cite")
            if normalized(line["text"]) in texts:
                self.dispositions.update(dict.fromkeys(ids, "duplicate"))
                continue
            proposed = {**page, "history": [*page["history"], *additions, line]}
            if len(render(proposed, self.snapshot.wiki.claims)) > PAGE_CHARS:
                self.dispositions.update(dict.fromkeys(ids, "page_full"))
                continue
            texts.add(normalized(line["text"]))
            additions.append(line)
            self.dispositions.update(dict.fromkeys(ids, "recovered"))
        if not additions:
            return []
        return [{"op": "update", **address(page), "summary": page["summary"], "current": page["current"],
                 "history": [*page["history"], *additions], "open": page["open"]}]

    def finish_in(self, db, pid, log):
        if pid is not None and (len(log) != 1 or "skipped" in log[0]):
            raise Paused(log[0].get("cause", log[0]["skipped"]) if log else "invalid_recovery_output")
        self._check_sources()
        for cid in self.claims:
            state = self.dispositions.get(cid, "omitted")
            reason = ""
            if state in ("omitted", "page_full"):
                reason, state = state, "retry"
            db.execute("""UPDATE wiki_recovery_items SET state=?,reason=?,pass_id=?
                WHERE run_id=? AND claim_id=? AND state='inflight'""",
                       (state, reason, pid if state != "retry" else None, self.job, cid))
        if pid is not None and "recovered" in self.dispositions.values():
            if any(self.dispositions.get(cid) in (None, "page_full") for cid in self.claims):
                db.execute("UPDATE wiki_passes SET status='partial' WHERE id=?", (pid,))

    def commit(self, operations, access, started, diagnostics):
        storage = self.writer.storage
        if not operations:
            with storage.repo.core_transaction() as db:
                self.validate_in(db)
                self.finish_in(db, None, [])
                access.still_allowed()
            return {}
        _, log = storage.apply_pass(self.snapshot, self.digests, operations, model=access.key, started=started,
                                    finished=self.writer.clock(), still_allowed=access.still_allowed,
                                    diagnostics=diagnostics, recovery=self)
        return {self.page: (log[0]["title"], "改")}


def _state(storage, job, state, reason=""):
    with storage.repo.core_transaction() as db:
        if state == "paused":
            db.execute("""UPDATE wiki_recovery_items SET state='retry',reason=?
                          WHERE run_id=? AND state='inflight'""", (reason, job))
        db.execute("UPDATE wiki_recovery_runs SET state=?,reason=? WHERE id=?", (state, reason, job))


def _claim_next(writer, job, keys, checks):
    storage = writer.storage
    waiting = {item["claim_id"]: item for item in _rows(storage, job) if item["state"] == "queued"}
    if not waiting:
        return None
    report = inventory(storage, writer.clock(), keys=keys, only=waiting)
    group = next(report.groups(), [])
    checks.validate(group, report.rows)
    with storage.repo.core_transaction() as db:
        for cid, saved in waiting.items():
            live = report.losses.get(cid)
            if not live or live.page != saved["page"] or live.origin != saved["source_pass"]:
                state = "withdrawn"
            else:
                state = live.state
            if state != "ready":
                db.execute("UPDATE wiki_recovery_items SET state=?,reason=? WHERE run_id=? AND claim_id=?",
                           (state, state, job, cid))
        entries = [i for i in group if i.state == "ready" and i.page == waiting[i.cid]["page"]
                   and i.origin == waiting[i.cid]["source_pass"]]
        if not entries:
            return False
        db.executemany("""UPDATE wiki_recovery_items SET state='inflight',attempts=attempts+1
                          WHERE run_id=? AND claim_id=? AND state='queued'""", [(job, i.cid) for i in entries])
    batch = RecoveryBatch(writer, job, entries, checks, keys)
    return batch, batch.prepare(report)


async def run_queued(writer, job, generation):
    """Called under the same process lock as ordinary consolidation. No automatic replay after interruption."""
    storage, jid = writer.storage, job["id"]
    await _io(_state, storage, jid, "running")
    changed = {}
    try:
        routes = await _io(writer.preferences.routes)
        access = routes["merge"]
        if access.previous_authorization != job["authorization"]:
            raise Paused("authorization_changed")
        run = StageRun(access, routes["digest"].route, "", recovery_id=jid)
        checks = SourceChecks(writer.source)
        while True:
            if writer.busy or writer._busy_generation != generation:
                raise Paused("busy")
            await _io(access.still_allowed)
            _, keys = await _io(run.credentials)
            selected = await _io(_claim_next, writer, jid, keys, checks)
            if selected is None:
                break
            if selected is False:
                continue
            batch, text = selected

            def guard(sending, batch=batch):
                if writer.preferences.routes()["merge"].previous_authorization != job["authorization"]:
                    raise Paused("authorization_changed")
                batch.validate(full=sending)

            run.recovery_check = guard
            started = writer.clock()
            reply = await writer._ask("merge", run, RECOVERY_PROMPT, text, "operations", single=True)
            if reply.dropped:
                raise Paused("sensitive")
            if len(reply.items) != 1 or not isinstance(reply.items[0], dict) or reply.items[0].get("op") != "update":
                raise Paused("invalid_recovery_output")
            diagnostics = await writer._confirm_versions(run, batch.snapshot, reply.items)
            if diagnostics:
                await _io(batch.log_check, diagnostics[0])
                if diagnostics[0]["result"] != "confirmed":
                    raise Paused("merge_daily_limit" if diagnostics[0]["result"] == "quota" else diagnostics[0]["cause"])
            operations = await _io(batch.translate, reply.items)
            changed.update(await _io(batch.commit, operations, access, started, diagnostics))
        remaining = await _io(_rows, storage, jid)
        await _io(_state, storage, jid, "retry" if any(i["state"] == "retry" for i in remaining) else "completed")
    except asyncio.CancelledError:
        await _io(_state, storage, jid, "paused", "interrupted")
        raise
    except (Paused, ModelFailure) as exc:
        reason = str(exc) if isinstance(exc, Paused) else (
            "invalid_output" if exc.invalid else "http_" + str(exc.http) if exc.http else "transport_error")
        await _io(_state, storage, jid, "paused", reason)
        writer.pause = reason
    except Exception as exc:
        await _io(_state, storage, jid, "paused", type(exc).__name__)
        writer.pause = type(exc).__name__
    finally:
        writer._notify_pages(changed)
