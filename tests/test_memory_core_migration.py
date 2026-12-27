import json
import sqlite3
from pathlib import Path

import pytest

from agent.runtime.memory import CORE_FILES, ENTRY_DELIMITER, STANDING_ENTRY_CHARS, STANDING_SECTION_CHARS, MemoryStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    return MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")


def paths(store):
    return {scope: store.core_dir / name for scope, name in CORE_FILES.items()}


def contents(store):
    return {scope: path.read_bytes() for scope, path in paths(store).items()}


def marker(store):
    return json.loads(store.record_store.meta("core_migration", "null"))


def seed(store):
    files = paths(store)
    files["user"].write_bytes("Personal fixture one\r\n§\r\n个人偏好二\r\n".encode())
    files["memory"].write_bytes(b"Project convention\n")
    return contents(store)


def test_inline_section_sign_round_trips_in_core_file(store):
    entries = ["First convention", "Refer to § 4 of the handbook.", "Last convention"]
    for entry in entries:
        store.add_core("memory", entry)

    assert paths(store)["memory"].read_text(encoding="utf-8") == ENTRY_DELIMITER.join(entries) + "\n"
    reopened = MemoryStore(store.path, core_dir=store.core_dir)
    assert [item["content"] for item in reopened.list_core("memory")] == entries


@pytest.mark.parametrize("space", [" ", "\u2028"], ids=["space", "unicode-line-separator"])
def test_remember_preserves_inline_section_sign_in_summary_and_content(store, space):
    summary = "Refer to § 4"
    record, created = store.remember(kind="observation", summary=summary, content=f"See{space}§{space}4 for details.")

    assert created
    saved = store.record_store.get(record.record_id)
    assert saved.metadata["summary"] == summary and saved.content == "See § 4 for details."


@pytest.mark.parametrize(
    "value",
    ["First\n§\nLast", "First\r\n § \r\nLast", "First\r\t§\t\rLast", " § "],
    ids=["lf", "crlf-spaces", "cr-tabs", "only-line"],
)
def test_standalone_section_sign_is_rejected_in_core_and_saved_memory(store, value):
    error = "^Memory content cannot contain a line holding only §, which separates core entries$"
    with pytest.raises(ValueError, match=error):
        store.add_core("memory", value)
    with pytest.raises(ValueError, match=error):
        store.remember(kind="observation", summary="Valid summary", content=value)
    with pytest.raises(ValueError, match=error):
        store.remember(kind="observation", summary=value, content="Valid body")
    assert paths(store)["memory"].read_bytes() == b"" and not store.record_store.list_records()


def test_migration_preserves_inline_section_sign_in_standing_block(store):
    entries = ["校对时查阅 § 4 的修订说明。", "Keep the approved copy."]
    path = paths(store)["memory"]
    path.write_text(ENTRY_DELIMITER.join(entries) + "\n", encoding="utf-8")
    original = path.read_bytes()

    preview = store.migrate_core(apply=False)
    assert preview["status"] == "ready" and preview["visible"] == "2/2"
    assert path.read_bytes() == original and not store.core_migrated()
    result = store.migrate_core(apply=True)
    assert result["status"] == "migrated" and result["visible"] == "2/2"
    block, shown = store.standing_block()
    assert len(shown) == len(entries) and all(entry in block for entry in entries)


def test_core_preview_counts_only_and_never_mutates(store):
    before = seed(store)
    expected = {s: store._read_core_entries(s) for s in CORE_FILES}
    assert store.restore_core(apply=False) == {"status": "not_migrated"}
    result = store.migrate_core(apply=False)
    assert result["status"] == "ready" and result["visible"] == "3/3"
    for scope, items in expected.items():
        assert result[scope] == len(items)
        assert result[f"{scope}_chars"] == sum(map(len, items))
        assert all(text not in json.dumps(result, ensure_ascii=False) for text in items)
    assert 0 < result["standing_chars_after"] <= STANDING_SECTION_CHARS
    assert contents(store) == before and not list(store.core_dir.glob("*.bak-*"))
    assert not store.core_migrated() and marker(store) is None and not store.record_store.list_records()


@pytest.mark.parametrize("problem", ["entry_too_long", "unsafe_entry", "would_not_fit"])
def test_migration_refusal_is_read_only_in_both_modes(store, monkeypatch, problem):
    seed(store)
    user = paths(store)["user"]
    if problem == "entry_too_long":
        # Include an oversized record beyond even the old file's injection budget.
        user.write_text(ENTRY_DELIMITER.join(["x" * 500, "y" * 500, "z" * 700]), encoding="utf-8")
    elif problem == "unsafe_entry":
        user.write_text("api_key = synthetic_fixture_only", encoding="utf-8")
    else:
        monkeypatch.setattr("agent.runtime.memory.current_workspace_key", lambda: "project-a")
        for number in range(STANDING_SECTION_CHARS // STANDING_ENTRY_CHARS + 1):
            store.add_record(
                kind="user_fact",
                content=f"{number}" + "c" * 598,
                metadata={"scope": "project", "workspace_key": "project-a", "standing": "critical"},
            )
    before, records = contents(store), store.record_store.list_records()
    for apply in (False, True):
        refused = store.migrate_core(apply=apply)
        assert refused["status"] == "refused"
        assert any(p["code"] == problem and p["count"] >= 1 for p in refused["problems"])
        assert "synthetic_fixture_only" not in json.dumps(refused)
    assert contents(store) == before and store.record_store.list_records() == records
    assert marker(store) is None and not list(store.core_dir.glob("*.bak-*"))


def test_migration_preserves_both_prompt_paths_and_original_files(store):
    before = seed(store)
    originals = {s: store._read_core_entries(s) for s in CORE_FILES}
    prompts = (store.format_core_prompt(), store.format_prompt("s"))
    assert all(all(prompt.count(t) == 1 for entries in originals.values() for t in entries) for prompt in prompts)
    events = []
    store.on_change = events.append
    result = store.migrate_core(apply=True)
    assert result["status"] == "migrated" and result["visible"] == "3/3"
    meta = marker(store)
    assert store.core_migrated() and "clear_pending" not in meta
    assert (meta["user"], meta["memory"]) == (2, 1)
    assert meta["backups"] == result["backups"] and len(meta["backups"]) == 2
    assert not any(contents(store).values()) and not events
    records = store.record_store.list_records()
    assert set(meta["record_ids"]) == {r.record_id for r in records}
    assert {r.content for r in records} == {t for entries in originals.values() for t in entries}
    for scope, entries in originals.items():
        filename = CORE_FILES[scope]
        [backup] = [Path(b) for b in meta["backups"] if Path(b).name.startswith(filename + ".bak-")]
        assert backup.parent == store.core_dir and backup.read_bytes() == before[scope]
        for r in records:
            if r.content not in entries:
                continue
            group = "about_user" if scope == "user" else "notes"
            assert r.kind == ("user_fact" if scope == "user" else "observation")
            assert r.last_confirmed_at == r.valid_from == meta["at"]
            assert r.metadata == {
                "origin": "memory_tool",
                "summary": r.content,
                "scope": "global",
                "standing": group,
                "migrated_from": filename,
                "lifecycle_events": [
                    {
                        "at": meta["at"],
                        "event": "standing",
                        "from": None,
                        "to": group,
                        "source": "user",
                        "reason": "core migration",
                    }
                ],
            }
    assert json.loads(store.record_store.meta("standing_last_change"))["memory_id"] in meta["record_ids"]
    for prompt in (store.format_core_prompt(), store.format_prompt("s")):
        assert "<agent-core-memory>" not in prompt and "<memory-index>" not in prompt
        assert "<standing-memories>" in prompt and "[MEMORY.md]" not in prompt and "[USER.md]" not in prompt
        assert all(prompt.count(t) == 1 for entries in originals.values() for t in entries)
    assert store.migrate_core(apply=True) == {"status": "already_migrated", "at": meta["at"]}
    assert len(store.record_store.list_records()) == 3
    ordinary, _ = store.remember(kind="user_fact", summary="Separate indexed fact")
    for prompt in (store.format_core_prompt(), store.format_prompt("s")):
        preceding, index = prompt.split("<memory-index>")
        assert "<standing-memories>" in preceding and preceding.rstrip().endswith("</standing-memories>")
        assert ordinary.content in index


def test_partial_database_batch_does_not_commit_or_clear_files(store):
    before = seed(store)
    with store.record_store._connection() as db:
        db.execute("""CREATE TRIGGER fault BEFORE INSERT ON memory_records
                   WHEN NEW.content = '个人偏好二' BEGIN SELECT RAISE(ABORT, 'batch fault'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="batch fault"):
        store.migrate_core(apply=True)
    assert not store.record_store.list_records() and marker(store) is None
    assert not store.record_store.meta("standing_last_change") and contents(store) == before
    with store.record_store._connection() as db:
        db.execute("DROP TRIGGER fault")
    assert store.migrate_core(apply=True)["status"] == "migrated"


def interrupt_second_clear(store, monkeypatch):
    original = seed(store)
    replace = Path.replace

    def fail_user(path, target):
        if target == paths(store)["user"]:
            raise OSError("second clear interrupted")
        return replace(path, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", fail_user)
        with pytest.raises(OSError, match="interrupted"):
            store.migrate_core(apply=True)
    state = marker(store)
    assert state["clear_pending"] is True
    assert contents(store) == {"memory": b"", "user": original["user"]}
    return original, state


def test_partial_clear_preview_and_resume(store, monkeypatch):
    original, state = interrupt_second_clear(store, monkeypatch)
    before = contents(store)
    reopened = MemoryStore(store.path, core_dir=store.core_dir)
    assert reopened.migrate_core(apply=False) == {
        "status": "clear_pending",
        "files": {"MEMORY.md": "empty", "USER.md": "matches_backup"},
    }
    assert contents(reopened) == before and marker(reopened) == state
    called = []
    replace = Path.replace

    def observe(path, target):
        called.append(Path(target).name)
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", observe)
    result = reopened.migrate_core(apply=True)
    assert result["status"] == "migrated" and result["resumed"] is True
    assert called == ["USER.md"] and not any(contents(reopened).values())
    assert marker(reopened) == {k: v for k, v in state.items() if k != "clear_pending"}
    assert len(reopened.record_store.list_records()) == len(state["record_ids"])
    assert len(list(store.core_dir.glob("*.bak-*"))) == 2
    paths(store)["user"].write_bytes(original["user"])
    assert store.migrate_core(apply=True)["status"] == "already_migrated"
    assert paths(store)["user"].read_bytes() == original["user"]


def test_changed_file_during_cleanup_is_preserved_byte_for_byte(store, monkeypatch):
    original, state = interrupt_second_clear(store, monkeypatch)
    # The parsed entries are identical, but the user's newline edit changes the bytes.
    change = original["user"].replace(b"\r\n", b"\n")
    paths(store)["user"].write_bytes(change)
    assert store.migrate_core(apply=False)["files"] == {"MEMORY.md": "empty", "USER.md": "changed"}
    assert store.migrate_core(apply=True) == {
        "status": "refused",
        "problems": [{"code": "changed_during_migration", "file": "USER.md"}],
    }
    assert paths(store)["user"].read_bytes() == change and marker(store) == state


def test_both_cleared_before_marker_removed_only_finishes_marker(store, monkeypatch):
    seed(store)
    with store.record_store._connection() as db:
        db.execute("""CREATE TRIGGER marker_fault BEFORE UPDATE OF value ON memory_meta
                   WHEN OLD.key = 'core_migration' BEGIN SELECT RAISE(ABORT, 'marker fault'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="marker fault"):
        store.migrate_core(apply=True)
    state = marker(store)
    assert state["clear_pending"] is True and not any(contents(store).values())
    with store.record_store._connection() as db:
        db.execute("DROP TRIGGER marker_fault")

    def unexpected(*args, **kwargs):
        pytest.fail("a cleared file was replaced again")

    monkeypatch.setattr(Path, "replace", unexpected)
    assert set(store.migrate_core(apply=False)["files"].values()) == {"empty"}
    result = store.migrate_core(apply=True)
    assert (result["status"], result["resumed"]) == ("migrated", True)
    assert marker(store) == {k: v for k, v in state.items() if k != "clear_pending"}


def test_core_management_does_not_write_standing_content_to_files(store):
    seed(store)
    store.migrate_core(apply=True)
    paths(store)["memory"].write_text("Manual file line\n", encoding="utf-8")
    new = store.add_core("memory", "Long-lived convention " + "x" * 170, source="user")
    saved = store.record_store.get(new["record_id"])
    assert new == {
        "id": saved.record_id[:8],
        "record_id": saved.record_id,
        "scope": "memory",
        "content": saved.content,
        "standing": True,
    }
    assert saved.kind == "observation" and saved.metadata["standing"] == "notes"
    assert (
        saved.metadata["summary"] == saved.content[:159] + "…"
        and saved.metadata["lifecycle_events"][-1]["source"] == "user"
    )
    person = store.add_core("user", "Personal fixture three")
    assert store.record_store.get(person["record_id"]).metadata["standing"] == "about_user"
    with pytest.raises(ValueError):
        store.add_core("user", "y" * 601)
    store.remember(kind="user_fact", summary="Project only", scope="project", workspace_key="p", standing="notes")
    items = store.list_core("memory")
    assert [i["content"] for i in items if not i.get("standing")] == ["Manual file line"]
    assert items[0]["content"] == "Manual file line" and "Project only" not in [i["content"] for i in items]
    assert store.resolve_core(new["record_id"][:12]) == new
    usage = store.core_usage("memory")
    assert usage["limit"] == STANDING_SECTION_CHARS
    assert usage["chars"] == sum(len(i["content"]) for i in items)
    assert usage["injected_chars"] >= usage["chars"] and not usage["over_limit"]
    assert usage["available_chars"] == STANDING_SECTION_CHARS - len(store.standing_block()[0])
    file = store.replace_core(items[0]["id"], expected_content="Manual file line", content="Manual edit")
    assert paths(store)["memory"].read_text() == "Manual edit\n"
    assert store.remove_core(file["id"]) and paths(store)["memory"].read_bytes() == b""
    edit = store.replace_core(new["id"], expected_content=new["content"], content="Updated convention")
    edited = store.record_store.get(edit["record_id"])
    assert edited.metadata["standing"] == "notes" and edited.metadata["retained_by"] == "core-edit"
    assert store.remove_core(edit["id"]) and store.record_store.get(edited.record_id).status == "forgotten"
    assert not any(contents(store).values())
    # A legacy SQLite file addition still uses only file entries, even after migration.
    with store._connection() as db:
        db.execute("CREATE TABLE core_memories (id INTEGER PRIMARY KEY, scope TEXT, content TEXT)")
        db.execute("INSERT INTO core_memories VALUES (1,'memory','Imported file line')")
    MemoryStore(store.path, core_dir=store.core_dir)
    assert paths(store)["memory"].read_text() == "Imported file line\n"
    assert paths(store)["user"].read_bytes() == b""


def test_restore_traces_edited_versions_and_keeps_other_records(store):
    original = seed(store)
    store.migrate_core(apply=True)
    meta = marker(store)
    unrelated = store.add_core("memory", "Added after migration")
    [old, other] = sorted(store.list_core("user"), key=lambda i: i["content"])
    interim = store.replace_core(old["id"], expected_content=old["content"], content="Changed in between")
    # Ending on the text of another original must still count as changed.
    edited = store.replace_core(interim["id"], expected_content=interim["content"], content=other["content"])
    before = store.record_store.list_records()
    preview = store.restore_core(apply=False)
    assert preview["backups_present"] and preview["active"] == 3 and preview["changed_since_migration"] == 1
    assert "Changed in between" not in json.dumps(preview) and not any(contents(store).values())
    assert store.record_store.list_records() == before and marker(store) == meta
    assert store.restore_core(apply=True)["status"] == "restored"
    assert contents(store) == original and not store.core_migrated()
    rolled = json.loads(store.record_store.meta("core_migration_rolled_back"))
    assert rolled["at"] == meta["at"] and rolled["rolled_back_at"]
    for rid in [
        edited["record_id"],
        other["record_id"],
        *[r.record_id for r in before if r.metadata.get("migrated_from") == "MEMORY.md"],
    ]:
        r = store.record_store.get(rid)
        assert r.status == "forgotten" and r.metadata["lifecycle_events"][-1]["event"] == "core_migration_rolled_back"
    assert store.record_store.get(old["record_id"]).status == "superseded"
    assert store.record_store.get(unrelated["record_id"]).status == "active"
    assert "<agent-core-memory>" in store.format_core_prompt()
    assert store.standing_block()[1] == {unrelated["record_id"]}


def test_restore_preflights_both_backups_before_replacing_either_file(store):
    seed(store)
    result = store.migrate_core(apply=True)
    record_state = store.record_store.list_records()
    [backup] = [Path(p) for p in result["backups"] if Path(p).name.startswith("USER.md.bak-")]
    good = backup.read_bytes()
    backup.unlink()
    assert store.restore_core(apply=False)["backups_present"] is False
    assert store.restore_core(apply=True)["status"] == "refused"
    backup.write_text("x" * (store.user_char_limit + 1), encoding="utf-8")
    with pytest.raises(ValueError, match="hard limit"):
        store.restore_core(apply=True)
    assert not any(contents(store).values()) and store.record_store.list_records() == record_state
    assert store.core_migrated()
    backup.write_bytes(good)
    assert store.restore_core(apply=True)["status"] == "restored"


def test_visible_usage_distinguishes_hidden_and_truncated_global_records(store):
    store.migrate_core(apply=True)
    store.remember(kind="user_fact", summary="Long", content="x" * 700, standing="about_user")
    paths(store)["user"].write_bytes(b"Manual one\n\xc2\xa7\nManual two\n")
    usage = store.core_usage("user")
    assert usage["chars"] == 700 + len("Manual oneManual two")
    assert usage["injected_chars"] == 600 + len("Manual oneManual two") and not usage["over_limit"]
    for i in range(STANDING_SECTION_CHARS // STANDING_ENTRY_CHARS + 1):
        store.add_record(kind="user_fact", content=str(i) + "k" * 598, metadata={"standing": "critical"})
    usage = store.core_usage("user")
    assert usage["injected_chars"] == len("Manual oneManual two") and usage["over_limit"]
    assert usage["available_chars"] == 0


def test_restore_checks_both_destinations_before_replacing_an_unreadable_file(store):
    seed(store)
    assert store.migrate_core(apply=True)["status"] == "migrated"
    paths(store)["user"].write_bytes("modified by user".encode("utf-16"))
    before = contents(store)
    result = store.restore_core(apply=True)
    assert result == {"status": "refused", "problems": [{"code": "invalid_utf8", "file": "USER.md"}]}
    assert store.core_migrated() and contents(store) == before
