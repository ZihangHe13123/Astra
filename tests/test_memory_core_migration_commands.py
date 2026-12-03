import json
from types import SimpleNamespace

import pytest

from agent.cli.memory_commands import MEMORY_USAGE, execute_memory_command
from agent.runtime.memory import CORE_FILES, MemoryStore
from agent.ui import memory_page
from test_auto_review import _call
from test_memory_approval_boundary import _human_card, _memory_call, _trial


def test_core_migration_commands_report_only_counts_and_schedule_success(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    sensitive = "Private synthetic preference."
    store.add_core("user", sensitive)
    queued = []
    scheduler = SimpleNamespace(request_standing_review=lambda: queued.append(True))
    reminder = "A standing review starts at the next idle moment."

    def command(*args, scheduler=scheduler):
        text, error = execute_memory_command(store, ["core", *args], session_id="s", consolidation=scheduler)
        assert not error and sensitive not in text and str(store.core_dir) not in text
        return text

    assert "/memory core migrate" in MEMORY_USAGE and "/memory core restore" in MEMORY_USAGE
    assert "not_migrated" in command("restore")
    preview = command("migrate")
    assert "ready" in preview and "1/1" in preview and not queued
    result = command("migrate", "apply")
    assert "migrated" in result and reminder in result and queued == [True]
    assert "already_migrated" in command("migrate", "apply") and queued == [True]
    assert "changed_since_migration" in command("restore") and store.core_migrated()
    assert "restored" in command("restore", "apply") and not store.core_migrated()
    assert reminder not in command("migrate", "apply", scheduler=None)
    assert queued == [True]


def test_core_commands_expose_refusal_codes_without_raw_values(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    text = "api_key = synthetic_fixture_only"
    (store.core_dir / "USER.md").write_text(text, encoding="utf-8")
    for args in (["core", "migrate"], ["core", "migrate", "apply"]):
        output, error = execute_memory_command(store, args, session_id="s")
        assert "unsafe_entry" in output and "refused" in output and not error
        assert text not in output
    for args in (["core"], ["core", "restore", "extra"], ["core", "migrate", "apply", "extra"]):
        assert execute_memory_command(store, args, session_id="s")[1]
    assert not store.record_store.list_records()


@pytest.mark.parametrize(("scope", "label"), [("user", "关于你"), ("memory", "长期笔记")])
def test_core_remove_card_distinguishes_file_and_standing_record(tmp_path, scope, label):
    store = MemoryStore(tmp_path / "memory.db")
    record, _ = store.remember(
        kind="user_fact", summary="A lasting fixture", standing="about_user" if scope == "user" else "notes"
    )
    store.record_store.set_meta(
        "core_migration", json.dumps({"at": "2026-12-04", "backups": [], "record_ids": [], "user": 0, "memory": 0})
    )
    filename = CORE_FILES[scope]
    (store.core_dir / filename).write_text("Manual file fixture\n", encoding="utf-8")
    [file] = [i for i in store.list_core(scope) if i["content"] == "Manual file fixture"]
    calls = [
        _memory_call("core_remove", "file", memory_id=file["id"]),
        _memory_call("core_remove", "standing", memory_id=record.record_id),
    ]
    with _trial(tmp_path, tier="manual", policy="permissive", calls=calls) as run:
        run.start()
        old = _human_card(run, "memory_core_remove", "file")
        assert old["approval_title"] == "删除一条核心记忆" and old["scope"] == f"核心记忆 {filename}"
        assert old["approval_effect"] == f"这条核心记忆会从 {filename} 中直接删除，不保留历史，无法恢复。"
        run.vote(old, "deny")
        assert run.result("file")["code"] == "approval_denied"
        card = _human_card(run, "memory_core_remove", "standing")
        assert card["approval_title"] == "删除一条常驻记忆"
        assert card["approval_summary"] == f"删除常驻记忆 #{record.record_id[:8]}（{label}）"
        assert card["approval_effect"] == "这条常驻记忆会被标为已忘记，历史保留。"
        assert (card["scope"], card["target"]) == (f"常驻记忆 · {label}", record.content)
        run.vote(card, "once")
        assert not run.result("standing")["code"]
    assert store.record_store.get(record.record_id).status == "forgotten"
    assert (store.core_dir / filename).read_text() == "Manual file fixture\n"


@pytest.mark.parametrize(
    ("tool", "kind"), [("memory_correct", "memory_core_replace"), ("memory_forget", "memory_core_remove")]
)
def test_deferred_tools_still_require_a_person_for_migrated_records(tmp_path, tool, kind):
    store = MemoryStore(tmp_path / "memory.db")
    store.add_core("user", "Original profile")
    store.migrate_core(apply=True)
    [entry] = store.list_core("user")
    args = {"memory_id": entry["record_id"], "expected_content": entry["content"]}
    if tool == "memory_correct":
        args["content"] = "Edited profile"
    calls = [_call(tool, id=d, **args) for d in ("deny", "once")]
    with _trial(tmp_path, tier="manual", policy="permissive", calls=calls) as run:
        run.start()
        for decision in ("deny", "once"):
            card = _human_card(run, kind, decision)
            assert card["arguments"] == args
            assert store.record_store.get(entry["record_id"]).status == "active"
            run.vote(card, decision)
            assert (run.result(decision)["code"] == "approval_denied") == (decision == "deny")
    old = store.record_store.get(entry["record_id"])
    if tool == "memory_correct":
        [item] = store.list_core("user")
        new = store.record_store.get(item["record_id"])
        assert old.status == "superseded" and new.supersedes_id == old.record_id
        assert new.content == "Edited profile" and new.metadata["standing"] == "about_user"
    else:
        assert old.status == "forgotten" and not store.list_core("user")
    assert (store.core_dir / "USER.md").read_bytes() == b""


def test_memory_page_lists_each_record_once_and_attributes_human_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "memory.db"))
    store = MemoryStore()
    store.add_core("user", "Original file")
    other, _ = store.remember(kind="user_fact", summary="Only in saved")
    standing, _ = store.remember(kind="preference", summary="Already standing", standing="about_user")
    before = memory_page.memory_overview()
    assert {r["id"] for r in before["saved"]} == {other.record_id, standing.record_id}
    store.migrate_core(apply=True)
    memory_page.apply("core-add", ["memory", "Page convention"])
    overview = memory_page.memory_overview()
    assert [r["id"] for r in overview["saved"]] == [other.record_id]
    sections = {s["scope"]: s for s in overview["core"]}
    assert {i["content"] for i in sections["user"]["entries"]} == {"Already standing", "Original file"}
    [note] = sections["memory"]["entries"]
    assert store.record_store.get(note["record_id"]).metadata["lifecycle_events"][-1]["source"] == "user"
    memory_page.apply("core-edit", [note["id"], note["content"], "Edited convention"])
    [current] = store.list_core("memory")
    assert note["record_id"] in {r["id"] for r in memory_page.memory_overview(history=True)["saved"]}
    assert current["record_id"] not in {r["id"] for r in memory_page.memory_overview(history=True)["saved"]}
    memory_page.apply("core-remove", [current["id"]])
    assert store.record_store.get(current["record_id"]).status == "forgotten"
    assert (store.core_dir / "MEMORY.md").read_bytes() == b""
