"""Saving skill evidence after the real tool result pipeline attaches local metadata."""

import asyncio
import hashlib
import json

import pytest

from agent.runtime.learning_evidence import SkillEvidence
from agent.runtime.learning_scope import learning_scope, scope_key
from agent.runtime.tool_execution import OutsideContentResult
from agent.runtime.tools.disclosure import DisclosureResult
from agent.runtime.tools.skills import register_skill_tools
from test_compacted_tool_results import make_agent, record, register
from test_skill_platform import FILE, PATCH, save, shared as shared


@pytest.mark.parametrize("kind", ["spill", "outside", "disclosure", "request_local"])
def test_tool_receipt_survives_late_metadata_but_stays_local(shared, tmp_path, monkeypatch, kind):
    h = shared
    monkeypatch.setenv("SANDBOX_WORKDIR", str(h.x))
    path, artifacts = tmp_path / "work.json", tmp_path / "artifacts"
    agent = make_agent(path, artifacts)
    context = agent.context
    context.add_user("Check the local evidence.")
    values = {
        "spill": "first line\n" + "unabridged-middle\n" * 200 + "last line",
        "outside": OutsideContentResult("Published observation", "fixture label"),
        "disclosure": DisclosureResult("Tool description", ("example_tool",)),
        "request_local": "private-once-never-save",
    }
    register(agent, "inspect_sample", values[kind], private=kind == "request_local", limit=96)
    preview = asyncio.run(record(agent, "inspect_sample", "result-1"))
    message = context.messages[-1]
    if kind == "spill":
        spill = message["_tool_result_spill"]
        assert (artifacts / spill["name"]).read_text() == values[kind]
        assert "last line" in preview and values[kind] not in preview
    elif kind == "outside":
        assert message["_outside_content"] == "fixture label"
    elif kind == "disclosure":
        assert message["_tool_disclosures"] == ["example_tool"]
    else:
        assert message["_request_local_result"] is True
        assert values[kind] not in preview

    context.save()
    register_skill_tools(agent.tools, h.store, workspace=h.x.resolve, context_getter=lambda: context,
                         session_id=lambda: context.session_scope, learning_getter=lambda: h.learning)
    run_id = save(agent.tools, **PATCH)
    entry, = h.learned.history(run_id, workspace=h.x)
    assert entry["source"]["excerpts"] == [
        {"role": "user", "excerpt": "Check the local evidence."},
        {"role": "tool", "excerpt": preview[-600:]},
    ]
    assert "private-once-never-save" not in json.dumps(entry)

    restored = make_agent(path, artifacts)
    assert restored.context.load()
    project = h.x
    register_skill_tools(restored.tools, h.store, workspace=lambda: project, context_getter=lambda: restored.context,
                         session_id=lambda: restored.context.session_scope, learning_getter=lambda: h.learning)
    local_id = save(restored.tools, action="write_file", file_path=FILE, content="Local revision.")
    local, = h.learned.history(local_id, workspace=h.x)
    assert local["source"]["excerpts"] == entry["source"]["excerpts"]

    project = h.y
    moved_id = save(restored.tools, action="write_file", file_path=FILE, content="A public method.")
    other, = h.learned.history(moved_id, workspace=h.y)
    assert other["source"]["excerpts"] == []


def test_whole_message_receipts_expire_without_relabelling_history(tmp_path):
    scope = scope_key(learning_scope(tmp_path))
    previous = {"role": "user", "content": "Earlier text", "timestamp": 42.0}
    # The earlier whole-message fingerprint, independent of the new implementation.
    encoded = json.dumps([scope, previous], sort_keys=True, ensure_ascii=False).encode()
    window = SkillEvidence.restore([hashlib.sha256(encoded).hexdigest()])
    current = {"role": "user", "content": "New text", "timestamp": 111.0}
    history = [previous, current]
    window = window.append(str(tmp_path), history)
    assert window.select(scope, history) == [current]
