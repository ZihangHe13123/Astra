"""Check compaction at the journal, archive and outbound Wiki boundary."""

from contextlib import closing
from copy import deepcopy
import json
import sqlite3

import pytest

from agent.runtime.context_compressor import ContextCompressor
from test_memory_wiki_continuity import KEYS, completion, start, take, user
from test_memory_wiki_input_replay import checkpoint, compaction, restart
from test_wiki_input_coverage import change_source, coverage
from wiki_p2_support import call, msg, wiki_home as wiki_home


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_later_occurrence_keeps_the_new_verified_turn(wiki_home, key, resume, role):
    h = wiki_home
    t = start(h)
    head = user(t, "FIRST") + user(t + 3, "ANCHOR") + user(t + 6, "LAST")
    for i in (0, 4):
        head[i + int(role == "assistant")]["content"] = "same short text"
    store = h.session(key, head)
    if resume:
        assert take(h).count("same short text") == 2
        restart(h)
    fresh = user(t + 10, "RECOVERED")
    store.save({"messages": [compaction(), *head[2:], *fresh]})
    h.archive_messages(key, fresh)
    text = take(h)
    assert text.count("RECOVERED") == 2 and "UNTRUSTED_" not in text
    assert text.count("same short text") == (0 if resume else 2)
    assert not take(h, manual=True)
    h.session(key, user(t + 15, "CONTROL"), append=True)
    text = take(h)
    assert "RECOVERED" not in text and "CONTROL" in text


@pytest.mark.parametrize("failure", ["reordered", "indistinguishable", "unarchived", "ambiguous", "undone"])
def test_duplicate_keys_cannot_cover_up_a_reorder_or_authorize_a_suffix(wiki_home, failure):
    h = wiki_home
    t = start(h)
    head = user(t, "SAME") + user(t + 3, "MIDDLE") + user(t + 6, "SAME")
    if failure == "indistinguishable":
        head[4:] = head[:2]
    store = h.session(messages=head)
    assert "MIDDLE" in take(h)
    # A real reordering has exactly the same role/content keys as retaining the later occurrence.
    retained = head[2:4] + (head[:2] if failure == "reordered" else head[4:])
    fresh = user(t + 10, "NOT_AUTHORIZED")
    new_head = [compaction(), *retained]
    store.save({"messages": new_head + fresh})
    if failure != "unarchived":
        h.archive_messages("desktop", fresh)
    if failure == "ambiguous":
        h.archive_messages("desktop", fresh[:1])
    if failure == "undone":
        store.save({"messages": new_head})
    h.session(messages=user(t + 20, "CONTROL"), append=True)
    restart(h)
    text = take(h)
    assert "CONTROL" in text and "NOT_AUTHORIZED" not in text


def result(t):
    notice = completion(t)[0]
    step = msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "task")])
    return [notice, step, msg("tool", "RESULT_ONLY", t + 2, tool_call_id="task"), msg("assistant", "FINAL_ONLY", t + 3)]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("held", ["same_scan", "before_compaction", "after_compaction"])
def test_task_steps_outlive_their_compacted_notice_once(wiki_home, key, held):
    h = wiki_home
    t = start(h)
    store = h.session(key, user(t, "OPENING"))
    if held != "same_scan":
        assert "OPENING" in take(h)
    notice = result(t + 4)
    h.session(key, notice, append=True)
    if held == "before_compaction":
        assert not take(h)
    store.save({"messages": [compaction(), *notice[1:]]})
    if held == "after_compaction":
        assert not take(h)
        assert "ONLY" not in json.dumps(checkpoint(h))
    restart(h)
    h.session(key, user(t + 10, "CURRENT"), append=True)
    text = take(h, manual=True)
    assert "CURRENT" in text and "UNTRUSTED_" not in text
    assert ("OPENING" in text) == (held == "same_scan")
    assert "background_completion external" in text
    assert [text.count(v) for v in ("REPORT_ONLY", "RESULT_ONLY", "FINAL_ONLY")] == [1, 1, 1]
    assert not checkpoint(h).get("pending_completions")
    if key == "desktop":
        line = coverage(h, "工作")
        assert "2/2" in line and "排除 1" in line
    restart(h)
    h.session(key, user(t + 12, "LAST"), append=True)
    text = take(h)
    assert "LAST" in text and "ONLY" not in text


@pytest.mark.parametrize(
    "failure",
    [
        "private",
        "now_private",
        "local",
        "withdrawn",
        "no_row",
        "duplicate",
        "owner_missing",
        "workspace",
        "archive",
        "removed_first",
        "rewritten",
        "no_survivor",
        "withdrawn_after",
        "reordered_before",
        "changed_args",
        "hidden_result",
        "other_delivery",
    ],
)
def test_compacted_notice_must_still_belong_to_the_task(wiki_home, failure):
    h = wiki_home
    t = start(h)
    first = user(t, "TASK")
    store = h.session(messages=first)
    assert "TASK" in take(h)
    head = first
    if failure == "removed_first":
        head = [compaction()]
        store.save({"messages": head})
    if failure == "owner_missing":
        head = head + user(t + 2, "NO_ARCHIVE_ROW")
        store.save({"messages": head}, append_from=2)
    notice = result(t + 5)
    if failure == "private":
        notice[0]["metadata"] = {"private": True}
    if failure == "local":
        notice[0]["_request_local_result"] = True
    if failure == "rewritten":
        store.save({"messages": [compaction(), *notice]})
    else:
        store.save({"messages": head + notice}, append_from=len(head))
    if failure != "no_row":
        h.archive_messages("desktop", notice)
    if failure == "duplicate":
        h.archive_messages("desktop", notice[:1])
    if failure == "now_private":
        notice[0]["metadata"] = {"private": True}
        store.save({"messages": head + notice})
    if failure == "reordered_before":
        store.save({"messages": notice + head})
    if failure == "other_delivery":
        store.save({"messages": head + notice + notice[:1]}, append_from=len(head + notice))
    if failure == "changed_args":
        notice[1]["tool_calls"] = [call("execute_shell", {"command": "false"}, "task")]
    if failure == "hidden_result":
        notice[2]["_request_local_result"] = True
    if failure == "withdrawn":
        store.save({"messages": head})
    summary = dict(compaction(), content=compaction()["content"] + " second")
    store.save({"messages": [summary] + ([] if failure == "no_survivor" else notice[1:])})
    if failure == "withdrawn_after":
        store.save({"messages": [summary]})
    h.session(messages=user(t + 15, "CONTROL"), append=True)
    if failure in {"workspace", "archive"}:
        change_source(h, failure)
    restart(h)
    text = take(h, manual=True)
    assert "CONTROL" in text and "ONLY" not in text


def test_archived_completion_allows_real_compactor_truncation_and_clock_skew(wiki_home):
    h = wiki_home
    t = start(h)
    first = user(t, "TASK")
    store = h.session(messages=first)
    notice = result(t + 5)
    notice[1]["tool_calls"] = [call("execute_shell", {"command": "echo " + "x" * 700}, "task")]
    store.save({"messages": first + notice}, append_from=2)
    h.archive_messages("desktop", [dict(notice[0], timestamp=t + 4.998), notice[-1]])
    tail = ContextCompressor._truncate_tool_args(deepcopy(notice[1:]))
    assert tail != notice[1:]
    store.save({"messages": [compaction(), *tail]})
    text = take(h)
    assert "background_completion external" in text and "TASK" in text
    assert [text.count(v) for v in ("REPORT_ONLY", "RESULT_ONLY", "FINAL_ONLY")] == [1, 1, 1]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("held", [False, True])
def test_retained_task_ends_with_the_same_reply_as_an_earlier_turn(wiki_home, key, held):
    h = wiki_home
    t = start(h)
    previous = user(t, "EARLY")
    previous[-1]["content"] = "FINAL_ONLY"
    store = h.session(key, previous)
    assert "EARLY" in take(h)
    h.session(key, user(t + 4, "LATER_TASK"), append=True)
    if held:
        assert "LATER_TASK" in take(h)
    notice = result(t + 8)
    h.session(key, notice, append=True)
    if held:
        assert not take(h)
    fresh = user(t + 15, "CURRENT")
    store.save({"messages": [compaction(), *notice[1:], *fresh]})
    h.archive_messages(key, fresh)
    restart(h)
    text = take(h, manual=True)
    assert "CURRENT" in text and "EARLY" not in text
    assert ("LATER_TASK" in text) != held
    assert [text.count(v) for v in ("REPORT_ONLY", "RESULT_ONLY", "FINAL_ONLY")] == [1, 1, 1]
    assert not take(h, manual=True)


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("same_id", [True, False])
def test_two_tasks_can_return_identical_results_across_scans(wiki_home, key, same_id):
    h = wiki_home
    t = start(h)
    store = h.session(key, user(t, "TASK") + result(t + 2))
    assert "RESULT_ONLY" in take(h)
    later = result(t + 8)
    later[0]["content"] = later[0]["content"].replace("REPORT_ONLY", "REPORT_LATER")
    if not same_id:
        later[1]["tool_calls"][0]["id"] = later[2]["tool_call_id"] = "second"
    h.session(key, later, append=True)
    assert not take(h)
    fresh = user(t + 15, "CURRENT")
    store.save({"messages": [compaction(), *later[1:], *fresh]})
    h.archive_messages(key, fresh)
    restart(h)
    text = take(h, manual=True)
    assert "CURRENT" in text and "REPORT_ONLY" not in text
    assert [text.count(v) for v in ("REPORT_LATER", "RESULT_ONLY", "FINAL_ONLY")] == [1, 1, 1]
    assert not take(h, manual=True)


def test_recovered_notice_is_checked_again_at_publication(wiki_home):
    h = wiki_home
    t = start(h)
    notice = result(t + 5)
    store = h.session(messages=user(t, "OPENING") + notice)
    store.save({"messages": [compaction(), *notice[1:]]})
    h.session(messages=user(t + 10, "CURRENT"), append=True)
    source = h.writer.source
    batch = source.read(source.candidates(h.now)[0], t - 1, h.now)
    assert batch and source.can_publish(batch)
    with closing(sqlite3.connect(h.archive)) as db, db:
        db.execute("DELETE FROM messages WHERE role='user' AND content=?", (notice[0]["content"],))
    assert not source.can_publish(batch)
