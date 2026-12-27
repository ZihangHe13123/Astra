import pytest

from agent.runtime.context_compressor import SUMMARY_PREFIX
from agent.runtime.conversation_branches import BranchConflict, ConversationBranches
from agent.runtime.session_store import SessionStore
from test_conversation_folder import projects as projects_fixture
from test_session_lifecycle_protocol import send

projects = projects_fixture


def test_in_place_rewind_rechecks_the_viewed_history_and_leaves_sibling_heads_intact(tmp_path):
    from agent.runtime.context import AgentContext

    path = tmp_path / "chat.json"
    original = [{"role": "user", "content": "same prompt"}, {"role": "assistant", "content": "first answer"},
                {"role": "user", "content": "same prompt"}, {"role": "assistant", "content": "second answer"}]
    SessionStore(path).save({"messages": original})
    branches = ConversationBranches(path)
    page = branches.rewind_page("main")
    fork_id, rev = branches.create_prompt_fork(page["prompts"][0]["source_ref"], branch_id="main", expected_revision=0)
    branches.select_head(fork_id, branch_id="main", expected_revision=rev)
    context = AgentContext()
    context.set_session(str(path), branch_id=fork_id)
    assert context.load()
    page = branches.rewind_page(fork_id)
    source = page["prompts"][0]["source_ref"]
    context.add_user("turn arriving after the picker opened")
    context.add_assistant("new reply")
    context.save()
    with pytest.raises(BranchConflict):
        branches.rewind_prompt(context, source, branch_id=fork_id, expected_revision=page["revision"])
    assert SessionStore(path).load(readonly=True)["messages"][-1]["content"] == "new reply"
    fresh = branches.rewind_page(fork_id)
    candidate = branches.rewind_prompt(context, fresh["prompts"][-1]["source_ref"],
                                       branch_id=fork_id, expected_revision=fresh["revision"])
    assert branches.resolve()[0] == fork_id
    assert candidate.messages == SessionStore(path).load(readonly=True)["messages"] == []
    assert SessionStore(path, branch_id="main").load(readonly=True)["messages"] == original


def test_rewind_lists_real_text_prompts_and_copies_the_verified_prefix(tmp_path):
    path = tmp_path / "chat.json"
    messages = [{"role": "user", "content": f"real {i}"} for i in range(20)]
    messages[1]["content"] = [{"type": "text", "text": "旧提问"}, {"type": "text", "text": "第二行"}]
    messages += [
        {"role": "user", "content": "image", "display_command": "/image private.png"},
        {
            "role": "user",
            "content": [{"type": "text", "text": "caption"}, {"type": "image_url", "image_url": {"url": "private"}}],
        },
        {"role": "user", "content": "worker-only", "provenance": "delegate"},
        {"role": "user", "content": SUMMARY_PREFIX + "summary"},
    ]
    store = SessionStore(path)
    store.save(
        {"messages": messages, "idle_summary": {"prepared": "future"}, "standing_memory_projection": {"future": True},
         "recent_chat_projection": {"future": True}}
    )
    branches = ConversationBranches(path)
    page = branches.rewind_page("main")
    more = branches.rewind_page("main", before=page["before"], revision=page["revision"])
    rows = page["prompts"] + more["prompts"]
    assert [row["source_ref"]["index"] for row in rows] == list(range(19, -1, -1))
    _, _, text = branches.rewind_source(rows[-2]["source_ref"], branch_id="main", expected_revision=0)
    assert text == "旧提问\n第二行" and more["before"] is None and not branches.manifest_path.exists()
    ref = rows[-2]["source_ref"]
    for bad in ({**ref, "digest": "wrong"}, {"index": True, "digest": ref["digest"]}):
        with pytest.raises(BranchConflict):
            branches.create_prompt_fork(bad, branch_id="main", expected_revision=0)
    bid, revision = branches.create_prompt_fork(ref, branch_id="main", expected_revision=0)
    assert branches.resolve()[0] == "main"
    fork = SessionStore(path, branch_id=bid).load(readonly=True)
    assert fork["messages"] == messages[:1] and not fork["idle_summary"] and not fork["standing_memory_projection"]
    assert not fork["recent_chat_projection"]
    with pytest.raises(BranchConflict):
        branches.select_head(bid, branch_id="main", expected_revision=0)
    physical = branches.resolve(bid)[1]
    moved = physical.rename(physical.with_suffix(".away"))
    with pytest.raises(FileNotFoundError):
        branches.select_head(bid, branch_id="main", expected_revision=revision)
    assert branches.resolve()[0] == "main"
    moved.rename(physical)
    branches.select_head(bid, branch_id="main", expected_revision=revision)
    with pytest.raises(BranchConflict):
        branches.rewind_source(ref, branch_id="main", expected_revision=revision)
    assert SessionStore(path).load(readonly=True)["messages"] == messages[:1]
    assert SessionStore(path, branch_id="main").load(readonly=True)["messages"] == messages


def test_backend_rewind_replaces_the_selected_turn_and_submits_only_once(projects):
    path = projects.sessions / "live.json"
    messages = [
        {"role": "user", "content": "prefix to keep"},
        {"role": "assistant", "content": "keep this reply"},
        {"role": "user", "content": "first line\nsecond line"},
        {"role": "assistant", "content": "original reply"},
        {"role": "user", "content": "later question"},
        {"role": "assistant", "content": "later reply"},
    ]
    SessionStore(path).save({"messages": messages, "workspace": str(projects.b)})
    with projects.start(projects.b, "live") as (proc, _, _, wait_for):
        scope = {"type": "rewind", "mode": "work", "session_id": "live", "branch_id": "main"}

        def operation(**body):
            cmd = {**scope, **body}
            send(proc, cmd)
            return wait_for(lambda e: e.get("type") == "rewind_result" and e["request_id"] == cmd["request_id"])

        page = operation(action="list", request_id="list")["page"]
        query = {"source_ref": page["prompts"][1]["source_ref"], "revision": page["revision"]}
        assert operation(action="read", request_id="read", **query)["text"] == messages[2]["content"]
        assert SessionStore(path).load(readonly=True)["messages"] == messages
        assert not projects.model.requests
        assert operation(action="submit", request_id="wrong", session_id="elsewhere", text="do not send", **query)[
            "error"
        ]
        assert operation(
            action="submit", request_id="stale", revision=99, source_ref=query["source_ref"], text="stale", fork=True
        )["error"]
        assert not projects.model.requests
        cmd = dict(action="submit", request_id="send", text="/reset literal text", fork=False, **query)
        accepted = operation(**cmd)
        assert not accepted.get("error")
        wait_for(lambda e: e.get("type") == "done")
        duplicate = operation(**cmd)
        assert all(
            duplicate.get(field) == accepted.get(field)
            for field in ("request_id", "session_id", "branch_id", "mode", "error")
        )
        assert len(projects.model.requests) == 1
        assert operation(**{**cmd, "text": "different"})["error"]
        assert len(projects.model.requests) == 1
    saved = SessionStore(path).load(readonly=True)["messages"]
    assert saved[:2] == messages[:2]
    assert [m["content"] for m in saved if m["role"] == "user"] == ["prefix to keep", "/reset literal text"]
    sent = str(projects.model.requests[0]["messages"])
    assert "keep this reply" in sent and "/reset literal text" in sent
    for old in ("first line", "original reply", "later question", "later reply"):
        assert old not in sent and old not in str(saved)
    assert not ConversationBranches(path).manifest_path.exists()
