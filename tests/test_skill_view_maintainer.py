import asyncio
import json

import pytest

from agent.runtime.card_skill import card_skill_content
from agent.runtime.core_rules import core_skill_content
from agent.runtime.skill_provenance import learning_home
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools


MODEL_LINE = "[技能 {name} · 模型维护] 可用 skill_manage（origin=auto）修正已确认的错漏。\n"
USER_LINE = "[技能 {name} · 用户维护] 未经用户授权不可修改，可提出修订建议。\n"


@pytest.fixture
def registry(tmp_path):
    tools = ToolRegistry()
    register_skill_tools(tools, SkillStore(tmp_path / "skills"))
    return tools


def execute(registry, tool, **arguments):
    result = asyncio.run(registry.execute(tool, arguments))
    assert not result["error"], result["error"]
    return result["output"]


def create(registry, tmp_path, name="local-check", origin="auto"):
    body = f"---\nname: {name}\ndescription: Verify a local installation.\n---\n\nCompare the installed versions.\n"
    execute(registry, "skill_manage", action="create", name=name, origin=origin, content=body)
    return tmp_path / "skills" / ("learned" if origin == "auto" else "user") / name / "SKILL.md"


def test_automatic_skill_shows_model_maintainer(registry, tmp_path):
    path = create(registry, tmp_path)
    assert execute(registry, "skill_view", name="local-check") == (
        MODEL_LINE.format(name="local-check") + path.read_text(encoding="utf-8")
    )


def test_externally_edited_skill_explains_protection(registry, tmp_path):
    path = create(registry, tmp_path)
    body = path.read_text(encoding="utf-8") + "\nCheck the local configuration too.\n"
    path.write_text(body, encoding="utf-8")
    line, content = execute(registry, "skill_view", name="local-check").split("\n", 1)
    assert "模型维护，此处不能改" in line and "外部" in line and content == body


def test_user_skill_shows_user_maintainer(registry, tmp_path):
    path = create(registry, tmp_path, origin="user")
    assert execute(registry, "skill_view", name="local-check") == (
        USER_LINE.format(name="local-check") + path.read_text(encoding="utf-8")
    )


def test_view_leaves_a_damaged_journal_index_and_skill_untouched(registry, tmp_path):
    path = create(registry, tmp_path)
    home = learning_home(tmp_path / "skills")
    journal = home / "journal.json"
    journal.write_bytes(b"interrupted journal")
    before = {p: p.read_bytes() for p in (journal, home / "index.json", path)}
    body = execute(registry, "skill_view", name="local-check")
    assert {p: p.read_bytes() for p in before} == before
    assert body == MODEL_LINE.format(name="local-check") + before[path].decode("utf-8")


def test_incomplete_ownership_entries_keep_the_skill_readable(registry, tmp_path):
    paths = {name: create(registry, tmp_path, name) for name in ("first-check", "second-check")}
    index = learning_home(tmp_path / "skills") / "index.json"
    state = json.loads(index.read_text(encoding="utf-8"))
    del state["skills"]["first-check"]["digest"]
    del state["skills"]["second-check"]["scope"]
    index.write_text(json.dumps(state), encoding="utf-8")
    views = {name: execute(registry, "skill_view", name=name) for name in paths}
    for name, path in paths.items():
        line, content = views[name].split("\n", 1)
        assert "模型维护，此处不能改" in line and "不完整" in line
        assert content == path.read_text(encoding="utf-8")


def test_mixed_case_name_shows_normalized_maintainer(registry, tmp_path):
    path = create(registry, tmp_path)
    assert execute(registry, "skill_view", name="Local-Check") == (
        MODEL_LINE.format(name="local-check") + path.read_text(encoding="utf-8")
    )


def test_supporting_file_is_returned_verbatim(registry, tmp_path):
    path = create(registry, tmp_path)
    relative = "references/notes.md"
    execute(registry, "skill_manage", action="write_file", name="local-check", origin="auto",
            file_path=relative, content="# Notes\n\nCheck both paths.\n")
    assert execute(registry, "skill_view", name="local-check", file_path=relative) == (
        (path.parent / relative).read_text(encoding="utf-8")
    )


def test_core_skill_is_returned_verbatim(registry):
    assert execute(registry, "skill_view", name="astra-core") == core_skill_content()


def test_unlisted_card_skill_is_returned_verbatim_in_either_case(registry, monkeypatch):
    monkeypatch.delenv("ASTRA_UI_SURFACE", raising=False)
    for name in ("interactive-cards", "Interactive-Cards"):
        assert execute(registry, "skill_view", name=name) == card_skill_content()
