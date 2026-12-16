"""Revision notes in real work-mode requests and across backend workspace changes."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from agent.cli.environment import enter_workspace
from agent.core.msg import ContentBlock, Msg
from agent.evals.memory.harness import OfflineLLM, RequestRecorder, build_agent
from agent.evals.memory.isolation import isolated_state, path_guard
from agent.evals.memory.world import simulated_clock
from agent.runtime.context_index.memory_chains import chain_observer
from agent.runtime.tools import session_recall

pytestmark = pytest.mark.usefixtures("unhurried_memory_chains")

ORIGIN = "The cobalt flywheel is kept in the green crate."
FIRST = "The wheel is now kept in the maple cupboard."
SECOND = "The wheel has moved to the striped basket."
QUERY = "Where did I keep the cobalt flywheel?"


@pytest.fixture
def archived_chain(tmp_path, monkeypatch):
    with isolated_state(tmp_path) as paths, path_guard(tmp_path):
        monkeypatch.delenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", raising=False)
        recorder = RequestRecorder()
        bundle = build_agent(
            "session", OfflineLLM(recorder), recorder, paths, session_name="active-work", start_background=False
        )
        monkeypatch.setattr(session_recall, "_SR", bundle.recall)
        try:
            then = datetime.now(timezone.utc) - timedelta(days=2)
            meta = {"scope": "project", "workspace_key": bundle.workspace.key}
            archive_key = "workshop-inventory"
            with simulated_clock(then):
                sid = bundle.recall.get_or_create_session(
                    archive_key,
                    title="Workshop inventory",
                    workspace_key=bundle.workspace.key,
                )
                mid = bundle.recall.log_message(sid, "user", ORIGIN, timestamp=then.timestamp())
                records = bundle.memory_store.record_store
                root = records.add(
                    kind="user_fact",
                    content=ORIGIN,
                    source_message_id=f"archive:{mid}",
                    source_session_id=archive_key,
                    metadata=meta,
                )
            with simulated_clock(then + timedelta(days=1)):
                successor = records.supersede(root.record_id, content=FIRST, metadata=meta)
            yield bundle, mid, successor
        finally:
            bundle.close()


def ask(bundle, question):
    reply = asyncio.run(bundle.agent.reply(Msg(content=[ContentBlock.text(question)])))
    assert reply is not None and reply.get_text() == "OK."
    return bundle.recorder.requests[-1]


def index_block(messages):
    (block,) = (m["content"] for m in messages if "<context-index" in m.get("content", ""))
    return block.split("<context-index", 1)[1].split("</context-index>", 1)[0]


def test_second_revision_changes_only_the_new_work_turn(archived_chain):
    bundle, _, successor = archived_chain
    first = ask(bundle, QUERY)
    before = index_block(first["messages"])
    assert ORIGIN in before and " ↳ since " in before and FIRST in before
    bundle.memory_store.record_store.supersede(successor.record_id, content=SECOND, metadata=successor.metadata)

    second = ask(bundle, "Remind me where I left the cobalt flywheel.")
    split = len(first["messages"])

    def wire(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()

    assert len(bundle.recorder.requests) == 2
    assert wire(second["messages"][:split]) == wire(first["messages"])
    assert wire(second["tools"]) == wire(first["tools"])
    assert SECOND.encode() not in wire(first["messages"])
    after = index_block(second["messages"][split:])
    assert ORIGIN in after and " ↳ since " in after and SECOND in after
    assert FIRST not in after
    assert "<context-index" not in json.dumps(second["canonical"])


def test_session_note_scope_follows_backend_chdir_in_both_entries(archived_chain, tmp_path, monkeypatch):
    bundle, mid, _ = archived_chain
    first_workspace = Path.cwd()
    other_workspace = tmp_path / "second-workspace"
    other_workspace.mkdir()
    for workspace in (first_workspace, other_workspace, first_workspace):
        monkeypatch.setenv("SANDBOX_WORKDIR", str(workspace))
        enter_workspace()
        assert Path.cwd() == workspace
        calls = len(bundle.recorder.requests)
        request = ask(bundle, QUERY)
        assert len(bundle.recorder.requests) == calls + 1
        # Ask the same agent in the same conversation, examining only this turn's snapshot.
        block = index_block([request["messages"][-1]])
        seen = []
        token = chain_observer.set(seen.append)
        try:
            result = asyncio.run(
                bundle.agent.tools.execute(
                    "session_search",
                    {
                        "query": "cobalt flywheel",
                        "source_type": "astra",
                        "window": 0,
                    },
                )
            )
        finally:
            chain_observer.reset(token)
        (match,) = [r for r in json.loads(result["output"])["results"] if r["message_id"] == mid]
        assert ORIGIN in block and match["message_id"] == mid
        assert len(seen) == 1
        counts = bundle.broker.last_trace.memory_chains
        if workspace == other_workspace:
            assert " ↳ since " not in block and FIRST not in block
            assert "later_memory" not in match
            assert counts["scope_mismatch"] == seen[0]["scope_mismatch"] == 1
        else:
            assert " ↳ since " in block and FIRST in block
            assert match["later_memory"][0]["later"] == FIRST
            assert counts["revised"] == seen[0]["revised"] == 1
