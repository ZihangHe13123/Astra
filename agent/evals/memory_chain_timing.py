"""Measure ChainReader on paired, synthetic SQLite databases at production read budgets."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter_ns

import numpy as np

from agent.evals.memory.isolation import isolated_state
from agent.runtime.context_index.memory_chains import ChainReader, ChainResult
from agent.runtime.context_index.workspace import resolve_workspace
from agent.runtime.memory_records import MemoryRecordRepository
from agent.runtime.session_recall import SessionRecall

SEED = 20261130
SESSION_COUNT = 2_000
SESSION_LENGTH = 50
CHAIN_COUNT = 200
WARMUP = 20
MEASURED = 300
SCALES = (1_000, 10_000, 50_000, 200_000)
BUDGETS = ((6, 30), (21, 50))
INDEX = "idx_memory_records_source_message"
ROOT_SQL = (
    "SELECT * FROM memory_records WHERE kind != 'page' AND source_message_id <> '' "
    "AND source_message_id IN (SELECT value FROM json_each(?)) ORDER BY id"
)
ARCHIVE_START = datetime(2025, 1, 1, tzinfo=UTC)


def create_archive(path: Path) -> dict[int, str]:
    """Populate the SessionRecall schema, including the normal archive search indexes."""
    with closing(SessionRecall(path)) as archive:
        archive.init_db()
        db = archive._get_conn()
        # Keep fixture insertion outside timings and avoid a separate commit per message.
        for i in range(SESSION_COUNT):
            key = f"synthetic-session-{i}"
            sid = archive.get_or_create_session(key, title=f"Workshop log {i}")
            start = ARCHIVE_START.timestamp() + i * SESSION_LENGTH
            with db:
                db.executemany(
                    "INSERT INTO messages (session_id, role, content, timestamp, msg_index) VALUES (?,?,?,?,?)",
                    (
                        (sid, "assistant" if j % 2 else "user", f"Workshop {i}, entry {j}.", start + j, j + 1)
                        for j in range(SESSION_LENGTH)
                    ),
                )
                db.execute("UPDATE sessions SET message_count=?, started_at=? WHERE id=?", (SESSION_LENGTH, start, sid))
        while archive._index_cjk_pairs(db, 2000):
            pass
        users = dict(
            db.execute(
                "SELECT m.id, s.source_session_key FROM messages m JOIN sessions s ON m.session_id=s.id "
                "WHERE m.role='user' ORDER BY m.id"
            )
        )
        if db.execute("SELECT count(*) FROM messages").fetchone()[0] != SESSION_COUNT * SESSION_LENGTH:
            raise RuntimeError("Incomplete synthetic archive")
        return users


def create_memory(path: Path, scale: int, users: dict[int, str], roots: list[int]) -> None:
    repo = MemoryRecordRepository(path)
    rng = random.Random(SEED)
    pool = list(users)
    linked = scale * 3 // 5
    stamp = datetime(2025, 5, 1, tzinfo=UTC).isoformat()

    def records():
        for i in range(scale):
            # Distribute the linked fraction throughout the table; sample its user anchors with replacement.
            mid = rng.choice(pool) if i * 3 // 5 < (i + 1) * 3 // 5 else None
            yield (
                f"{i:032x}",
                f"The packing label for fixture {i} was filed.",
                users[mid] if mid is not None else "",
                f"archive:{mid}" if mid is not None else "",
                stamp,
                stamp,
                stamp,
            )

    with repo._connection() as db:
        db.executemany(
            "INSERT INTO memory_records(id,kind,content,source_session_id,source_message_id,created_at,"
            "last_confirmed_at,valid_from,confidence,salience,status) VALUES (?,'user_fact',?,?,?,?,?,?,1,0.5,'active')",
            records(),
        )
        if tuple(db.execute("SELECT count(*),sum(source_message_id<>'') FROM memory_records WHERE kind != 'page'").fetchone()) != (
            scale,
            linked,
        ):
            raise RuntimeError("Unexpected number of base records or archive links")
    for mid in roots:
        root = repo.add(
            kind="user_fact",
            content=f"Cabinet for batch {mid} is ochre.",
            source_session_id=users[mid],
            source_message_id=f"archive:{mid}",
        )
        repo.supersede(
            root.record_id,
            content=f"Cabinet for batch {mid} is indigo.",
            source_session_id=users[mid + 2],
            source_message_id=f"archive:{mid + 2}",
        )


def unindexed_copy(indexed: Path, copy: Path) -> None:
    with closing(sqlite3.connect(indexed)) as original, closing(sqlite3.connect(copy)) as db:
        original.backup(db)
        db.execute(f"DROP INDEX {INDEX}")
        db.commit()


def root_plan(path: Path, ids: list[int]) -> list[str]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return [
            row[3] for row in db.execute("EXPLAIN QUERY PLAN " + ROOT_SQL, (json.dumps([f"archive:{i}" for i in ids]),))
        ]


def batches(roots: list[int], others: list[int], width: int) -> list[list[int]]:
    rng = random.Random(SEED + width)
    draws = []
    for i in range(WARMUP + MEASURED):
        # Balance an odd width across consecutive requests; warmup and measured counts are both even.
        count = (width + i % 2) // 2
        ids = rng.sample(roots, count) + rng.sample(others, width - count)
        rng.shuffle(ids)
        draws.append(ids)
    return draws


@dataclass
class Sample:
    milliseconds: float
    result: ChainResult


def measure(reader: ChainReader, requests: list[list[int]], budget: int, threads: int) -> list[Sample]:
    start_wave = Barrier(threads) if threads > 1 else None

    def call(ids: list[int]) -> Sample:
        if start_wave is not None:
            start_wave.wait()
        start = perf_counter_ns()
        result = reader.resolve(ids, budget)
        return Sample((perf_counter_ns() - start) / 1_000_000, result)

    if threads == 1:
        return [call(ids) for ids in requests][WARMUP:]
    # Each wave of four completes before the next one starts. Neither queue time nor
    # synchronization is inside the resolve timer. Warmup ends on a wave boundary.
    samples = []
    with ThreadPoolExecutor(max_workers=threads) as pool:
        for i in range(0, len(requests), threads):
            samples.extend(pool.map(call, requests[i : i + threads]))
    return samples[WARMUP:]


def summarize(samples: list[Sample]) -> dict:
    ms = [s.milliseconds for s in samples]
    return {
        "calls": len(ms),
        "ms": {key: float(np.percentile(ms, q)) for key, q in (("p50", 50), ("p95", 95), ("p99", 99), ("max", 100))},
        "deadline": sum(bool(s.result.counts["deadline"]) for s in samples),
    }


def compare(indexed: list[Sample], plain: list[Sample], requests: list[list[int]], roots: set[int]) -> dict:
    mismatches = deadline_pairs = mismatches_with_deadline = unexpected_results = 0
    for a, b, ids in zip(indexed, plain, requests, strict=True):
        deadline = bool(a.result.counts["deadline"] or b.result.counts["deadline"])
        different = a.result.notes != b.result.notes
        mismatches += different
        deadline_pairs += deadline
        mismatches_with_deadline += different and deadline
        for result in (a.result, b.result):
            if result.counts["deadline"]:
                unexpected_results += bool(result.notes)
            else:
                wanted = roots.intersection(ids)
                unexpected_results += result.notes.keys() != wanted or any(
                    len(notes) != 1 or notes[0].change != "revised" for notes in result.notes.values()
                )
    return {
        "pairs": len(indexed),
        "note_mismatches": mismatches,
        "deadline_pairs": deadline_pairs,
        "mismatches_with_deadline": mismatches_with_deadline,
        "nondeadline_mismatches": mismatches - mismatches_with_deadline,
        "unexpected_results": unexpected_results,
    }


def benchmark(root: Path) -> dict:
    report = {
        "seed": SEED,
        "sessions": SESSION_COUNT,
        "messages": SESSION_COUNT * SESSION_LENGTH,
        "revision_chains": CHAIN_COUNT,
        "warmup": WARMUP,
        "measured": MEASURED,
        "scales": [],
    }
    with isolated_state(root) as paths:
        users = create_archive(paths.session_recall_db)
        # The revision cites a later user message from the same archived session.
        roots = random.Random(SEED).sample([mid for mid in users if users.get(mid + 2) == users[mid]], CHAIN_COUNT)
        root_ids = set(roots)
        others = [mid for mid in users if mid not in root_ids]
        workspace = resolve_workspace(paths.workspace)
        for scale in SCALES:
            print(f"Preparing {scale:,} base records and {CHAIN_COUNT} revision chains", flush=True)
            with TemporaryDirectory(dir=root) as db_dir:
                indexed = Path(db_dir) / "indexed.db"
                plain = Path(db_dir) / "unindexed.db"
                create_memory(indexed, scale, users, roots)
                unindexed_copy(indexed, plain)
                now = datetime.now(UTC)
                paths_by_arm = {"indexed": indexed, "unindexed": plain}
                readers = {k: ChainReader(p, paths.session_recall_db, workspace, now) for k, p in paths_by_arm.items()}
                plans = {k: root_plan(p, roots[:6]) for k, p in paths_by_arm.items()}
                dataset = {
                    "base_records": scale,
                    "total_records": scale + CHAIN_COUNT * 2,
                    "root_plans": plans,
                    "cells": [],
                }
                report["scales"].append(dataset)
                for threads in (1, 4):
                    for width, budget in BUDGETS:
                        requests = batches(roots, others, width)
                        results = {k: measure(r, requests, budget, threads) for k, r in readers.items()}
                        arms = {k: summarize(s) for k, s in results.items()}
                        parity = compare(results["indexed"], results["unindexed"], requests[WARMUP:], root_ids)
                        dataset["cells"].append(
                            {"threads": threads, "ids": width, "budget_ms": budget, **arms, "parity": parity}
                        )
                        print(f"Measured {scale:,} base records, {threads} thread(s), {width} IDs", flush=True)
    cells = [cell for scale in report["scales"] for cell in scale["cells"]]
    report["indexed_single_thread_guard"] = all(
        cell["indexed"]["ms"]["p95"] <= 5 and not cell["indexed"]["deadline"] for cell in cells if cell["threads"] == 1
    )
    report["all_notes_identical"] = all(not c["parity"]["note_mismatches"] for c in cells)
    report["expected_chain_coverage"] = all(not c["parity"]["unexpected_results"] for c in cells)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    output = parser.parse_args().output.resolve()
    if output.exists():
        parser.error("output already exists")
    with TemporaryDirectory(prefix="astra-chain-timing-") as temp:
        report = benchmark(Path(temp))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write("\n")
    return (
        0
        if all(report[k] for k in ("indexed_single_thread_guard", "all_notes_identical", "expected_chain_coverage"))
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
