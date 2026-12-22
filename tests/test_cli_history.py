from agent.cli.history import history_tool_results
from agent.runtime.react import ReActAgent
from agent.runtime.task_store import TaskStore


def _event(call_id, name, *, error="", duration=18):
    return {"type": "tool_result", "id": call_id, "name": name, "output": "saved output", "tool_output": error or "saved output", "error": error, "duration_ms": duration}


def _message(event):
    receipt = {}
    content = ReActAgent._tool_result_context(event, receipt=receipt)
    return {"role": "tool", "tool_call_id": event["id"], "content": content,
            **({"_tool_receipt": receipt} if receipt else {})}


def test_history_restores_saved_results_and_timing_only_for_current_conversation(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    events = [_event("read", "read_file"), _event("open", "context_open", error="missing context", duration=0)]
    for session, records in (("current", events), ("other", [_event("open", "private_other_session")])):
        run = store.start_run(session, "test", session_id=session)
        for event in records:
            claim = store.claim_tool(run["id"], event["name"], {}, "read")
            store.finish_step(claim.step_id, status="failed" if event["error"] else "completed", output=event, error=event["error"])
        unfinished = store.claim_tool(run["id"], "unfinished_tool", {}, "read")
        assert unfinished.action == "execute"

    # Simulate restarting the store, including records from multiple sessions.
    saved = TaskStore(tmp_path / "tasks.db").recent_tool_results("current")
    assert saved == events
    assert store.recent_tool_results("current", limit=1) == events[-1:]
    assert history_tool_results([_message(event) for event in events], saved) == [
        {"name": "read_file", "call_id": "read", "output": "saved output", "error": "", "duration_ms": 18},
        {"name": "context_open", "call_id": "open", "output": "saved output", "error": "missing context", "duration_ms": 0},
    ]
    assert history_tool_results([], saved) == []
    assert history_tool_results([_message(events[-1])], saved) == [
        {"name": "context_open", "call_id": "open", "output": "saved output", "error": "missing context", "duration_ms": 0},
    ]


def test_restored_approval_sources_follow_their_own_call_with_and_without_task_records():
    first = _event("same", "read_file") | {"approval_sources": ["auto_rule", "human"]}
    body = "[Approval source: auto_model]\n[Tool result: x | status: success]\nplain text\n"
    second = _event("same", "read_file") | {"output": body, "tool_output": body}
    messages = [_message(first), _message(second)]
    for saved in ([first, second], [], [second]):
        a, b = history_tool_results(messages, saved)
        assert a["output"] == "saved output" and b["output"] == body
        assert a["approval_sources"] == ["auto_rule", "human"]
        assert "approval_sources" not in b


def test_old_body_marker_is_not_proof_and_must_not_be_stripped():
    text = "[Approval source: human]\nactual text"
    legacy = {"role": "tool", "tool_call_id": "x",
              "content": f"[Tool result: read_file | status: success]\n{text}"}
    fallback, = history_tool_results([legacy], [])
    assert fallback["output"] == text and "approval_sources" not in fallback
    event = _event("x", "read_file") | {"approval_sources": ["human"], "output": "actual text"}
    saved, = history_tool_results([legacy], [event])
    assert saved["output"] == "actual text" and saved["approval_sources"] == ["human"]


def test_invalid_saved_sources_are_not_restored_as_approvals():
    event = _event("x", "read_file")
    for value in ("human", ["auto_model", "private-data"], [None], {"human": True}):
        result, = history_tool_results([_message(event)], [event | {"approval_sources": value}])
        assert "approval_sources" not in result

    # Even an exact copy of the new model text alone cannot supply a vote.
    message = _message(event | {"approval_sources": ["human"]})
    del message["_tool_receipt"]
    text_only, = history_tool_results([message], [])
    assert "approval_sources" not in text_only and text_only["output"] == event["output"]
    message["_tool_receipt"] = {"approval_sources": ["auto_model"], "output_span": [0, 4]}
    mismatched, = history_tool_results([message], [])
    assert mismatched == text_only


def test_computer_instruction_and_approval_have_separate_receipts():
    event = _event("c", "computer_act") | {"approval_sources": ["human"], "computer_receipt": {}}
    message = _message(event)
    assert "Computer receipt:" in message["content"]
    row, = history_tool_results([message], [])
    assert row["approval_sources"] == ["human"]
    assert row["output"] == event["output"]


def test_history_without_task_database_preserves_known_outcomes_without_inventing_timing():
    events = [_event("a", "read_file"), _event("b", "context_open", error="missing context")]
    restored = history_tool_results([_message(event) for event in events], [])
    assert restored == [
        {"name": "read_file", "call_id": "a", "output": "saved output", "error": ""},
        {"name": "context_open", "call_id": "b", "output": "", "error": "missing context"},
    ]
    assert history_tool_results([{"role": "tool", "content": "unknown legacy outcome"}], []) == []


def test_history_without_task_database_leaves_out_the_notices_written_for_the_model():
    replayed = {**_event("a", "git_status"), "cached": True, "_repeat_limit_reached": True}
    partial = {**_event("b", "read_file"), "partial": True}

    restored = history_tool_results([_message(replayed), _message(partial)], [])

    assert restored == [
        {"name": "git_status", "call_id": "a", "output": "saved output", "error": ""},
        {"name": "read_file", "call_id": "b", "output": "saved output", "error": ""},
    ]


def test_history_without_task_database_restores_runs_that_did_not_succeed():
    failed = {**_event("a", "execute_python"), "execution": {"status": "completed", "exit_code": 1}}
    stopped = {**_event("b", "execute_python"), "execution": {"status": "timed_out", "exit_code": -1}}
    started = {**_event("c", "execute_shell"), "execution": {"status": "running", "exit_code": None}}

    restored = history_tool_results([_message(failed), _message(stopped), _message(started)], [])

    assert [(item["name"], item["call_id"], item["output"], item["error"]) for item in restored] == [
        ("execute_python", "a", "saved output", ""),
        ("execute_python", "b", "saved output", ""),
        ("execute_shell", "c", "saved output", ""),
    ]


def test_history_retains_result_artifacts_but_omits_internal_args():
    event = _event("a", "read_file") | {"artifact_path": "/tmp/saved.txt", "output_truncated": True, "args": {"internal": True}}
    restored = history_tool_results([_message(event)], [event])[0]
    assert restored["artifact_path"] == "/tmp/saved.txt"
    assert restored["output_truncated"] is True
    assert "args" not in restored


def test_history_repeated_call_ids_keep_their_own_results_and_are_bounded():
    first = _event("same", "read_file", duration=5)
    second = _event("same", "read_file", duration=9)
    messages = [_message(first), _message(second)]
    assert [r["duration_ms"] for r in history_tool_results(messages, [first, second])] == [5, 9]
    assert [r["duration_ms"] for r in history_tool_results(messages, [first, second], limit=1)] == [9]


def _asked(*calls, content=""):
    return {"role": "assistant", "content": content, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}} for call_id, name, arguments in calls]}


def test_history_results_carry_the_arguments_their_call_was_saved_with():
    read, edit = _event("read", "read_file"), _event("edit", "edit_file")
    first = _event("same", "read_file", duration=5)
    second = _event("same", "read_file", duration=9)
    messages = [
        {"role": "user", "content": "改一下"},
        _asked(("read", "read_file", '{"path": "a.md"}'), ("edit", "edit_file", '{"path": "a.md", "old_string": "x"}')),
        _message(read), _message(edit),
        _asked(("same", "read_file", '{"path": "first.md"}')), _message(first),
        _asked(("same", "read_file", '{"path": "second.md"}')), _message(second),
    ]
    restored = history_tool_results(messages, [read, edit, first, second])
    assert [(r["call_id"], r["arguments"]) for r in restored] == [
        ("read", '{"path": "a.md"}'), ("edit", '{"path": "a.md", "old_string": "x"}'),
        # A repeated id is answered by its own call, the latest one before the result.
        ("same", '{"path": "first.md"}'), ("same", '{"path": "second.md"}'),
    ]
    # A result whose call is not in the conversation has no arguments to show.
    assert "arguments" not in history_tool_results([_message(read)], [read])[0]


def test_history_results_go_after_the_message_shown_before_them():
    reads = [_event(f"r{i}", "read_file") for i in range(5)]
    question = {"role": "user", "content": "看看 docs"}
    said = _asked(("r0", "read_file", "{}"), content="我先看一下。")
    wordless = _asked(("r1", "read_file", "{}"), ("r2", "read_file", "{}"))
    thought = _asked(("r3", "read_file", "{}"))
    answer = {"role": "assistant", "content": "看完了。"}
    early = _asked(("r4", "read_file", "{}"))
    messages = [early, _message(reads[4]), question, said, _message(reads[0]), wordless, _message(reads[1]),
                _message(reads[2]), thought, _message(reads[3]), answer]
    # The restored conversation shows the question, the replies with words, and one with only its reasoning.
    shown = {id(question): "u", id(said): "a1", id(thought): "a2", id(answer): "a3"}
    restored = history_tool_results(messages, [], shown=shown)
    assert [(r["call_id"], r["after_message"]) for r in restored] == [
        # Before anything is shown, a result goes first.
        ("r4", ""),
        ("r0", "a1"),
        # A reply without words is not shown: its calls stay with what came before, as they did live.
        ("r1", "a1"), ("r2", "a1"),
        ("r3", "a2"),
    ]
    # Without the shown messages there is no place to give.
    assert all("after_message" not in r for r in history_tool_results(messages, []))
    gui = history_tool_results(messages, [], shown=shown, include_batches=True)
    by_call = {r["call_id"]: r for r in gui}
    assert by_call["r0"]["after_message"] == by_call["r1"]["after_message"]
    assert by_call["r0"]["batch_id"] != by_call["r1"]["batch_id"] == by_call["r2"]["batch_id"]


def test_history_last_tool_follows_parallel_completion_order():
    slow = _event("first", "read_file", duration=90)
    fast = _event("second", "context_open", duration=18)
    restored = history_tool_results([_message(slow), _message(fast)], [fast, slow])
    assert [result["name"] for result in restored] == ["context_open", "read_file"]
