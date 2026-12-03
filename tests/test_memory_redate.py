"""Historical evidence dating through the maintenance command and real temporary SQLite."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall


def _run_cli(directory, *args):
    return subprocess.run(
        [sys.executable, "-m", "agent.cli.memory_redate", *args],
        cwd=directory, capture_output=True, text=True, timeout=30,
        env={
            **os.environ,
            "ASTRA_HOME": str(directory),
            "AGENT_MEMORY_PATH": str(directory / "memory.db"),
            "ASTRA_SESSION_RECALL_DB": str(directory / "sessions.db"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        },
    )


def _records(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return {row["id"]: dict(row) for row in db.execute("SELECT * FROM memory_records")}


def test_cli_previews_and_redates_only_eligible_records_with_a_restorable_backup(tmp_path):
    memory = tmp_path / "memory.db"
    store = MemoryStore(memory)
    archive = SessionRecall(tmp_path / "sessions.db")
    archive.init_db()
    session = archive.get_or_create_session("chat-1", title="chat-1")
    soon = datetime.now(timezone.utc)
    first, latest = soon - timedelta(days=16), soon - timedelta(days=9)
    first_id = archive.log_message(session, "user", "过往的消息", timestamp=first.timestamp())
    latest_id = archive.log_message(session, "user", "较近的消息", timestamp=latest.timestamp())
    archive.close()

    def save(summary, source=first_id):
        return store.remember(kind="preference", summary=summary, source_message_id=f"archive:{source}")[0]

    def proposal(action, summary, evidence, *, accepted=True):
        [proposal_id] = store.record_store.add_proposals(
            [({"action": action, "summary": summary}, evidence)], model="scripted",
        )
        if accepted:
            assert store.record_store.decide_proposal(proposal_id, "accepted")

    remembered = save("使用无衬线字体")
    original = save("会议换了地点")
    revised = store.revise(original.record_id, content="会议改在南楼", summary="会议改在南楼",
                           source_message_id=f"archive:{first_id}")
    fallback = save("归档回退日期")
    ambiguous = save("相同来源的两份提议")
    missing = save("找不到来源的记录", source=10000)
    forgotten = save("停用的门禁卡")
    assert store.forget_record(forgotten.record_id)
    store.remember(kind="preference", summary="手工保留的偏好", source_message_id="turn-42")

    legacy = [{"message_id": first_id}, {"message_id": latest_id}]
    dated = [{"message_id": first_id, "at": first.isoformat()},
             {"message_id": latest_id, "at": latest.isoformat()}]
    proposal("remember", store.memory_summary(remembered), legacy)
    proposal("remember", store.memory_summary(remembered), legacy, accepted=False)
    proposal("revise", store.memory_summary(revised), dated)
    proposal("remember", "摘要不同", dated)
    proposal("remember", store.memory_summary(ambiguous), legacy)
    proposal("remember", store.memory_summary(ambiguous), dated)

    before = _records(memory)
    existing_files = {file.name: file.read_bytes() for file in tmp_path.iterdir() if file.is_file()}

    preview = _run_cli(tmp_path)

    assert preview.returncode == 0, preview.stderr
    assert "Would update: 4" in preview.stdout
    assert "Missing evidence: 1" in preview.stdout
    assert missing.record_id in preview.stdout and store.memory_summary(missing) in preview.stdout
    for record in [remembered, revised, fallback, ambiguous]:
        assert record.record_id in preview.stdout and store.memory_summary(record) in preview.stdout
        assert record.valid_from[:10] in preview.stdout
    assert first.date().isoformat() in preview.stdout and latest.date().isoformat() in preview.stdout
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir() if file.is_file()} == existing_files

    applied = _run_cli(tmp_path, "--apply")

    assert applied.returncode == 0, applied.stderr
    assert "Updated: 4" in applied.stdout and "Missing evidence: 1" in applied.stdout
    assert missing.record_id in applied.stdout and store.memory_summary(missing) in applied.stdout
    [backup] = tmp_path.glob("memory.db.bak-redate-*")
    assert _records(backup) == before
    expected = {
        **before,
        remembered.record_id: {**before[remembered.record_id],
                               "valid_from": first.isoformat(), "last_confirmed_at": latest.isoformat()},
        revised.record_id: {**before[revised.record_id],
                            "valid_from": latest.isoformat(), "last_confirmed_at": latest.isoformat()},
        fallback.record_id: {**before[fallback.record_id],
                             "valid_from": first.isoformat(), "last_confirmed_at": first.isoformat()},
        ambiguous.record_id: {**before[ambiguous.record_id],
                              "valid_from": first.isoformat(), "last_confirmed_at": first.isoformat()},
    }
    assert _records(memory) == expected

    repeated = _run_cli(tmp_path, "--apply")

    assert repeated.returncode == 0, repeated.stderr
    assert "Updated: 0" in repeated.stdout and "Missing evidence: 1" in repeated.stdout
    assert _records(memory) == expected


@pytest.mark.parametrize("record_shape", ["legacy", "current"])
def test_cli_redates_revision_without_a_proposal_summary(tmp_path, record_shape):
    memory = tmp_path / "memory.db"
    store = MemoryStore(memory)
    archive = SessionRecall(tmp_path / "sessions.db")
    archive.init_db()
    session = archive.get_or_create_session("chat-1", title="chat-1")
    now = datetime.now(timezone.utc)
    first, latest = now - timedelta(days=16), now - timedelta(days=9)
    first_id = archive.log_message(session, "user", "过往的消息", timestamp=first.timestamp())
    latest_id = archive.log_message(session, "user", "较近的消息", timestamp=latest.timestamp())
    archive.close()

    original, _ = store.remember(kind="preference", summary="会议地点")
    content = "会议改在南楼"
    # Revisions made before 2026-12-03 kept the old summary when the proposal had none.
    summary = store.memory_summary(original) if record_shape == "legacy" else ""
    revised = store.revise(original.record_id, content=content, summary=summary,
                           source_message_id=f"archive:{first_id}")
    assert store.memory_summary(revised) == (summary or content)

    dated = [{"message_id": first_id, "at": first.isoformat()},
             {"message_id": latest_id, "at": latest.isoformat()}]
    [proposal_id] = store.record_store.add_proposals(
        [({"action": "revise", "memory_id": original.record_id, "summary": "", "content": content}, dated)],
        model="scripted",
    )
    assert store.record_store.decide_proposal(proposal_id, "accepted")

    applied = _run_cli(tmp_path, "--apply")

    assert applied.returncode == 0, applied.stderr
    record = _records(memory)[revised.record_id]
    assert (record["valid_from"], record["last_confirmed_at"]) == (latest.isoformat(), latest.isoformat())
