"""Shared procedures travel between projects. Conversation evidence does not."""

import asyncio
import json
import platform
import subprocess
from types import SimpleNamespace

import pytest

from agent.cli.conversation_commands import register_conversation_tools
from agent.cli.learning_commands import execute_learning_command
from agent.cli.skill_commands import execute_skill_command
from agent.runtime.learning import LearningStore
from agent.runtime.learning_scope import learning_scope, scope_key
from agent.runtime.skill_curation import SkillCurator
from agent.runtime.skill_learning import LearnedSkills, _digest
from agent.runtime.skill_migration import migrate_legacy
from agent.runtime.skill_review import Review
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import action, skill
from test_skill_inventory import snapshot
from test_skill_review import case as case, command as review_command
from test_skill_upkeep import DAY, allow, auto as auto, decide
from test_skill_visibility import change
from tests.learning_fixtures import stage_legacy_proposal
from wiki_p2_support import wiki_home as wiki_home

NAME = "shared-guide"
FILE = "references/guide.md"
PATCH = dict(action="patch", old_string="Step one.", new_string="Revised.")


def scope(work):
    return scope_key(learning_scope(work))


def tools_for(store, work, learning=None):
    tools = ToolRegistry()
    markers = [{"role": "user", "content": "USER_" + work.name},
               {"role": "tool", "name": "execute_shell", "content": "RESULT_" + work.name}]
    register_skill_tools(tools, store, workspace=work.resolve, messages=lambda: markers,
                         session_id=lambda: str(work / ("SESSION_" + work.name)),
                         learning_getter=(lambda: learning) if learning else None)
    register_conversation_tools(SimpleNamespace(
        tools=tools, skill_store=store, _source_tracking_workdir=work.resolve, task_store=None,
        context=SimpleNamespace(messages=markers, session_path="test")))
    return tools


def call(tools, tool="skill_view", *, fail=False, **args):
    if tool != "skills_list":
        args.setdefault("name", NAME)
    if tool == "skill_manage":
        args.setdefault("origin", "auto")
    result = asyncio.run(tools.execute(tool, args))
    assert bool(result["error"]) == fail, result
    return result["error"] if fail else result["output"]


def learn(h, work, *args, fail=False):
    text, error = asyncio.run(execute_learning_command(
        h.learning, h.store, list(args), agent=SimpleNamespace(_source_tracking_workdir=work.resolve)))
    assert bool(error) == fail, (text, error)
    return error or text


def save(tools, **args):
    return json.loads(call(tools, "skill_manage", **args))["run_id"]


def update(h, edit):
    state = h.learned._state()
    edit(state["skills"][NAME])
    h.learned._json(h.learned.home / "index.json", state)


@pytest.fixture
def shared(tmp_path, monkeypatch, request):
    x, y = tmp_path / "west", tmp_path / "east"
    for work in (x, y):
        subprocess.run(["git", "init", "-q", str(work)], check=True)
    monkeypatch.chdir(x)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home-x"))
    monkeypatch.setenv("LEARNING_REVIEW_MODE", "review")
    root = x / ".astra/skills" if getattr(request, "param", "") == "standard" else tmp_path / "custom/skills"
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "1")
    monkeypatch.setenv("AGENT_SKILLS_PATH", str(root))
    monkeypatch.setenv("AGENT_LEARNING_PATH", str(root.parent / "learning.db"))
    store = SkillStore()
    learned = LearnedSkills(store)
    store.create(NAME, skill(NAME, "Step one."), "operations")
    store.write_file(NAME, FILE, "Guide.")
    files = learned._snapshot(NAME, category="operations")
    selected = {NAME: _digest(files)}
    grant = learned.transfer_maintenance(selected, workspace=x)
    return SimpleNamespace(x=x, y=y, a=tools_for(store, x), b=tools_for(store, y), store=store,
                           learned=learned, selected=selected, grant=grant["id"], files=files,
                           learning=LearningStore(tmp_path / "home-x/learning.db"))


def test_current_catalog_and_ordinary_saves_and_undo(shared, monkeypatch):
    h = shared
    monkeypatch.chdir(h.y)
    assert "[auto] [operations] shared-guide" in execute_skill_command(h.store, [])[0]
    assert "shared-guide [auto]" in execute_skill_command(h.store, ["health", NAME])[0]
    assert "model-maintainable" in execute_skill_command(h.store, ["health", "--preview", NAME])[0]
    assert "模型维护]" in call(h.b) and "共享" in call(h.b)
    assert call(h.b, file_path=FILE) == "Guide."
    assert "origin=auto" in call(h.b, "skill_manage", origin="user", fail=True, **PATCH)
    assert "reason" in call(h.b, "skill_manage", reason="unsupported", fail=True, **PATCH)
    first = save(h.a, **PATCH)
    second = save(h.b, action="patch", old_string="Revised.", new_string="Double check.")
    third = save(h.b, action="write_file", file_path=FILE, content="New guide.")
    assert call(h.a, file_path=FILE) == "New guide."
    fourth = save(h.a, action="patch", old_string="Double check.", new_string="Final.")
    path = h.store.root / "operations" / NAME / "SKILL.md"
    assert "Final." in path.read_text() == h.store.view(NAME, workspace=h.y)
    assert "astra_learning_scope" not in path.read_text()
    meta = h.learned._state()["skills"][NAME]
    assert meta["scope"] == scope(h.x) and meta["platform"] == platform.system() and meta["shared"] is True
    assert not (h.store.root / "learned").exists()
    before = snapshot(h.store.root), h.learned._state()
    assert "conflict" in learn(h, h.y, "undo", third, fail=True).lower()
    assert (snapshot(h.store.root), h.learned._state()) == before
    reverse = learn(h, h.y, "undo", fourth).split()[-1]
    for rid in (reverse, h.grant):
        for operation in ("history", "undo"):
            learn(h, h.y, operation, rid, fail=True)
        assert rid in learn(h, h.x, "history", rid)
    for rid in (third, second, first):
        learn(h, h.y, "undo", rid)
    assert h.learned._snapshot(NAME) == h.files
    reverse_grant = learn(h, h.x, "undo", h.grant).split()[-1]
    learn(h, h.y, "undo", reverse_grant, fail=True)
    assert "用户维护" in call(h.b)


def test_evidence_is_local_in_both_history_forms_and_manual_review(shared):
    h = shared
    first = save(h.a, **PATCH)
    second = save(h.b, action="write_file", file_path=FILE, content="Public.")
    for local, remote, own, other in [(h.x, h.y, first, second), (h.y, h.x, second, first)]:
        listing = learn(h, local, "history")
        own_detail = learn(h, local, "history", own)
        other_detail = learn(h, local, "history", other)
        assert own in listing and other in listing and other in other_detail
        for marker in ("USER_", "RESULT_", "SESSION_"):
            assert marker + local.name in own_detail and marker + local.name in listing
            assert marker + remote.name not in listing + other_detail + str(h.learned.history(workspace=local))
        assert str(remote) not in other_detail and "state_before" not in other_detail
        assert set(json.loads(other_detail)[0]["actions"][0]) == {"name", "action", "file"}
    manual = call(h.a, "skill_review_snapshot")
    assert "USER_west" in manual and "RESULT_west" in manual and "SESSION_west" in manual
    assert "east" not in manual and "Public." in manual
    assert "west" not in call(h.b, "skill_review_snapshot", fail=True)
    assert not json.loads(call(h.b, "skill_review_snapshot", name=""))["items"]
    assert "east" not in str(h.learned._state()["skills"][NAME]["sources"])
    # An adapter with a missing workspace must never get the internal journal.
    agent = SimpleNamespace(_source_tracking_workdir=lambda: None)
    text, error = asyncio.run(execute_learning_command(h.learning, h.store, ["history"], agent=agent))
    assert not text and error and "west" not in error and "east" not in error


def test_unconfirmed_advice_points_to_the_user_for_both_origins(shared):
    h = shared
    update(h, lambda m: m.pop("platform", None))
    messages = [call(h.b)] + [call(h.b, "skill_manage", origin=origin, fail=True, **PATCH)
                              for origin in ("auto", "user")]
    for text in messages:
        assert "请用户在原工作区确认维护权" in text
        assert "transfer_maintenance" not in text


def test_old_custom_library_requires_original_confirmation(shared):
    h = shared
    update(h, lambda m: m.pop("platform", None))
    old = h.learned._state()
    view = call(h.b)
    assert "模型维护，此处不能改" in view and "原工作区" in view
    assert h.learned._state() == old
    for origin in ("auto", "user"):
        assert "原工作区" in call(h.b, "skill_manage", origin=origin, fail=True, **PATCH)
    with pytest.raises(ValueError):
        h.learned.transfer_maintenance(h.selected, workspace=h.y)
    record = h.learned.transfer_maintenance(h.selected, workspace=h.x)
    assert record["kind"] == "transfer_maintenance"
    assert h.learned.transfer_maintenance(h.selected, workspace=h.x) == {}
    assert h.learned.changeable(NAME, workspace=h.y)
    learn(h, h.y, "undo", record["id"], fail=True)
    learn(h, h.x, "undo", record["id"])
    assert h.learned._state() == old
    rid = save(h.a, **PATCH)
    assert h.learned.changeable(NAME, workspace=h.y)
    learn(h, h.y, "undo", rid)
    assert h.learned._state() == old


@pytest.mark.parametrize("shared", ["standard"], indirect=True)
def test_standard_checkout_proves_old_platform_without_read_migration(shared):
    h = shared
    assert h.store.root == h.x / ".astra/skills"
    update(h, lambda m: m.pop("platform", None))
    before = h.learned._state()
    assert "模型维护]" in call(h.b)
    assert learn(h, h.y, "history") and h.learned._state() == before
    rid = save(h.b, **PATCH)
    assert h.learned._state()["skills"][NAME]["platform"] == platform.system()
    learn(h, h.y, "undo", rid)
    assert h.learned._state() == before


@pytest.mark.parametrize("shared", ["standard", "custom"], indirect=True)
@pytest.mark.parametrize("legacy", [False, True])
def test_different_home_same_library_foreign_platform_cannot_claim(shared, monkeypatch, legacy):
    h = shared
    if legacy:
        update(h, lambda m: m.pop("platform", None))
    rid = save(h.a, **PATCH) if not legacy else h.grant
    before = h.learned._state()
    system = "Windows" if platform.system() != "Windows" else "Linux"
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setenv("ASTRA_HOME", str(h.y / "other-home"))
    other = SkillStore()
    assert other.root == h.store.root
    for work in (h.x, h.y):
        tools = tools_for(other, work)
        line, body = call(tools).split("\n", 1)
        assert "模型维护，此处不能改" in line and "平台" in line
        assert body == h.store.view(NAME, workspace=work)
        for origin in ("auto", "user"):
            error = call(tools, "skill_manage", origin=origin, fail=True, action="write_file", file_path=FILE, content="No")
            assert "平台" in error and "origin=auto" not in error
        with pytest.raises(ValueError):
            h.learned.transfer_maintenance({NAME: _digest(h.learned._snapshot(NAME))}, workspace=work)
        for op in ("history", "undo"):
            learn(h, work, op, rid, fail=True)
    assert h.learned._state() == before


@pytest.mark.parametrize("value", ["", None, [], "unknown", "  ", 123])
def test_malformed_platform_never_treated_as_missing(shared, value):
    h = shared
    update(h, lambda m: m.update(platform=value))
    assert not h.learned.changeable(NAME, workspace=h.x)
    assert not h.learned.changeable(NAME, workspace=h.y)
    with pytest.raises(ValueError):
        h.learned.transfer_maintenance(h.selected, workspace=h.x)


@pytest.mark.parametrize("state", ["archive", "broken", "dormant"])
def test_local_visibility_applies_to_every_entry_point(shared, monkeypatch, state):
    h = shared
    rid = save(h.a, **PATCH)
    monkeypatch.chdir(h.y)
    change(h.store, state, NAME)
    assert NAME not in call(h.b, "skills_list")
    assert "模型维护]" in call(h.a)
    if state == "dormant":
        assert NAME in call(h.b, "skills_list", query=NAME)
        assert "模型维护]" in call(h.b)
        save(h.b, action="write_file", file_path=FILE, content="Still active.")
        return
    assert NAME not in call(h.b, "skills_list", query=NAME)
    for file in ("SKILL.md", FILE):
        call(h.b, file_path=file, fail=True)
    for origin in ("auto", "user"):
        call(h.b, "skill_manage", origin=origin, fail=True, action="write_file", file_path=FILE, content="No")
    for operation in ("history", "undo"):
        learn(h, h.y, operation, rid, fail=True)
    assert call(h.a, file_path=FILE) == "Guide."
    save(h.a, action="write_file", file_path=FILE, content="New.")


@pytest.mark.parametrize("shared_flag", [False, None, "true"])
def test_private_index_without_header_cannot_be_bypassed(shared, shared_flag):
    h = shared
    update(h, lambda m: m.pop("shared") if shared_flag is None else m.update(shared=shared_flag))
    assert NAME not in call(h.b, "skills_list")
    for file in ("SKILL.md", FILE):
        call(h.b, file_path=file, fail=True)
    for origin in ("auto", "user"):
        error = call(h.b, "skill_manage", origin=origin, fail=True, **PATCH)
        assert "origin=auto" not in error and NAME not in error
    assert h.learned._snapshot(NAME) == h.files


@pytest.mark.parametrize(("issue", "reason"), [
    ("external", "外部"), ("pinned", "固定"), ("sources", "来源"), ("moved", "位置"),
    ("off", "/learn mode review"), ("getter", "/learn mode review"),
])
def test_advice_agrees_with_both_origins_and_does_not_create_settings(shared, issue, reason):
    h = shared
    tools = h.a
    folder = h.store.root / "operations" / NAME
    if issue == "external":
        (folder / FILE).write_text("Changed externally.")
    elif issue == "pinned":
        (folder / "SKILL.md").write_text(h.files["SKILL.md"].replace("description:", "pinned: true\ndescription:"))
        update(h, lambda m: m.update(digest=_digest(h.learned._snapshot(NAME))))
    elif issue == "sources":
        update(h, lambda m: m.pop("sources"))
    elif issue == "moved":
        folder.rename(h.store.root / NAME)
    else:
        learning = h.learning if issue == "getter" else LearningStore(h.store.root.parent / "learning.db")
        learning.set_mode("off")
        if issue == "getter":
            tools = tools_for(h.store, h.x, learning)
        assert h.learned.changeable(NAME, workspace=h.x)
    before = snapshot(h.store.root.parent)
    line = call(tools).splitlines()[0]
    assert "模型维护，此处不能改" in line and reason in line
    for origin in ("auto", "user"):
        error = call(tools, "skill_manage", origin=origin, fail=True, **PATCH)
        assert reason in error and "origin=auto" not in error
    after = snapshot(h.store.root.parent)
    for files in (before, after):
        for path in list(files):
            if path.name in {"usage.json", "usage.lock", "maintenance.lock"}:
                del files[path]
    assert before == after


def test_damaged_index_and_journal_read_no_recovery_or_mode_initialization(shared):
    h = shared
    index = h.learned.home / "index.json"
    journal = h.learned.home / "journal.json"
    journal.write_bytes(b"damaged")
    before = snapshot(h.learned.home)
    assert "模型维护]" in call(h.a)
    learn(h, h.x, "history")
    assert not (h.store.root.parent / "learning.db").exists()
    assert all(snapshot(h.learned.home)[path] == data for path, data in before.items())
    index.write_bytes(b"invalid")
    view = call(h.a)
    assert "无法确认" in view and view.endswith(h.files["SKILL.md"])
    assert index.read_bytes() == b"invalid" and journal.read_bytes() == b"damaged"


def test_legacy_custom_save_requires_proof_for_historical_version(shared):
    h = shared
    rid = save(h.a, **PATCH)
    path = h.learned.home / "runs" / (rid + ".json")
    record = json.loads(path.read_text())
    record["source"].pop("scope")
    record["actions"][0]["reason"] = "OLD_PRIVATE_REASON"
    for key in ("state_before", "state_after"):
        record[key]["skills"][NAME].pop("platform")
    meta = record["state_after"]["skills"][NAME]
    meta["sources"][-1].pop("scope")
    h.learned._json(path, record)
    h.learned._json(h.learned.home / "index.json", record["state_after"])
    assert "USER_west" in learn(h, h.x, "history", rid)
    assert "USER_west" in call(h.a, "skill_review_snapshot")
    learn(h, h.y, "history", rid, fail=True)
    h.learned.transfer_maintenance({NAME: meta["digest"]}, workspace=h.x)
    # A later confirmation is not evidence of an older unverified platform.
    learn(h, h.y, "history", rid, fail=True)
    assert "USER_west" in call(h.a, "skill_review_snapshot")


@pytest.mark.parametrize("shared", ["standard"], indirect=True)
def test_legacy_standard_history_filters_unknown_fields_and_unmarked_sources(shared):
    h = shared
    rid = save(h.a, **PATCH)
    path = h.learned.home / "runs" / (rid + ".json")
    record = json.loads(path.read_text())
    record["source"].pop("scope")
    record["actions"][0].update(reason="PRIVATE_REASON", path=str(h.x))
    for key in ("state_before", "state_after"):
        record[key]["skills"][NAME].pop("platform")
    record["state_after"]["skills"][NAME]["sources"][-1].pop("scope")
    h.learned._json(path, record)
    h.learned._json(h.learned.home / "index.json", record["state_after"])
    before = snapshot(h.learned.home / "runs")
    assert "USER_west" in learn(h, h.x, "history", rid)
    text = learn(h, h.y, "history", rid)
    assert rid in text and NAME in text and all(s not in text for s in ["west", "PRIVATE_REASON", str(h.x)])
    assert snapshot(h.learned.home / "runs") == before
    learn(h, h.y, "undo", rid)
    assert h.learned._snapshot(NAME) == h.files and "platform" not in h.learned._state()["skills"][NAME]


def test_mixed_review_and_merge_stay_local_and_keep_source_scope(shared):
    h = shared
    h.learned.manage("create", "private-west", content=skill("private-west", "SECRET_BODY"))
    save(h.b, **PATCH)
    curator = SkillCurator(None, h.learned)
    with h.learned.locked():
        batch = curator.prepare(workspace=h.x)
        record = curator.apply(batch, {"actions": [
            action("rewrite", NAME, content=skill(NAME, "New.")), action("keep", "private-west")]})
    for command in ("history", "undo"):
        learn(h, h.y, command, record["id"], fail=True)
    learn(h, h.y, "undo", record["id"], NAME, fail=True)
    assert "private-west" not in learn(h, h.y, "history")
    learn(h, h.x, "undo", record["id"], NAME)
    # Exercise the manual projection independently from the new reference-only write path.
    update(h, lambda m: m["sources"].append({"scope": scope(h.y), "excerpt": "PRIVATE_EAST"}))
    other = "second-guide"
    h.store.create(other, skill(other), "user")
    h.learned.transfer_maintenance({other: _digest({"SKILL.md": h.store.view(other)})}, workspace=h.x)
    with h.learned.locked():
        batch = curator.prepare(workspace=h.x)
        assert "PRIVATE_EAST" not in str(batch["items"])
        merged = curator.apply(batch, {"actions": [
            action("merge", other, NAME, content=skill(other, "Common.")), action("keep", "private-west")]})
    sources = h.learned._state()["skills"][other]["sources"]
    assert {"scope": scope(h.y), "excerpt": "PRIVATE_EAST"} in sources
    assert "PRIVATE_EAST" not in call(h.a, "skill_review_snapshot", name=other)
    assert "PRIVATE_EAST" not in learn(h, h.x, "history")
    for command in ("history", "undo"):
        learn(h, h.y, command, merged["id"], fail=True)
    learn(h, h.x, "undo", merged["id"])


@pytest.mark.parametrize("change_kind", ["files", "index"])
def test_cross_workspace_undo_preserves_later_changes(shared, change_kind):
    h = shared
    rid = save(h.a, **PATCH)
    if change_kind == "files":
        h.learned._path(NAME, FILE).write_text("External edit.")
    else:
        update(h, lambda m: m["sources"].append({"origin": "newer"}))
    before = snapshot(h.store.root), h.learned._state()
    assert "Undo conflict" in learn(h, h.y, "undo", rid, fail=True)
    assert (snapshot(h.store.root), h.learned._state()) == before


def test_shared_ownership_does_not_override_trust_or_create_permissions(shared, monkeypatch):
    h = shared
    save(h.b, action="create", name="only-east", content=skill("only-east"))
    assert "astra_learning_scope: " + scope(h.y) in h.store.view("only-east", workspace=h.y)
    assert "only-east" not in call(h.a, "skills_list")
    assert "only-east" not in learn(h, h.x, "history")
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "0")
    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", "")
    assert not h.store.can_read(h.store.root.parent)
    denied = tools_for(h.store, h.store.root.parent)
    call(denied, fail=True)
    call(denied, "skill_manage", fail=True, **PATCH)
    assert h.learned._snapshot(NAME) == h.files


def test_other_workspace_save_stays_on_original_idle_ledger(auto):
    h = auto
    y = h.root / "east"
    for work in (h.root, y):
        subprocess.run(["git", "init", "-q", str(work)], check=True)
    shared = skill(NAME, "Step one. " + ("Common steps. " * 470).strip())
    h.skills.create(NAME, shared, "development")
    h.learned.transfer_maintenance({NAME: _digest({"SKILL.md": shared})}, workspace=h.root)
    tools = tools_for(h.skills, y, h.learning)
    save(tools, action="patch", old_string="Step one.", new_string="New steps.")
    h.now += DAY

    original = h.book
    h.agent._source_tracking_workdir = y.resolve
    h.book = Review(h.agent)
    review_command(h, "auto")
    allow(h)
    assert h.book.enabled(h.book.state()) and h.book.rows()[NAME]["writes"] == 1
    h.tick()
    assert not h.sent and not h.job.pause
    h.agent._source_tracking_workdir = h.root.resolve
    h.book = original
    assert NAME not in original.rows()
    h.handler = lambda *_: {"actions": [decide("rewrite", NAME, content=skill(NAME, "Common steps."))]}
    h.tick()
    assert len(h.sent) == 1
    packet = json.loads(h.sent[0][1])
    assert set(packet["items"]) == {NAME}
    assert "New steps." in packet["items"][NAME]["content"]
    assert all(marker not in str(h.sent) for marker in ("USER_east", "SESSION_east", "RESULT_east", str(y)))
    rid = h.log()["last"]
    assert "Common steps." in h.skills.view(NAME, workspace=y)
    with pytest.raises(ValueError):
        h.learned.history(rid, workspace=y)
    with pytest.raises(ValueError):
        h.learned.undo(rid, workspace=y)
    h.learned.undo(rid, workspace=h.root)
    assert NAME in h.paused() and "New steps." in h.skills.view(NAME)


def test_repeated_foreign_edits_preserve_evidence_for_original_review(shared):
    h = shared
    save(h.a, **PATCH)
    for number in range(10):
        rid = save(h.b, action="write_file", file_path=FILE, content=f"Shared step {number}.")
    review = call(h.a, "skill_review_snapshot")
    assert "Shared step 9." in review and "USER_west" in review and "east" not in review
    sources = h.learned._state()["skills"][NAME]["sources"]
    assert {"scope": scope(h.y), "run_id": rid} in sources
    assert "east" not in str(sources)


def test_unknown_writer_on_new_save_does_not_fall_back_to_original_owner(shared):
    h = shared
    rid = save(h.b, **PATCH)
    path = h.learned.home / "runs" / (rid + ".json")
    record = json.loads(path.read_text())
    record["source"].pop("scope")
    h.learned._json(path, record)
    for work in (h.x, h.y):
        text = learn(h, work, "history", rid)
        assert rid in text and "east" not in text
    record["actions"][0]["file"] = str(h.y / "PRIVATE_PATH")
    h.learned._json(path, record)
    assert "PRIVATE_PATH" not in learn(h, h.x, "history", rid)


def test_empty_review_and_status_hide_skipped_names_in_another_workspace(shared):
    h = shared
    h.learned.manage("create", "private-west", content=skill("private-west", "Large " * 5000))
    curator = SkillCurator(None, h.learned)
    with h.learned.locked():
        batch = curator.prepare(workspace=h.x)
        record = curator.apply(batch, {"actions": [action("keep", NAME)]})
    assert "private-west" in learn(h, h.x, "status")
    assert "private-west" not in learn(h, h.y, "status")
    learn(h, h.y, "history", record["id"], fail=True)
    with h.learned.locked():
        empty = curator.apply(curator.prepare(workspace=h.y), {"actions": []})
    assert empty["id"] in learn(h, h.y, "history")
    for op in ("history", "undo"):
        learn(h, h.x, op, empty["id"], fail=True)


def test_external_index_change_between_undo_check_and_commit(shared, monkeypatch):
    h = shared
    rid = save(h.b, **PATCH)
    original = h.learned.commit

    def race(**kwargs):
        update(h, lambda m: m.update(external="preserve"))
        return original(**kwargs)

    monkeypatch.setattr(h.learned, "commit", race)
    before = snapshot(h.store.root)
    with pytest.raises(ValueError, match="index changed"):
        h.learned.undo(rid, workspace=h.y)
    assert snapshot(h.store.root) == before and h.learned._state()["skills"][NAME]["external"] == "preserve"


def test_migration_with_no_skill_files_and_its_reverse_stay_local(shared):
    h = shared
    stage_legacy_proposal(h.learning, "prior", "observation", {"content": "Local observation"}, "History")
    result = migrate_legacy(h.learning, h.learned)
    assert result["history_only"] == 1
    rid = result["run_id"]
    assert rid in learn(h, h.x, "history", rid)
    for op in ("history", "undo"):
        learn(h, h.y, op, rid, fail=True)
    reverse = learn(h, h.x, "undo", rid).split()[-1]
    learn(h, h.y, "undo", reverse, fail=True)
    assert reverse in learn(h, h.x, "history")


def test_learning_setting_uses_configured_archive_and_does_not_recreate_missing_db(shared, monkeypatch):
    h = shared
    h.learning.set_mode("off")
    monkeypatch.setenv("AGENT_LEARNING_PATH", str(h.learning.path))
    before = snapshot(h.learning.path.parent)
    assert "/learn mode review" in call(h.b)
    assert "/learn mode review" in call(tools_for(h.store, h.y, h.learning))
    assert snapshot(h.learning.path.parent) == before
    h.learning.path.unlink()
    monkeypatch.setenv("LEARNING_REVIEW_MODE", "off")
    assert "/learn mode review" in call(tools_for(h.store, h.y, h.learning))
    assert not h.learning.path.exists()
