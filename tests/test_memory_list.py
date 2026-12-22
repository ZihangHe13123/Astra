import asyncio

import pytest

from agent.channels.router import active_channel
from agent.runtime import memory, memory_proposals as proposals
from agent.runtime.memory import MemoryStore
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry


@pytest.fixture
def world(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "s", workspace_key=lambda: "project-a")
    return store, registry


def call(registry, **args):
    return asyncio.run(registry.execute("memory", args))


def listing(registry, **args):
    result = call(registry, action="list", **args)
    assert not result["error"], result
    return result["output"]


def entry_ids(text):
    return {line.removeprefix("- #")[:8] for line in text.splitlines() if line.startswith("- #")}


def test_list_groups_scope_and_undated_core_file(world, monkeypatch):
    store, registry = world
    monkeypatch.setattr(memory.memory_records, "_now", lambda: "2026-02-10")
    store.migrate_core(apply=True)
    file_text = "Manual   entry " + "字" * 180
    (store.core_dir / "USER.md").write_text(file_text + "\n", encoding="utf-8")
    [file] = store._file_core_items("user")
    data = [
        ("user_fact", "Critical fixture", "critical"), ("user_fact", "Profile fixture", "about_user"),
        ("observation", "Standing notes", "notes"), ("preference", "Ordinary preference", ""),
        ("user_fact", "Ordinary fact", ""), ("observation", "Automatic old observation", ""),
        ("episode", "An episode", ""), ("task_ref", "Old task reference", ""),
    ]
    for kind, content, group in data:
        store.add_record(kind=kind, content=content, valid_from="2026-02-03", last_confirmed_at="2026-02-06",
                         metadata={"standing": group} if group else {})
    store.add_record(kind="observation", content="Only this project", valid_from="2026-02-04",
                     metadata={"scope": "project", "workspace_key": "project-a"})
    store.add_record(kind="observation", content="Other project", metadata={"scope": "project", "workspace_key": "project-b"})
    store.add_record(kind="user_fact", content="Expired entry", valid_until="2001-01-01")
    store.add_record(kind="user_fact", content="Conflicted entry", metadata={"conflict_state": "pending"})
    store.add_record(kind="user_fact", content="Other learning scope", metadata={"learning_verification": {"scope": {}}})
    forgotten = store.add_record(kind="user_fact", content="Forgotten entry")
    store.forget_record(forgotten.record_id)

    output = listing(registry)
    header, *lines = output.splitlines()
    counts = {"Must know": 1, "About the user": 1, "Long-term notes": 1, "Core files": 1,
              "Preferences": 1, "Facts": 1, "Observations": 2, "Episodes": 1, "Other": 1}
    assert [line.rstrip(":") for line in lines if line.rstrip(":") in counts] == list(counts)
    assert all(f"{title}: {count}" in header for title, count in counts.items())
    assert f"Standing: {len(store.standing_block('project-a')[0])}/{memory.STANDING_SECTION_CHARS} · dated by source conversation" in header
    assert f"- #{file['id'][:8]} {store._core_summary(file_text)}" in lines
    assert all(f"{content}（2026-02-06）" in output for _, content, _ in data)
    assert output.index("Only this project") < output.index("Automatic old observation")
    assert all(value not in output for value in ("Other project", "Expired entry", "Conflicted entry", "Other learning scope", "Forgotten entry"))
    assert output.endswith("Page 1/1.") and "Next:" not in output


@pytest.mark.parametrize("migrated", [False, True], ids=["before-migration", "after-migration"])
def test_list_pages_include_every_id_in_the_workspace_core_prompt(world, migrated):
    store, registry = world
    store.add_core("memory", "Original core convention")
    store.add_core("user", "Original core preference")
    if migrated:
        assert store.migrate_core(apply=True)["status"] == "migrated"
        for name in ("MEMORY.md", "USER.md"):
            (store.core_dir / name).write_text(f"Manual entry in {name}\n", encoding="utf-8")
    standing, _ = store.remember(kind="preference", summary="Standing convention", standing="notes")
    project, _ = store.remember(kind="episode", summary="Project decision", scope="project", workspace_key="project-a")
    for i in range(40):
        store.add_record(kind="observation", content=f"Legacy observation {i}")

    prompt_ids = entry_ids(store.format_core_prompt("project-a"))
    files = [entry for scope in ("memory", "user") for entry in store._file_core_items(scope)]
    assert len(files) == 2
    assert {entry["id"][:8] for entry in files} | {standing.record_id[:8], project.record_id[:8]} <= prompt_ids
    first = listing(registry)
    second = listing(registry, page=2)
    assert first.endswith('Page 1/2. Next: memory(action="list", page=2)') and second.endswith("Page 2/2.")
    assert project.record_id[:8] in entry_ids(second)
    assert prompt_ids <= entry_ids(first) | entry_ids(second)
    assert all(f"- #{entry['id'][:8]} {entry['content']}" in first.splitlines() for entry in files)


def test_weixin_lists_the_same_workspace_as_the_host_and_search(tmp_path, monkeypatch):
    host = tmp_path / "personal-thread"
    host.mkdir()
    monkeypatch.chdir(host)
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "off")
    workspace = memory.current_workspace_key()
    assert workspace
    store = MemoryStore(tmp_path / "memory.db")
    project, _ = store.remember(kind="preference", summary="Tidepool project convention", standing="notes",
                                scope="project", workspace_key=workspace)
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "s")
    normal = listing(registry)
    assert project.record_id[:8] in entry_ids(normal)
    assert f"Standing: {len(store.standing_block(workspace)[0])}/" in normal.splitlines()[0]
    token = active_channel.set("weixin")
    try:
        search = call(registry, action="search", query="Tidepool")
        weixin = listing(registry)
    finally:
        active_channel.reset(token)
    assert not search["error"] and f"#{project.record_id[:8]}" in search["output"]
    assert weixin.encode() == normal.encode()


@pytest.mark.parametrize("workspace", ["", "project-a"], ids=["global-only", "project-a"])
def test_list_only_includes_project_memories_from_the_resolved_workspace(tmp_path, workspace):
    store = MemoryStore(tmp_path / "memory.db")
    common, _ = store.remember(kind="user_fact", summary="Global fact")
    local, _ = store.remember(kind="user_fact", summary="First project", scope="project", workspace_key="project-a")
    store.remember(kind="user_fact", summary="Second project", scope="project", workspace_key="project-b")
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "s", workspace_key=lambda: workspace)
    expected = {common.record_id[:8]}
    if workspace == "project-a":
        expected.add(local.record_id[:8])
    assert entry_ids(listing(registry)) == expected


def test_standing_order_and_hidden_marker_match_the_rendered_section(world, monkeypatch):
    store, registry = world
    for text, date in [("Older note", "2024-01-01"), ("Newer note", "2025-01-01")]:
        store.add_record(kind="observation", content=text, metadata={"standing": "notes"}, last_confirmed_at=date)
    marked = store.add_record(kind="user_fact", content="Critical", metadata={"standing": "critical"})
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", 100)
    output = listing(registry)
    rows = [line for line in output.splitlines() if line.startswith("- #")]
    assert marked.record_id[:8] in rows[0] and "[not shown" not in rows[0]
    assert "Newer note" in rows[1] and "Older note" in rows[2]
    assert all(row.endswith(" [not shown: standing section full]") for row in rows[1:])
    assert "Core files" not in output


@pytest.mark.parametrize("width", [12, 160])
def test_list_pagination_obeys_both_limits_and_never_loses_group_headings(world, width):
    store, registry = world
    # Explicit source times: a coarse clock gives records saved together the same one.
    times = [f"2026-02-03T00:{i:02d}:00+00:00" for i in range(45)]
    records = [store.add_record(kind="observation", content=f"Fact {i:02d}".ljust(width, "文"),
                                valid_from=at, last_confirmed_at=at) for i, at in enumerate(times)]
    later = store.add_record(kind="episode", content="A single episode")
    first, second = listing(registry), listing(registry, page=2)
    assert first.endswith('Page 1/2. Next: memory(action="list", page=2)') and second.endswith("Page 2/2.")
    rows = [[line for line in text.splitlines() if line.startswith("- #")] for text in (first, second)]
    if width == 12:
        assert len(rows[0]) == 40
    else:
        assert len(rows[0]) < 40
    assert max(len(first), len(second)) <= 6000
    assert first.splitlines()[0] == second.splitlines()[0] and "Observations: 45" in first.splitlines()[0]
    assert [line.split()[1][1:] for page in rows for line in page] == [r.record_id[:8] for r in reversed(records)] + [later.record_id[:8]]
    assert "Episodes:" in second.splitlines() and "Observations:" not in second.splitlines()
    assert call(registry, action="list", page=3)["code"] == "invalid_arguments"


def test_empty_list_and_page_contract(world):
    _, registry = world
    assert listing(registry).endswith("Page 1/1.")
    for page in (0, -1, 1.5, "1", True, 2):
        assert call(registry, action="list", page=page)["code"] == "invalid_arguments"
    props = registry.get("memory").parameters["properties"]
    assert props["action"]["description"].endswith(" list shows every saved memory in scope, grouped (standing first), a page at a time.")
    assert props["page"]["minimum"] == 1 and props["page"]["description"] == "list: which page to show, from 1."


@pytest.mark.parametrize("entry", ["tool", "proposal"])
def test_different_existing_group_gets_full_notice_and_successful_demotion_does_not(world, monkeypatch, entry):
    store, registry = world
    record, _ = store.remember(kind="observation", summary="Original", standing="notes")
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", 80)
    notice = ("Saved, but not kept in view: the standing section is full." if entry == "tool"
              else " (saved without standing: the standing section is full)")

    def write(action, group, **args):
        payload = {"action": action, "standing": group, **args}
        if entry == "tool":
            result = call(registry, **payload)
            assert not result["error"]
            return result["output"]
        [pid] = store.record_store.add_proposals([(payload, [])], model="fixture")
        return proposals.accept_proposal(store, next(p for p in store.record_store.proposals() if p["id"] == pid))

    assert notice in write("remember", "about_user", kind="observation", scope="global", summary="Original", content="Original")
    assert store.record_store.get(record.record_id).metadata["standing"] == "notes"
    assert notice in write("revise", "about_user", memory_id=record.record_id, content="Revised")
    [current] = store.record_store.list_records(status="active")
    assert current.content == "Revised" and current.metadata["standing"] == "notes"
    assert notice not in write("revise", "none", memory_id=current.record_id, content="Demoted")
    [current] = store.record_store.list_records(status="active")
    assert not current.metadata.get("standing")


@pytest.mark.parametrize("entry", ["tool", "proposal"])
def test_revision_compares_the_returned_group_when_cancellation_keeps_a_mark(world, monkeypatch, entry):
    store, registry = world
    old, _ = store.remember(kind="observation", summary="Initial", standing="notes")
    monkeypatch.setattr(store, "set_standing", lambda rid, group, **kwargs: store.record_store.get(rid))
    payload = {"action": "revise", "memory_id": old.record_id, "content": "Revised text", "standing": "none"}
    if entry == "tool":
        result = call(registry, **payload)
        assert not result["error"] and "Saved, but not kept in view:" in result["output"]
    else:
        store.record_store.add_proposals([(payload, [])], model="fixture")
        [proposal] = store.record_store.proposals()
        assert proposals.accept_proposal(store, proposal).endswith(" (saved without standing: the standing section is full)")
    [current] = store.record_store.list_records(status="active")
    assert current.content == "Revised text" and current.metadata["standing"] == "notes"
