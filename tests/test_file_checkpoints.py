import asyncio
import json
import shutil

import pytest

from agent.runtime.file_checkpoints import FileCheckpointStore
from agent.runtime.tools.files import FilesystemPolicy, FilesystemRoot, register_file_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.turn_change_store import TurnChangeStore, turn_store_scope


def run(coro):
    return asyncio.run(coro)


def test_checkpoint_restore_reverts_agent_edit(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("before", encoding="utf-8")
    store = FileCheckpointStore(tmp_path)

    pending = store.capture([target], operation="test")
    target.write_text("after", encoding="utf-8")
    checkpoint_id = store.finalize(pending)

    result = store.restore(checkpoint_id)
    assert result["restored"] == ["note.txt"]
    assert target.read_text(encoding="utf-8") == "before"


def test_checkpoint_restore_refuses_later_user_change(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("before", encoding="utf-8")
    store = FileCheckpointStore(tmp_path)
    pending = store.capture([target], operation="test")
    target.write_text("agent", encoding="utf-8")
    checkpoint_id = store.finalize(pending)
    target.write_text("user", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        store.restore(checkpoint_id)
    assert target.read_text(encoding="utf-8") == "user"


def test_file_tools_create_and_restore_checkpoint(tmp_path):
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))
    registry.yolo = True
    target = tmp_path / "created.txt"

    written = run(registry.execute("write_file", {"path": "created.txt", "content": "hello"}))
    payload = json.loads(written["output"])
    checkpoint_id = payload["checkpoint_id"]
    assert checkpoint_id
    assert target.read_text(encoding="utf-8") == "hello"

    listed = run(registry.execute("checkpoint_list", {"limit": 5}))
    assert checkpoint_id in listed["output"]
    restored = run(registry.execute("checkpoint_restore", {"checkpoint_id": checkpoint_id}))
    assert json.loads(restored["output"])["status"] == "restored"
    assert not target.exists()
    undo = json.loads(restored["output"])["undo_checkpoint_id"]
    assert not run(registry.execute("checkpoint_restore", {"checkpoint_id": undo}))["error"]
    assert target.read_text(encoding="utf-8") == "hello"


def test_restore_records_a_turn_and_has_its_own_undo(tmp_path):
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))
    registry.yolo = True
    target = tmp_path / "Mixed.txt"
    target.write_bytes(b"before\r\n")
    result = run(registry.execute("edit_file", {"path": target.name, "old": "before", "new": "after"}))
    original = json.loads(result["output"])["checkpoint_id"]
    ledger = TurnChangeStore(tmp_path, "restore")
    ledger.begin_turn("restore")
    with turn_store_scope(ledger):
        result = run(registry.execute("checkpoint_restore", {"checkpoint_id": original}))
    assert not result["error"] and target.read_bytes() == b"before\r\n"
    manifest = ledger.seal()
    assert manifest and [(f.path, f.state) for f in manifest.files] == [(target.name, "modified")]
    undo = json.loads(result["output"])["undo_checkpoint_id"]
    assert undo and undo != original and manifest.files[0].checkpoint_ids == [undo]
    sides = ledger.load_sides(0, target.name)
    assert (sides.before, sides.after) == (b"after\r\n", b"before\r\n")
    listing = json.loads(run(registry.execute("checkpoint_list", {}))["output"])
    assert any(row["checkpoint_id"] == undo and row["operation"] == "checkpoint_restore" for row in listing)
    result = run(registry.execute("checkpoint_restore", {"checkpoint_id": undo}))
    assert not result["error"] and target.read_bytes() == b"after\r\n"


def test_refused_restore_adds_no_checkpoint_or_turn(tmp_path):
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))
    registry.yolo = True
    target = tmp_path / "note.txt"
    target.write_text("before")
    result = run(registry.execute("edit_file", {"path": target.name, "old": "before", "new": "after"}))
    original = json.loads(result["output"])["checkpoint_id"]
    target.write_text("user change")
    ledger = TurnChangeStore(tmp_path, "refused")
    ledger.begin_turn("refused")
    with turn_store_scope(ledger):
        result = run(registry.execute("checkpoint_restore", {"checkpoint_id": original}))
    assert result["error"] and target.read_text() == "user change"
    assert ledger.seal() is None
    assert [item["checkpoint_id"] for item in FileCheckpointStore(tmp_path).list()] == [original]


def test_approved_batch_restore_undo_rechecks_every_file(tmp_path):
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))
    approvals = []

    async def approve(request):
        approvals.append(request["kind"])
        return "once"

    registry.set_approval_handler(approve)
    targets = [tmp_path / "AGENTS.md", tmp_path / "note.txt"]
    for target in targets:
        target.write_text("before")
    store = FileCheckpointStore(tmp_path)
    pending = store.capture(targets, operation="fixture")
    for target in targets:
        target.write_text("after")
    checkpoint = store.finalize(pending)
    restored = run(registry.execute("checkpoint_restore", {"checkpoint_id": checkpoint}))
    assert not restored["error"] and all(target.read_text() == "before" for target in targets)
    undo = json.loads(restored["output"])["undo_checkpoint_id"]
    targets[1].write_text("user edit")
    assert run(registry.execute("checkpoint_restore", {"checkpoint_id": undo}))["error"]
    assert [target.read_text() for target in targets] == ["before", "user edit"]
    targets[1].write_text("before")
    assert not run(registry.execute("checkpoint_restore", {"checkpoint_id": undo}))["error"]
    assert all(target.read_text() == "after" for target in targets)
    assert approvals == ["protected_instruction_file", "protected_instruction_file"]


def test_restore_does_not_offer_partial_undo_when_capture_hits_a_limit(tmp_path, monkeypatch):
    targets = [tmp_path / "small.txt", tmp_path / "large.txt"]
    store = FileCheckpointStore(tmp_path)
    for target in targets:
        target.write_text("v1")
    pending = store.capture(targets, operation="fixture")
    targets[0].write_text("v2")
    targets[1].write_text("longer content")
    checkpoint = store.finalize(pending)
    monkeypatch.setenv("AGENT_CHECKPOINT_MAX_TOTAL_BYTES", "4")
    registry = ToolRegistry()
    registry.yolo = True
    register_file_tools(registry, workdir=str(tmp_path))
    restored = run(registry.execute("checkpoint_restore", {"checkpoint_id": checkpoint}))
    assert not restored["error"] and all(target.read_text() == "v1" for target in targets)
    assert not json.loads(restored["output"])["undo_checkpoint_id"]
    assert [item["checkpoint_id"] for item in store.list()] == [checkpoint]


def test_checkpoint_failure_does_not_turn_successful_write_into_failure(tmp_path, monkeypatch):
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))
    registry.yolo = True

    def fail_finalize(_pending):
        raise OSError("checkpoint disk unavailable")

    monkeypatch.setattr(FileCheckpointStore, "finalize", fail_finalize)
    result = run(registry.execute("write_file", {"path": "ok.txt", "content": "saved"}))
    assert result["error"] == ""
    assert (tmp_path / "ok.txt").read_text(encoding="utf-8") == "saved"
    assert json.loads(result["output"])["checkpoint_id"] == ""



def test_checkpoint_skips_outside_paths_without_raising(tmp_path):
    outside_dir = tmp_path.parent / f"{tmp_path.name}-outside"
    outside_dir.mkdir(exist_ok=True)
    outside = outside_dir / "outside.txt"
    try:
        outside.write_text("outside", encoding="utf-8")
        store = FileCheckpointStore(tmp_path)
        pending = store.capture([outside], operation="approved write")
        assert pending is not None
        assert pending.files == []
        assert pending.skipped_paths == [str(outside)]
        assert store.finalize(pending) == ""
    finally:
        shutil.rmtree(outside_dir, ignore_errors=True)


def test_checkpoint_mixed_paths_captures_only_workspace_files(tmp_path):
    inside = tmp_path / "inside.txt"
    inside.write_text("before", encoding="utf-8")
    outside_dir = tmp_path.parent / f"{tmp_path.name}-outside"
    outside_dir.mkdir(exist_ok=True)
    outside = outside_dir / "outside.txt"
    try:
        outside.write_text("outside", encoding="utf-8")
        store = FileCheckpointStore(tmp_path)
        pending = store.capture([inside, outside], operation="mixed write")
        assert pending is not None
        assert [captured.relative for captured in pending.files] == ["inside.txt"]
        assert pending.skipped_paths == [str(outside)]

        inside.write_text("after", encoding="utf-8")
        checkpoint_id = store.finalize(pending)
        assert checkpoint_id
        store.restore(checkpoint_id)
        assert inside.read_text(encoding="utf-8") == "before"
    finally:
        shutil.rmtree(outside_dir, ignore_errors=True)


def test_outside_write_does_not_fail_checkpoint_and_still_succeeds(tmp_path):
    outside_dir = tmp_path.parent / f"{tmp_path.name}-outside"
    outside_dir.mkdir(exist_ok=True)
    outside = outside_dir / "outside.txt"

    registry = ToolRegistry()
    policy = FilesystemPolicy(tmp_path, roots=[FilesystemRoot(outside_dir, "rw")])
    register_file_tools(registry, workdir=str(tmp_path), policy=policy)
    registry.yolo = True

    try:
        result = run(registry.execute(
            "write_file",
            {"path": str(outside), "content": "approved outside write"},
        ))
        assert result["error"] == ""
        assert outside.read_text(encoding="utf-8") == "approved outside write"
        assert json.loads(result["output"])["checkpoint_id"] == ""
    finally:
        shutil.rmtree(outside_dir, ignore_errors=True)
