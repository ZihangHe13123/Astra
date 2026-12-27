"""Local, per-user-message audit of the digest input, independent of page selection."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import closing
import sqlite3

from ..conversation_branches import ConversationBranches
from ..message_source import PERSON_WITHIN_TURN
from ..session_recall import turn_receipts
from .common import ARCHIVE_SKEW, compact
from .history import body, kind, timestamp

WINDOW = 7 * 86400
IDLE_SECONDS = 1800
# Each receipt binds an exact row in one archive. No message text is copied to the ledger.
MISSED, UNCERTAIN, SENT, CITED = range(4)
EXCLUDED = -1


def _matches(times, stamp, skew):
    return bisect_right(times, stamp + skew) - bisect_left(times, stamp - skew)


def _classify(rows, records):
    """Exclude a delivery or pre-scan undo only if its exact text identifies one row both ways."""
    journal = defaultdict(list)
    excluded = defaultdict(list)
    for entry in records:
        message = entry.msg
        if message.get("role") != "user" or (at := timestamp(message)) is None:
            continue
        text = body(message)
        journal[text].append(at)
        if entry.undone or (kind(message) != "owner" and message.get("provenance") not in PERSON_WITHIN_TURN):
            excluded[text].append(at)

    outcomes = {}
    archive = defaultdict(list)
    for mid, stamp, text in rows:
        outcomes[mid] = MISSED
        if text in excluded:
            archive[text].append((mid, stamp))
    for text, entries in archive.items():
        # Real user messages compete for the same rows. Never remove a row
        # from the denominator by choosing the closest of several matches.
        times = sorted(stamp for _, stamp in entries)
        observed = sorted(journal[text])
        hidden = sorted(excluded[text])
        for mid, stamp in entries:
            # Exact unique times disambiguate repeated deliveries. For two
            # independently sampled clocks require a unique pair in both directions.
            if _matches(hidden, stamp, 0) and _matches(observed, stamp, 0) == _matches(times, stamp, 0) == 1:
                outcomes[mid] = EXCLUDED
                continue
            if not _matches(hidden, stamp, ARCHIVE_SKEW):
                continue
            at = hidden[bisect_left(hidden, stamp - ARCHIVE_SKEW)]
            unique = _matches(observed, stamp, ARCHIVE_SKEW) == _matches(times, at, ARCHIVE_SKEW) == 1
            outcomes[mid] = EXCLUDED if unique else UNCERTAIN
    return outcomes


def candidates(db, candidate, cursor, now, records, *, complete):
    """Compare with the archive independently of the replay's selected messages.

    For an old checkpoint we can verify newly submitted messages, but not retrospectively
    declare that historical ones were missed. A partial prefix cannot close the window.
    """
    previous = cursor.checkpoint.get("input_through")
    if not complete:
        return {}, previous
    rows = db.execute(
        "SELECT id,timestamp,content FROM messages WHERE session_id=? AND role='user' AND id>? AND timestamp BETWEEN ? AND ?",
        (candidate.session_id, previous or 0, now - WINDOW, now - IDLE_SECONDS),
    )
    outcomes = _classify(rows, records)
    through = max(outcomes, default=previous or 0)
    if cursor.row_id and previous is None:
        return {}, through
    receipts = turn_receipts(db, outcomes, scope=candidate.key)
    return {proof: (outcomes[mid], False) for mid, proof in receipts.items()}, through


def published_inputs(batch, batches, unverified):
    """A valid empty answer covers its actual input. A cursor or unrelated reply does not."""
    records = batch.expected.copy()
    for index, (part, (claims, _, _, disposition)) in enumerate(zip(batch.inputs, batches)):
        cited = {ref.short for claim in claims for ref in claim.refs}
        for short in part.ids:
            if not short.startswith("u"):
                continue
            evidence = batch.session.clean.evidence[short]
            if not evidence.ref or not evidence.ref.startswith("archive:"):
                continue
            proof = batch.receipts.get(int(evidence.ref[8:]))
            if not proof:
                continue
            if str(index) in unverified:
                outcome = UNCERTAIN
            elif disposition:
                # A twice-rejected block may not have reached the model at all.
                outcome = MISSED if disposition == "skipped_credential" else UNCERTAIN
            else:
                outcome = CITED if short in cited else SENT
            records[proof] = (outcome, outcome >= SENT and short in batch.session.clean.clipped_users)
    return records


def record(db, records, stamp):
    if not records:
        return
    db.executemany(
        "INSERT INTO wiki_input_receipts(receipt, outcome, clipped, observed) VALUES(?,?,?,?) "
        "ON CONFLICT(receipt) DO UPDATE SET outcome=max(outcome,excluded.outcome), "
        "clipped=max(clipped,excluded.clipped), observed=excluded.observed",
        ((proof, outcome, clipped, stamp) for proof, (outcome, clipped) in records.items()),
    )
    db.execute("DELETE FROM wiki_input_receipts WHERE observed<?", (stamp - WINDOW,))


def _counts(source, now):
    with closing(source._archive()) as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT m.id,coalesce(nullif(s.source_session_key,''),s.id),m.timestamp,coalesce(length(trim(m.content)),0) "
            "FROM messages m JOIN sessions s ON s.id=m.session_id "
            "WHERE m.role='user' AND m.timestamp BETWEEN ? AND ?",
            (now - WINDOW, now),
        ).fetchall()
        proofs = turn_receipts(db, [r[0] for r in rows])
    with source.storage.repo.core_transaction(write=False) as db:
        receipts = _outcomes(db, proofs)
    states = {key: state["branch"] for key, state in source.storage.observations().items()}
    return _group(source, now, rows, proofs, receipts, states)


def _outcomes(db, proofs):
    return {
        r[0]: (r[1], r[2])
        for r in db.execute(
            "SELECT receipt,outcome,clipped FROM wiki_input_receipts "
            "WHERE receipt IN (SELECT value FROM json_each(?))",
            (compact(list(proofs.values())),),
        )
    }


def diagnostic_inputs(source, now, archive, memory):
    """Never infer a delivery from an absent archive proof or a missing receipt."""
    has_proofs = archive.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wiki_input_proofs'").fetchone()
    projection = "p.has_text,p.receipt" if has_proofs else "NULL,NULL"
    join = (
        "LEFT JOIN wiki_input_proofs p ON p.message_id=m.id "
        "AND p.archive_id=(SELECT value FROM recall_meta WHERE key='archive_id') "
        "AND p.source_key=coalesce(s.source_session_key,s.id) "
    ) if has_proofs else ""
    data = archive.execute(
        "SELECT m.id,coalesce(nullif(s.source_session_key,''),s.id),m.timestamp," + projection +
        " FROM messages m JOIN sessions s ON s.id=m.session_id " + join +
        "WHERE m.role='user' AND m.timestamp BETWEEN ? AND ?", (now - WINDOW, now),
    ).fetchall()
    proofs = {row[0]: row[4] for row in data if row[4]}
    receipts = _outcomes(memory, proofs) if proofs else {}
    states = dict(memory.execute("SELECT session_key,branch FROM wiki_session_work"))
    groups = _group(source, now, (r[:4] for r in data), proofs, receipts, states, diagnostic=True)
    return _lines(groups, diagnostic=True)


def _group(source, now, rows, proofs, receipts, states, *, diagnostic=False):
    from .source import eligible_key

    groups = {name: Counter() for name in ("个人", "微信", "工作")}
    files = {}
    for mid, key, ts, size in rows:
        label = "个人" if key == "personal" else "微信" if key.startswith("channel_weixin_private_") else "工作"
        counts = groups[label]
        if size == 0 or not eligible_key(key):
            counts["excluded"] += 1
            continue
        if key not in files:
            path = source.directory / (key + ".json")
            branch = states.get(key, "main")
            try:
                files[key] = source._stamp(path, ConversationBranches(path), branch, strict=diagnostic)
            except (OSError, ValueError, RuntimeError):
                if not diagnostic:
                    raise
                files[key] = ("", 0, False)
        _, modified, exists = files[key]
        if not exists:
            counts["unavailable" if diagnostic else "excluded"] += 1
            continue
        found = receipts.get(proofs.get(mid))
        if not found and now - max(ts, modified) < IDLE_SECONDS:
            counts["pending"] += 1
            continue
        if diagnostic and not found:
            counts["no_receipt" if mid in proofs else "no_proof"] += 1
            continue
        outcome, clipped = found or (UNCERTAIN, 0)
        if outcome == EXCLUDED:
            counts["excluded"] += 1
            continue
        counts[outcome] += 1
        counts["clipped"] += clipped
    return groups


def describe_inputs(source, now):
    if not source.archive.is_file():
        return ["Wiki 输入覆盖 · 暂无会话存档"]
    try:
        groups = _counts(source, now)
    except (OSError, ValueError, sqlite3.Error):
        return ["Wiki 输入覆盖 · 暂时无法核对"]
    return _lines(groups)


def _lines(groups, *, diagnostic=False):
    lines = []
    for label, c in groups.items():
        sent = c[SENT] + c[CITED]
        # Splitting incomplete observations must not inflate the coverage rate.
        total = sent + c[MISSED] + c[UNCERTAIN] + c["no_proof"] + c["no_receipt"] + c["unavailable"]
        if not total and not c["excluded"] and not c["pending"]:
            continue
        rate = f"{sent}/{total}" if total else "暂无到期消息"
        lines.append(
            f"Wiki 输入覆盖 · {label} · 近 7 天 {rate} · 已引用 {c[CITED]} · 送达未引用 {c[SENT]}"
            f" · 未送达 {c[MISSED]} · 无法判断 {c[UNCERTAIN]} · 截断 {c['clipped']}"
            f" · 未到期 {c['pending']} · 排除 {c['excluded']}"
        )
        if diagnostic:
            lines[-1] += (
                f" · 无历史凭据 {c['no_proof']} · 无送达回执 {c['no_receipt']} · 数据源不可用 {c['unavailable']}"
            )
    return lines or ["Wiki 输入覆盖 · 近 7 天无到期消息"]
