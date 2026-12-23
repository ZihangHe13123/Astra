"""A local owner can delegate maintenance without moving installed skills."""

import asyncio
import json

import pytest

from agent.runtime.learning_scope import learning_scope, scoped_skill
from agent.runtime.skill_curation import SkillCurator
from agent.runtime.skill_health import inspect_skills
from agent.runtime.skill_learning import LearnedSkills, _digest
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import action, skill
from test_skill_review import NAME, case as case
from test_skill_upkeep import DAY, auto as auto, decide, keep
from wiki_p2_support import wiki_home as wiki_home


def inventory(store, work):
    return {r["name"]: r for r in inspect_skills(store, work, management=True)[1]}


@pytest.mark.parametrize("category", ["operations", "development", ""])
def test_grant_stays_at_original_path_and_preserves_read_scope(tmp_path, monkeypatch, category):
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    store = SkillStore(tmp_path / "skills")
    learned = LearnedSkills(store)
    store.create("original", skill("original", "Step one."), category)
    store.write_file("original", "references/guide.md", "Appendix")
    path = store.root / category / "original" / "SKILL.md"
    path.write_bytes(path.read_text().encode())  # Undo restores LF; Windows text writes start with CRLF.
    before = path.read_bytes(), path.stat().st_mtime_ns
    files = {"SKILL.md": path.read_text(), "references/guide.md": "Appendix"}
    grant = learned.transfer_maintenance({"original": _digest(files)}, workspace=tmp_path)
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)
    assert inventory(store, tmp_path)["original"]["changeable"]
    assert inventory(store, tmp_path)["original"]["scope"] == "shared"
    assert store.view("original", workspace=other) == files["SKILL.md"]
    assert learned.changeable("original", workspace=other)
    with pytest.raises(ValueError):
        learned.transfer_maintenance({"original": _digest(files)}, workspace=other)
    with pytest.raises(ValueError):
        learned.undo(grant["id"], workspace=other)
    tools = ToolRegistry()
    register_skill_tools(tools, store)
    result = asyncio.run(tools.execute("skill_view", {"name": "original"}))
    assert "模型维护" in result["output"] and "共享" in result["output"]
    result = asyncio.run(tools.execute("skill_manage", {"action": "patch", "origin": "auto", "name": "original",
                                                       "old_string": "Step one.", "new_string": "Verify first."}))
    assert not result["error"]
    saved = json.loads(result["output"])
    assert saved["category"] == (category or "general")
    assert "Verify first." in path.read_text() == store.view("original", workspace=other)
    assert store.view("original", "references/guide.md", workspace=other) == "Appendix"
    assert not (store.root / "learned" / "original").exists()
    with pytest.raises(ValueError, match="Undo conflict"):
        learned.undo(grant["id"])
    learned.undo(saved["run_id"])
    undo = learned.undo(grant["id"])
    assert inventory(store, tmp_path)["original"]["origin"] == "user"
    assert path.read_bytes() == before[0]
    learned.undo(undo["id"])
    assert learned.changeable("original") and path.read_bytes() == before[0]


def test_only_selected_current_versions_including_an_external_edit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = SkillStore(tmp_path / "skills")
    learned = LearnedSkills(store)
    store.create("shared-guide", skill("shared-guide"), "user")
    learned.manage("create", "local-check", content=skill("local-check"))
    path = learned._path("local-check")
    public = store.view("shared-guide")
    before = learned._state()
    path.write_text(path.read_text() + "\nCorrected locally.\n")
    assert not learned.changeable("local-check")
    selected = {"shared-guide": _digest({"SKILL.md": public}), "local-check": _digest(learned._snapshot("local-check"))}
    for extra in ({"astra-core": "x"}, {"interactive-cards": "x"}, {"local-check": "stale"}):
        with pytest.raises(ValueError):
            learned.transfer_maintenance({**selected, **extra}, workspace=tmp_path)
        assert learned._state() == before
    grant = learned.transfer_maintenance(selected, workspace=tmp_path)
    assert all(learned.changeable(n) for n in selected)
    assert learned.transfer_maintenance(selected, workspace=tmp_path) == {}
    assert "Corrected locally" in path.read_text()
    assert not learned.changeable("astra-core") and not learned.changeable("interactive-cards")
    store.create("future", skill("future"), "user")
    assert not learned.changeable("future")
    learned.undo(grant["id"], "local-check")
    assert "Corrected locally" in path.read_text()
    assert not learned.changeable("local-check") and learned.changeable("shared-guide")


def test_transfer_does_not_widen_a_scoped_file_or_mix_private_content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    store = SkillStore(tmp_path / "skills")
    learned = LearnedSkills(store)
    docs = {"local-guide": scoped_skill(skill("local-guide"), learning_scope(tmp_path)),
            "shared-guide": skill("shared-guide")}
    for name, doc in docs.items():
        store.create(name, doc, "operations")
    learned.transfer_maintenance({n: _digest({"SKILL.md": store.view(n)}) for n in docs}, workspace=tmp_path)
    curator = SkillCurator(None, learned)
    with learned.locked():
        batch = curator.prepare()
        with pytest.raises(ValueError, match="cannot be merged"):
            curator.apply(batch, {"actions": [action("merge", "shared-guide", "local-guide", content=skill("shared-guide"))]})
        record = curator.apply(batch, {"actions": [action("archive", "shared-guide"),
                                                   action("rewrite", "local-guide", content=skill("local-guide", "Revised"))]})
    assert "Revised" in store.view("local-guide")
    with pytest.raises(PermissionError):
        store.view("local-guide", workspace=other)
    store.create("shared-guide", skill("shared-guide", "Different"), "user")
    with pytest.raises(ValueError, match="Undo conflict"):
        learned.undo(record["id"])
    (store.root / "user" / "shared-guide" / "SKILL.md").unlink()
    learned.undo(record["id"])
    assert (store.root / "operations" / "shared-guide" / "SKILL.md").read_text() == docs["shared-guide"]
    assert store.view("shared-guide", workspace=other) == docs["shared-guide"]


def test_idle_review_keeps_shared_and_private_inputs_apart(auto):
    h = auto
    shared = skill("shared", ("Common steps. " * 480).strip())
    h.skills.create("shared", shared, "development")
    h.learned.transfer_maintenance({"shared": _digest({"SKILL.md": shared})}, workspace=h.root)
    h.now += DAY
    new = skill("shared", "Common steps.")
    h.handler = lambda *_: {"actions": [decide("rewrite", "shared", content=new)]}
    h.tick()
    assert NAME not in h.sent[0][1] and h.skills.view("shared") == new
    assert h.skills.view("shared", workspace=h.root.parent) == new
    rid = h.log()["last"]
    h.handler = keep
    h.now += DAY
    h.tick()
    assert NAME in h.sent[1][1] and "shared" not in h.sent[1][1]
    h.learned.undo(rid)
    assert h.skills.view("shared") == shared
