"""Ordinary skill edits must preserve unrelated files, user choices, and exact undo data."""
import asyncio
import json
import os
import stat

import pytest

from agent.runtime.react import ReActAgent
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import skill
from test_tool_disclosure import ScriptedLLM, calls, reply

NAME = "local-guide"
ATTACHMENT = "references/notes.md"


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    return SkillStore(tmp_path / "skills")


def tools_for(library):
    tools = ToolRegistry()
    register_skill_tools(tools, library)
    return tools


def save(tools, origin, action, **arguments):
    result = asyncio.run(tools.execute("skill_manage", dict(origin=origin, name=NAME, action=action, **arguments)))
    assert not result["error"], result
    return json.loads(result["output"])


@pytest.mark.parametrize("mode", ["full", "deferred"])
@pytest.mark.parametrize("origin", ["user", "auto"])
@pytest.mark.parametrize("action,missing", [("patch", "new_string"), ("write_file", "content")])
def test_omitted_edit_is_not_an_empty_string(library, monkeypatch, mode, origin, action, missing):
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", mode)
    tools = tools_for(library)
    save(tools, origin, "create", content=skill(NAME, "Keep these steps."))
    save(tools, origin, "write_file", file_path=ATTACHMENT, content="Keep the notes.")
    arguments = dict(action=action, name=NAME, origin=origin)
    if action == "patch":
        arguments["old_string"] = "Keep these steps."
    else:
        arguments["file_path"] = ATTACHMENT
    before = LearnedSkills(library).history()
    model = ScriptedLLM([calls(("edit", "skill_manage", arguments))])
    events = reply(ReActAgent("fixture", model, tools, skill_store=library, system_prompt="system"))
    event = next(e for e in events if e.get("type") == "tool_result" and e.get("id") == "edit")
    assert missing in event["error"]
    assert "Keep these steps." in library.view(NAME)
    assert library.view(NAME, ATTACHMENT) == "Keep the notes."
    assert LearnedSkills(library).history() == before

    result = asyncio.run(tools.execute("skill_manage", {**arguments, missing: ""}))
    assert not result["error"]
    assert ("Keep these steps." in library.view(NAME)) == (action != "patch")
    assert library.view(NAME, ATTACHMENT) == ("" if action == "write_file" else "Keep the notes.")


def test_writing_a_user_file_preserves_distinct_tmp_attachment(library):
    tools = tools_for(library)
    save(tools, "user", "create", content=skill(NAME))
    save(tools, "user", "write_file", file_path=ATTACHMENT + ".tmp", content="Independent backup\n")
    target = library.root / "user" / NAME / ATTACHMENT
    sibling = target.with_suffix(".md.tmp")
    expected = sibling.read_bytes()
    save(tools, "user", "write_file", file_path=ATTACHMENT, content="Notes")
    assert target.read_bytes() == b"Notes"
    assert sibling.read_bytes() == expected
    assert set(target.parent.iterdir()) == {target, sibling}


@pytest.mark.skipif(os.name != "posix", reason="POSIX file creation modes")
def test_atomic_writes_keep_user_defaults_and_private_learning_files(library, tmp_path):
    from agent.runtime.skill_health import inspect_skills

    reference = tmp_path / "ordinary.txt"
    reference.write_text("ordinary")
    expected = stat.S_IMODE(reference.stat().st_mode)
    library.create(NAME, skill(NAME), "user")
    library.write_file(NAME, ATTACHMENT, "original")
    target = library.root / "user" / NAME / ATTACHMENT
    assert stat.S_IMODE(target.stat().st_mode) == expected
    library.patch(NAME, "original", "updated", ATTACHMENT)
    assert stat.S_IMODE(target.stat().st_mode) == expected
    learned = LearnedSkills(library)
    [row] = inspect_skills(library, tmp_path, management=True)[1]
    learned.transfer_maintenance({NAME: row["digest"]}, workspace=tmp_path)
    assert stat.S_IMODE((learned.home / "index.json").stat().st_mode) == expected & 0o600


def test_name_change_cannot_hide_a_user_skill(library):
    tools = tools_for(library)
    save(tools, "user", "create", content=skill(NAME))
    original = library.view(NAME)
    result = asyncio.run(tools.execute("skill_manage", {
        "action": "patch", "name": NAME, "origin": "user",
        "old_string": "name: " + NAME, "new_string": "name: other-name",
    }))
    assert "name" in result["error"]
    assert library.view(NAME) == original
    assert NAME in {item["name"] for item in library.list()}
    save(tools, "user", "patch", old_string="description:", new_string="description: Revised")
    assert "description: Revised" in library.view(NAME)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_attachment_can_be_patched_and_undone_byte_for_byte(library, newline):
    tools = tools_for(library)
    save(tools, "auto", "create", content=skill(NAME))
    original = f"第一行{newline}second{newline}"
    first = save(tools, "auto", "write_file", file_path=ATTACHMENT, content=original)
    path = library.root / "learned" / NAME / ATTACHMENT
    assert path.read_bytes() == original.encode()
    reopened = SkillStore(library.root)
    assert LearnedSkills(reopened).changeable(NAME)
    assert reopened.view(NAME, ATTACHMENT) == original
    updated = save(tools, "auto", "patch", file_path=ATTACHMENT,
                   old_string=original, new_string="updated\n")
    assert path.read_bytes() == b"updated\n"
    LearnedSkills(reopened).undo(updated["run_id"])
    assert path.read_bytes() == original.encode()
    LearnedSkills(reopened).undo(first["run_id"])
    assert not path.exists()


def test_failed_replace_only_cleans_up_its_own_temporary_file(library, monkeypatch):
    library.create(NAME, skill(NAME), "user")
    for suffix in ("", ".tmp"):
        library.write_file(NAME, ATTACHMENT + suffix, "before" + suffix)
    directory = library.root / "user" / NAME / "references"
    before = {path.name: path.read_bytes() for path in directory.iterdir()}

    def reject_replace(*_):
        raise OSError("fixture interruption")

    monkeypatch.setattr(os, "replace", reject_replace)
    with pytest.raises(OSError, match="fixture interruption"):
        library.write_file(NAME, ATTACHMENT, "after")
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_real_external_change_still_prevents_undo_of_a_crlf_attachment(library):
    tools = tools_for(library)
    save(tools, "auto", "create", content=skill(NAME))
    saved = save(tools, "auto", "write_file", file_path=ATTACHMENT, content="original\r\n")
    path = library.root / "learned" / NAME / ATTACHMENT
    path.write_bytes(b"external\r\n")
    with pytest.raises(ValueError, match="Undo conflict"):
        LearnedSkills(library).undo(saved["run_id"])
    assert path.read_bytes() == b"external\r\n"


def test_crlf_attachment_undo_after_maintenance_transfer(library, tmp_path):
    from agent.runtime.skill_health import inspect_skills

    library.create(NAME, skill(NAME), "user")
    library.write_file(NAME, ATTACHMENT, "First\r\nSecond\r\n")
    path = library.root / "user" / NAME / ATTACHMENT
    expected = b"First\r\nSecond\r\n"
    assert path.read_bytes() == expected
    [row] = inspect_skills(library, tmp_path, management=True)[1]
    journal = LearnedSkills(library)
    journal.transfer_maintenance({NAME: row["digest"]}, workspace=tmp_path)
    saved = journal.manage("patch", NAME, file_path=ATTACHMENT, old_string="First", new_string="Revised")
    assert path.read_bytes() == b"Revised\r\nSecond\r\n"
    journal.undo(saved["run_id"])
    assert path.read_bytes() == expected


def _transferred_attachment(library, workspace, *, legacy):
    from agent.runtime.skill_health import inspect_skills

    library.create(NAME, skill(NAME), "user")
    library.write_file(NAME, ATTACHMENT, "First\nSecond\n")
    [row] = inspect_skills(library, workspace, management=True)[1]
    learned = LearnedSkills(library)
    record = learned.transfer_maintenance({NAME: row["digest"]}, workspace=workspace)
    if legacy:
        # Older transfers stored universal-newline snapshots even when the actual
        # attachment kept CRLF on disk. The user did not edit it after transfer.
        record.pop("exact_attachments", None)
        record["state_after"]["skills"][NAME].pop("exact_attachments", None)
        learned._json(learned.home / "index.json", record["state_after"])
        learned._json(learned.home / "runs" / (record["id"] + ".json"), record)
    path = library.root / "user" / NAME / ATTACHMENT
    path.write_bytes(b"First\r\nSecond\r\n")
    return path, record


def test_legacy_transfer_preserves_unchanged_crlf_through_edit_and_both_undos(library, tmp_path):
    from agent.runtime.skill_health import inspect_skills

    path, transfer = _transferred_attachment(library, tmp_path, legacy=True)
    original = path.read_bytes()
    reopened = LearnedSkills(SkillStore(library.root))
    [row] = inspect_skills(reopened.skills, tmp_path, management=True)[1]
    assert row["changeable"] and all(issue["kind"] != "external_change" for issue in row["issues"])
    saved = reopened.manage("patch", NAME, file_path=ATTACHMENT, old_string="First", new_string="Later")
    assert path.read_bytes() == b"Later\r\nSecond\r\n"
    reopened.undo(saved["run_id"])
    assert path.read_bytes() == original and reopened.changeable(NAME)
    reopened.undo(transfer["id"], skill=NAME)
    assert path.read_bytes() == original
    assert reopened.maintenance(NAME).owner == "user"


@pytest.mark.parametrize("legacy", [True, False])
def test_real_edit_after_transfer_prevents_maintenance_and_undo(library, tmp_path, legacy):
    path, transfer = _transferred_attachment(library, tmp_path, legacy=legacy)
    if legacy:
        path.write_bytes(b"New user content\r\n")
    # For modern transfers even a newline-only change is observable.
    contents = path.read_bytes()
    reopened = LearnedSkills(SkillStore(library.root))
    assert reopened.maintenance(NAME).reason == "external"
    with pytest.raises(ValueError, match="Undo conflict"):
        reopened.undo(transfer["id"])
    assert path.read_bytes() == contents


def test_legacy_transfer_recovery_does_not_rewrite_unchanged_crlf(library, tmp_path):
    path, transfer = _transferred_attachment(library, tmp_path, legacy=True)
    original = path.read_bytes()
    learned = LearnedSkills(library)
    learned._json(learned.home / "journal.json", {**transfer, "status": "applying"})
    reopened = LearnedSkills(SkillStore(library.root))
    assert path.read_bytes() == original
    assert reopened.maintenance(NAME).owner == "user"
    assert not (learned.home / "journal.json").exists()


@pytest.mark.parametrize("external", [False, True])
def test_reopening_a_legacy_interrupted_patch_preserves_the_unwritten_original(library, tmp_path, external):
    path, transfer = _transferred_attachment(library, tmp_path, legacy=True)
    learned = LearnedSkills(library)
    journal = learned.home / "journal.json"
    before = transfer["after"]
    after = {NAME: {**before[NAME], ATTACHMENT: "Revised\nSecond\n"}}
    learned._json(journal, {**transfer, "kind": "save", "status": "applying", "before": before, "after": after,
                            "state_before": transfer["state_after"]})
    if external:
        path.write_bytes(b"Actual edit\r\n")
        with pytest.raises(ValueError, match="Recovery conflict"):
            LearnedSkills(library)
        assert path.read_bytes() == b"Actual edit\r\n" and journal.exists()
    else:
        assert LearnedSkills(library).changeable(NAME)
        assert path.read_bytes() == b"First\r\nSecond\r\n" and not journal.exists()


def test_legacy_save_keeps_the_new_attachments_line_endings_in_a_mixed_tree(library, tmp_path):
    path, transfer = _transferred_attachment(library, tmp_path, legacy=True)
    original = path.read_bytes()
    # In the old save the existing file was read with universal newlines,
    # but the new attachment was recorded exactly as supplied.
    path.write_bytes(b"First\nSecond\n")
    learned = LearnedSkills(library)
    saved = learned.manage("write_file", NAME, file_path="references/extra.md", content="Third\r\n")
    record_path = learned.home / "runs" / (saved["run_id"] + ".json")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.pop("exact_attachments", None)
    record["state_after"]["skills"][NAME].pop("exact_attachments", None)
    learned._json(learned.home / "index.json", record["state_after"])
    learned._json(record_path, record)
    path.write_bytes(original)
    extra = path.with_name("extra.md")
    reopened = LearnedSkills(SkillStore(library.root))
    assert reopened.changeable(NAME) and extra.read_bytes() == b"Third\r\n"
    extra.write_bytes(b"Modified\r\n")
    assert reopened.maintenance(NAME).reason == "external"
    extra.write_bytes(b"Third\r\n")
    reopened.undo(saved["run_id"])
    assert path.read_bytes() == original and not extra.exists()
    reopened.undo(transfer["id"])
    assert path.read_bytes() == original and reopened.maintenance(NAME).owner == "user"


@pytest.mark.parametrize("legacy", [False, True])
def test_attachment_problem_survives_only_the_recorded_line_ending_rules(library, tmp_path, legacy):
    from agent.runtime.learning_scope import learning_scope, scope_key
    from agent.runtime.skill_health import _usage, inspect_skills, mark_problem
    from agent.runtime.skill_upkeep import _protected

    library.create(NAME, skill(NAME), "user")
    library.write_file(NAME, ATTACHMENT, "original\n")
    path = library.root / "user" / NAME / ATTACHMENT
    learned = LearnedSkills(library)
    key = scope_key(learning_scope(tmp_path))
    note = "Check this example"
    problem = mark_problem(library, NAME, note, file_path=ATTACHMENT)
    ledger = _usage(learned)
    if legacy:
        ledger["scopes"][key][NAME]["flags"][0].pop("exact_attachments", None)
        learned._json(learned.home / "usage.json", ledger)

    def check(expected):
        [row] = inspect_skills(library, tmp_path, management=True)[1]
        assert any(issue.get("id") == problem for issue in row["issues"]) is expected
        usage = _usage(learned)["scopes"][key][NAME]
        assert _protected(usage, learned._snapshot(NAME, category="user")) is expected

    check(True)
    path.write_bytes(b"original\r\n")
    check(legacy)
    if legacy:
        assert mark_problem(library, NAME, note, file_path=ATTACHMENT) == problem
        assert len(_usage(learned)["scopes"][key][NAME]["flags"]) == 1
    path.write_bytes(b"user edit\r\n")
    check(False)


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable bits")
@pytest.mark.parametrize("operation", ["patch", "write_file"])
@pytest.mark.parametrize(("origin", "mode", "expected"), [
    ("user", 0o750, 0o750), ("user", 0o600, 0o600), ("user", 0o4750, 0o750),
    ("auto", 0o700, 0o700), ("auto", 0o755, 0o700), ("auto", 0o600, 0o600),
])
def test_script_edits_keep_ordinary_execution_without_widening_access(library, operation, origin, mode, expected):
    tools = tools_for(library)
    save(tools, origin, "create", content=skill(NAME))
    relative = "scripts/helpers/sample.py"
    category = "learned" if origin == "auto" else "user"
    script = library.root / category / NAME / relative
    before, after = "# original\r\n", "# revised\r\n"
    save(tools, origin, "write_file", file_path=relative, content=before)
    assert not (script.stat().st_mode & 0o111)
    script.chmod(mode)
    arguments = (dict(old_string="original", new_string="revised") if operation == "patch"
                 else dict(content=after))
    updated = save(tools, origin, operation, file_path=relative, **arguments)
    assert script.read_bytes() == after.encode()
    assert stat.S_IMODE(script.stat().st_mode) == expected

    if origin == "auto":
        journal = LearnedSkills(SkillStore(library.root))
        journal.undo(updated["run_id"])
        assert all(not (p.stat().st_mode & 0o177) for p in journal.home.rglob("*.json"))
    else:
        library.restore_file(NAME, relative, before)
    assert script.read_bytes() == before.encode()
    assert stat.S_IMODE(script.stat().st_mode) == expected


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable bits")
@pytest.mark.parametrize("mode_before_undo", [0o700, 0o600])
def test_script_undo_respects_current_permissions(library, mode_before_undo):
    tools = tools_for(library)
    save(tools, "auto", "create", content=skill(NAME))
    path = "scripts/main.sh"
    save(tools, "auto", "write_file", file_path=path, content="# before\n")
    script = library.root / "learned" / NAME / path
    script.chmod(0o700)
    changed = save(tools, "auto", "patch", file_path=path, old_string="before", new_string="after")
    script.chmod(mode_before_undo)
    LearnedSkills(SkillStore(library.root)).undo(changed["run_id"])
    assert script.read_bytes() == b"# before\n"
    assert stat.S_IMODE(script.stat().st_mode) == mode_before_undo
