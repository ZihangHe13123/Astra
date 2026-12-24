"""Fixed metadata projections for the user-only /memory diagnostics command."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from itertools import groupby
import json
import sqlite3
from pathlib import Path

from agent.runtime import approval_inbox, auto_authorization
from agent.runtime.paths import sessions_dir
from agent.runtime.session_recall import configured_session_recall_path
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skill_provenance import skill_scope
from agent.runtime.skills import BUILTIN_SKILL_NAMES, SkillStore
from agent.runtime.sqlite_snapshot import preview_sqlite
from agent.runtime.task_store import task_db_path
from agent.runtime.wiki import input_coverage
from agent.runtime.wiki.clean import Evidence
from agent.runtime.wiki.evidence import evidence_day
from agent.runtime.wiki.pages import claim_evidence
from agent.runtime.wiki.source import SessionSource
from agent.runtime.wiki.store import WikiStore, forgotten_refs, valid_source


@contextmanager
def _journal_reader(path: Path):
    """Short SQLite snapshots for the large, concurrently appended task and session logs."""
    wal, shm, journal = (path.with_name(path.name + s) for s in ("-wal", "-shm", "-journal"))
    before = path.stat()
    if journal.exists() and journal.stat().st_size:
        raise sqlite3.OperationalError("rollback journal in use")
    live = wal.exists() and wal.stat().st_size > 0
    if live and (not shm.is_file() or not shm.stat().st_size):
        raise sqlite3.OperationalError("incomplete WAL set")
    # immutable would silently discard committed WAL frames. Only attach a live log
    # with its existing shared-memory index. SQLite manages the transient reader marks.
    flags = "mode=ro" if live else "mode=ro&immutable=1"
    with closing(sqlite3.connect(path.as_uri() + "?" + flags, uri=True, timeout=0.25)) as db:
        yield db
        after = path.stat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise sqlite3.OperationalError("journal replaced")
        if not live and (
            (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or any(p.exists() and p.stat().st_size for p in (wal, journal))
        ):
            raise sqlite3.OperationalError("closed journal changed")


@contextmanager
def _reader(path: Path, *, journal=False):
    path = path.absolute()
    if any(path.with_name(path.name + s).is_symlink() for s in ("", "-wal", "-shm", "-journal")):
        raise ValueError("unsafe snapshot")
    with _journal_reader(path) if journal else preview_sqlite(path) as db:
        if db is None:
            raise FileNotFoundError
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        yield db


def _section(label, render):
    # No exception text, paths, raw reason codes or stored display strings.
    try:
        return render()
    except FileNotFoundError:
        return [f"{label} · 暂无数据源"]
    except (OSError, RuntimeError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return [f"{label} · 暂时无法核对"]


def _dreaming(db, days):
    pending = db.execute("SELECT count(*) FROM memory_proposals WHERE status='pending'").fetchone()[0]
    start = db.execute("SELECT min(day) FROM memory_review_counts").fetchone()[0]
    if not start:
        return [f"Dreaming · 暂无计数凭据 · 当前待处理 {pending}"]
    by_source = defaultdict(Counter)
    for source, metric, total in db.execute(
        "SELECT source,metric,sum(total) FROM memory_review_counts WHERE day BETWEEN ? AND ? GROUP BY source,metric",
        days,
    ):
        if type(total) is not int or total < 0:
            raise ValueError
        by_source[source][metric] = total
    lines = [f"Dreaming · 计数始于 {date.fromisoformat(start).isoformat()} · 请求含重试"]
    for source, label in (("background", "后台"), ("manual", "手动"), ("standing", "常驻复查")):
        c = by_source[source]
        lines.append(
            f"{label} · 触发 {c['triggered']} · 请求 {c['requests']} · 重试 {c['retries']}"
            f" · 空提案 {c['empty']} · 解析失败 {c['invalid']} · 去重 {c['duplicates']}"
            f" · 其他过滤 {c['filtered']} · 有效提案 {c['valid']} · 拦下旧说法 {c['retired']} · 未达门槛 {c['below']} · 未能发起 {c['unrouted']}"
        )
    decisions = by_source["decision"]
    lines.append(f"自动采纳 {decisions['automatic']} · 手动采纳 {decisions['manual']} · 当前待处理 {pending}")
    return lines


def _dates(db):
    # Never materialize claim text or excerpts. Reuse the merge reader's source
    # validation and selection, using the stored date only for comparison.
    forgotten = forgotten_refs(db)
    counts = Counter()
    rows = db.execute("""
        SELECT d.id, c.key, json_extract(c.value,'$.date'), d.session_key, json_extract(c.value,'$.session'),
               json_extract(r.value,'$.short'), json_extract(r.value,'$.grade'),
               CASE WHEN json_type(r.value,'$.ts') IN ('integer','real') THEN json_extract(r.value,'$.ts') END,
               json_extract(r.value,'$.ref')
        FROM wiki_digests d, json_each(d.claims) c, json_each(c.value,'$.refs') r
        WHERE d.status IN ('pending','merged') AND json_array_length(c.value,'$.refs')>1 ORDER BY d.id,c.key
    """)
    for _, group in groupby(rows, lambda row: row[:2]):
        data = list(group)
        saved, origin, session = data[0][2:5]
        refs = [Evidence(row[5], row[6], row[7], row[8], "") for row in data]
        if origin != session or any(
            not valid_source(r, session) or r.ref in forgotten or (r.ref or "").removeprefix("archive:") in forgotten
            for r in refs
        ):
            counts["unknown"] += 1
            continue
        selected = claim_evidence(refs)
        try:
            stored_day = date.fromisoformat(saved).isoformat()
        except (ValueError, TypeError):
            stored_day = ""
        if not selected or not selected.ts or not stored_day:
            counts["unknown"] += 1
            continue
        day = evidence_day(selected.ts)
        counts["checked"] += 1
        counts["mismatch"] += int(day != stored_day)
        latest = max(r.ts for r in refs if r.ts is not None and evidence_day(r.ts))
        if latest > selected.ts:
            counts["same" if day == evidence_day(latest) else "cross"] += 1
        elif len({r.ref for r in refs if r.ts == latest}) > 1:
            counts["tie"] += 1
    return [
        f"Wiki 证据 · 全部多来源说法 · 已核对 {counts['checked']} · 存档日期错配 {counts['mismatch']}"
        f" · 低等级更晚同日 {counts['same']} · 跨日 {counts['cross']} · 同刻并列 {counts['tie']}"
        f" · 无法核对 {counts['unknown']}"
    ]


def _coverage(store, db, now):
    path = configured_session_recall_path()
    source = SessionSource(sessions_dir(), path, WikiStore(store.record_store))
    try:
        with _reader(path, journal=True) as archive:
            return input_coverage.diagnostic_inputs(source, now.timestamp(), archive, db)
    except (OSError, sqlite3.Error, ValueError):
        return ["Wiki 输入覆盖 · 数据源不可用"]


def _direct_reads(skills, scope):
    ledger = LearnedSkills(skills, recover=False)
    path = ledger._state_path(ledger.home / "usage.json")
    # Project just the counters. Never deserialize flags, issue notes or other scopes.
    raw = path.read_bytes()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        key = '$.scopes."' + scope + '"'
        schema, scopes, kind = db.execute(
            "SELECT json_extract(doc,'$.schema'),json_type(doc,'$.scopes'),json_type(doc,?) "
            "FROM (SELECT cast(? AS text) doc)",
            (key, raw),
        ).fetchone()
        if schema != 1 or scopes != "object" or kind not in (None, "object"):
            raise ValueError
        if kind is None:
            return None, "直接读取 · 暂无当前工作区记录"
        rows = db.execute(
            """
            SELECT json_extract(value,'$.reads'), json_extract(value,'$.main_reads'),
                   json_extract(value,'$.attachment_reads'), json_extract(value,'$.manual_reads'),
                   json_extract(value,'$.view_reads'), date(json_extract(value,'$.tracking_since'),'localtime'), type
            FROM json_each(cast(? AS text),?)
        """,
            (raw, key),
        ).fetchall()
    totals = Counter()
    starts = []
    for *values, start, kind in rows:
        if kind != "object" or any(v is not None and (type(v) is not int or v < 0) for v in values):
            raise ValueError
        reads, main, attachment, manual, view = (v or 0 for v in values)
        if main + attachment > reads or manual + view > reads:
            raise ValueError
        totals.update(total=reads, main=main, attachment=attachment, manual=manual, view=view)
        if reads:
            starts.append(start)
    since = min(starts) if starts and all(starts) else "未知"
    unknown = totals["total"] - totals["main"] - totals["attachment"]
    return totals["total"], (
        f"直接读取 · 累计 {totals['total']} · 最早跟踪日 {since} · 主文件 {totals['main']}"
        f" · 附件 {totals['attachment']} · 旧记录未分文件 {unknown} · 主动查看 {totals['manual']}"
        f" · 非任务调用 {totals['view']}"
    )


def _task_reads(identity, days):
    # Builtins omit the stamp. Use only the host event's structured name to
    # distinguish them. Never infer provenance from a skill's returned text.
    with _reader(task_db_path(), journal=True) as db:
        rows = db.execute(
            """
            WITH receipts AS (
                SELECT run_id,id,finished_at,CASE WHEN json_valid(output_json) THEN output_json END AS doc
                FROM steps WHERE name='skill_view' AND kind='tool' AND status='completed' AND finished_at IS NOT NULL
            ), stamps AS (
                SELECT run_id, coalesce(nullif(json_extract(doc,'$.id'),''),id) AS call,
                       json_extract(doc,'$._skill_read.library') AS library,
                       json_extract(doc,'$._skill_read.scope') AS scope,
                       CASE WHEN json_type(doc,'$._skill_read') IS NULL
                            THEN lower(trim(json_extract(doc,'$.args.name')))
                            ELSE json_extract(doc,'$._skill_read.name') END AS skill,
                       json_extract(doc,'$._skill_read.file') AS file,
                       json_extract(doc,'$._skill_read.version') AS version, finished_at
                FROM receipts
            ), dedup AS (
                SELECT CASE WHEN scope IS NULL AND library IS NULL AND skill IN (SELECT value FROM json_each(?))
                            THEN 'builtin'
                    WHEN scope IS NULL OR library IS NULL OR NOT coalesce(
                    length(scope)=64 AND length(library)=16 AND length(skill)>0 AND length(file)>0
                    AND length(version)=64 AND version NOT GLOB '*[^0-9a-f]*',0) THEN 'unknown'
                    WHEN scope=? AND library=? THEN iif(file='SKILL.md','main','attachment') END AS part,
                    date(min(julianday(finished_at)),'localtime') AS day
                FROM stamps GROUP BY run_id,call,library,scope,skill,file,version
            )
            SELECT part,count(*),sum(iif(day BETWEEN ? AND ?,1,0)) FROM dedup WHERE part IS NOT NULL GROUP BY part
        """,
            (json.dumps(sorted(BUILTIN_SKILL_NAMES)), identity["scope"], identity["library"], *days),
        )
        total, recent = Counter(), Counter()
        for part, n, current in rows:
            total[part], recent[part] = n, current
    return total["main"] + total["attachment"], (
        f"任务回执 · 累计主文件 {total['main']} · 附件 {total['attachment']}"
        f" · 窗口内主文件 {recent['main']} · 附件 {recent['attachment']} · 全库无归属凭据 {total['unknown']}（未计入）"
        f" · 全库内置 {total['builtin']}（未计入）"
    )


def _skills(skills, workspace, days):
    if not skills.can_read(workspace):
        return ["技能读取 · 当前工作区不可用"]
    identity = skill_scope(skills.root, workspace)
    totals = []

    def collect(fn, *args):
        n, text = fn(*args)
        if n is not None:
            totals.append(n)
        return [text]

    direct = _section("直接读取", lambda: collect(_direct_reads, skills, identity["scope"]))
    tasks = _section("任务回执", lambda: collect(_task_reads, identity, days))
    caption = f"可归属累计 {sum(totals)}" if len(totals) == 2 else "来源不全，未合计"
    return [f"技能读取 · 当前库和工作区 · {caption}", *direct, *tasks]


def _approvals(days):
    counts, checks, shadow = Counter(), Counter(), Counter()
    dispatched = 0
    with _reader(approval_inbox.approval_db_path()) as db:
        for code, sent, decision, n in db.execute(
            """
                SELECT card_reason, coalesce(sent_at,'')!='', model_decision, count(DISTINCT request_id)
                FROM auto_review_shadow JOIN approval_requests USING(request_id)
                WHERE mode='auto' AND applied='auto_denied' AND state='denied' AND decision_source='auto_deny'
                    AND date(completed_at,'localtime') BETWEEN ? AND ?
                GROUP BY 1,2,3""",
            days,
        ):
            # Only unseen_code can put an audit prediction on the host's
            # refusal row. Policy checks can also veto a completed review.
            audit_only = code == "unseen_code"
            if audit_only:
                if sent:
                    shadow["sent"] += n
                if decision in ("allow", "deny"):
                    shadow[decision] += n
                elif sent:
                    shadow["unknown"] += n
            if audit_only or not sent:
                stage = "本地拦截"
            else:
                dispatched += n
                stage = {"deny": "模型拒绝", "allow": "模型允许后拒绝"}.get(decision, "无法裁决")
            safe = code if code in auto_authorization._DENIAL_COPY or code == "reviewer_allow" else "其他"
            counts[stage, safe] += n
        for reason, n in db.execute(
            "SELECT reason,sum(total) FROM review_local_checks WHERE day BETWEEN ? AND ? GROUP BY reason",
            days,
        ):
            if reason in approval_inbox.LOCAL_CHECKS and type(n) is int and n >= 0:
                checks[reason] += n
    lines = [f"自动审查 · 已完成自动拒绝 {sum(counts.values())} · 其中有送审记录 {dispatched}（仅正式审查）"]
    for stage in ("本地拦截", "模型拒绝", "无法裁决", "模型允许后拒绝"):
        codes = [f"{code} {n}" for (key, code), n in sorted(counts.items()) if key == stage]
        lines.append(stage + " · " + (" · ".join(codes) if codes else "0"))
    lines.append(
        f"影子评审 · 送审 {shadow['sent']} · 预测允许 {shadow['allow']} · 预测拒绝 {shadow['deny']}"
        f" · 无结论 {shadow['unknown']}（未计入正式送审）"
    )
    lines.append(
        f"本地预检 {sum(checks.values())}（未计入）" + "".join(f" · {code} {n}" for code, n in sorted(checks.items()))
    )
    return lines


def describe(store, skills=None, workspace=None) -> str:
    now = datetime.now()
    days = ((now.date() - timedelta(days=6)).isoformat(), now.date().isoformat())
    lines = [f"本机诊断 · {days[0]} 至 {days[1]} · 本地日历日，Wiki 输入覆盖按滚动 168 小时，累计项另标"]

    def memory():
        with _reader(store.path) as db:
            return [
                *_section("Dreaming", lambda: _dreaming(db, days)),
                *_section("Wiki 证据", lambda: _dates(db)),
                *_section("Wiki 输入覆盖", lambda: _coverage(store, db, now)),
            ]

    lines.extend(_section("Dreaming 与 Wiki", memory))
    lines.extend(_section("技能读取", lambda: _skills(skills or SkillStore(), workspace or Path.cwd(), days)))
    lines.extend(_section("自动审查", lambda: _approvals(days)))
    return "\n".join(lines)
