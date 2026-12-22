"""Production journal → Wiki requests. Only synthetic archives and an in-process transport."""

from contextlib import closing
import json
import re
import sqlite3

import pytest

from agent.runtime.background_completion import wake_prompt
from agent.runtime.context_compressor import COMPRESSION_RECAP_PREFIX, SUMMARY_PREFIX
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.message_source import message_source_ref
from agent.runtime.session_store import SessionStore
from agent.runtime.wiki.history import JournalReplay, turns
from wiki_p2_support import call, msg, wiki_home as wiki_home


KEYS = ["personal", "desktop", "channel_weixin_private_demo"]


def scan(h):
    start = len(h.sent)
    h.run()
    return "\n".join(text for _, text, _ in h.sent[start:] if text.startswith("Session:"))


def restart(h):
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601


def checkpoint(h):
    return json.loads(h.rows("SELECT checkpoint FROM wiki_digests ORDER BY id DESC LIMIT 1")[0]["checkpoint"])


def seed(h, key="desktop", *, unfinished=False):
    h.on()
    h.handler = lambda *_: {"claims": []}
    t = h.now - 3900
    old = [msg("user", "INITIAL_REQUEST", t)]
    if unfinished:
        old.append(msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]))
    else:
        old.append(msg("assistant", "INITIAL_REPLY", t + 1))
    store = h.session(key, old)
    assert "INITIAL_REQUEST" in scan(h)
    return store, old, t + 10


def compaction():
    # Production summaries need not have either a timestamp or provenance.
    return {"role": "user", "content": SUMMARY_PREFIX + " UNTRUSTED_SUMMARY"}


def fresh(t):
    return [msg("user", "NEW_REQUEST", t), msg("assistant", "NEW_REPLY", t + 1)]


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("category", ["compaction", "prefix_preserved"])
def test_verified_new_turn_survives_replace_once(wiki_home, key, category):
    h = wiki_home
    store, old, t = seed(h, key)
    base = [compaction()] if category == "compaction" else old
    real = [
        msg("user", "NEW_OWNER", t),
        msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]),
        msg("tool", "LOCAL_PROOF", t + 2, tool_call_id="run"),
        msg("assistant", "FINAL_ANSWER", t + 3),
    ]
    recap = msg("user", COMPRESSION_RECAP_PREFIX + " UNTRUSTED_RECAP", t + 4, provenance="runtime:compression_recap")
    store.save({"messages": [*base, *real, recap]})
    h.archive_messages(key, real)
    restart(h)

    def cite(_request, packet):
        text = packet["messages"][-1]["content"]
        ids = re.findall(r"(?m)^\[([uat][\d.]+) ", text)
        return {"claims": [dict(kind="howto", subject="Steps", text="Checked", cites=ids)]}

    h.handler = cite
    text = scan(h)
    assert all(text.count(v) == 1 for v in ("NEW_OWNER", "LOCAL_PROOF", "FINAL_ANSWER")), text
    assert all(v not in text for v in ("INITIAL_", "UNTRUSTED_", "CONTEXT COMPACTION", "COMPRESSION RECAP"))
    row = h.rows("SELECT claims FROM wiki_digests ORDER BY id DESC LIMIT 1")[0]
    refs = json.loads(row["claims"])[0]["refs"]
    assert {(r["ref"], r["grade"]) for r in refs} == {
        ("archive:3", "verified"),
        (f"tool:{key}:run", "verified"),
        ("archive:4", "assistant"),
    }
    assert not scan(h)
    restart(h)
    h.session(key, fresh(t + 50), append=True)
    text = scan(h)
    assert "NEW_REQUEST" in text and "NEW_OWNER" not in text and "LOCAL_PROOF" not in text


@pytest.mark.parametrize("case", ["unmatched", "ambiguous", "synthetic", "unknown", "scheduled", "undo"])
def test_unproved_or_withdrawn_replacements_do_not_enter_digest(wiki_home, case):
    h = wiki_home
    store, old, t = seed(h)
    attrs = {"metadata": {"source": "scheduled_job"}} if case == "scheduled" else {}
    if case == "synthetic":
        attrs["provenance"] = "runtime:compression_recap"
    head = old[:1] if case == "unknown" else [compaction()]
    extra = [
        msg("user", "UNTRUSTED_OWNER", t, **attrs),
        msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]),
        msg("tool", "UNTRUSTED_RESULT", t + 2, tool_call_id="run"),
        msg("assistant", "UNTRUSTED_ANSWER", t + 3),
    ]
    store.save({"messages": head + extra + ([old[-1]] if case == "unknown" else [])})
    if case != "unmatched":
        h.archive_messages("desktop", extra)
    if case == "ambiguous":
        h.archive_messages("desktop", extra[:1])
    if case == "undo":
        store.save({"messages": head})
    h.session("desktop", fresh(t + 15), append=True)
    text = scan(h)
    assert "NEW_REQUEST" in text and "UNTRUSTED_" not in text


@pytest.mark.parametrize("key", KEYS)
def test_late_tool_and_final_are_delivered_without_replaying_opening(wiki_home, key):
    h = wiki_home
    _, _, t = seed(h, key, unfinished=True)
    restart(h)
    h.session(key, [msg("tool", "LATE_RESULT", t, tool_call_id="run")], append=True)
    text = scan(h)
    assert "LATE_RESULT" in text and "INITIAL_REQUEST" not in text
    restart(h)
    h.session(key, [msg("assistant", "LATE_FINAL", t + 1)], append=True)
    text = scan(h)
    assert "LATE_FINAL" in text and "LATE_RESULT" not in text
    assert not scan(h)


@pytest.mark.parametrize("key", KEYS)
def test_completion_waits_for_next_user_and_remains_external(wiki_home, key):
    h = wiki_home
    store, old, t = seed(h, key)
    delivery = [
        msg("user", wake_prompt(["LATE_NOTICE"]), t, provenance="background_completion"),
        msg("assistant", "LATE_REPORT", t + 1),
    ]
    store.save({"messages": old + delivery}, append_from=len(old))
    h.archive_messages(key, delivery[1:])
    assert not scan(h) and not scan(h)
    assert "LATE_" not in json.dumps(checkpoint(h))
    restart(h)
    h.session(key, fresh(t + 10), append=True)
    text = scan(h)
    assert text.count("LATE_NOTICE") == text.count("LATE_REPORT") == 1
    assert "background_completion external" in text and "NEW_REQUEST" in text
    assert "INITIAL_REQUEST" not in text
    restart(h)
    h.session(key, [msg("user", "FINAL_CONTROL", t + 12)], append=True)
    latest = scan(h)
    assert "FINAL_CONTROL" in latest and "LATE_" not in latest


@pytest.mark.parametrize("origin", ["scheduled_job", "peer_message", "session_wakeup", "delegate"])
def test_standalone_unrelated_messages_stay_out(wiki_home, origin):
    h = wiki_home
    _, _, t = seed(h)
    info = {"metadata": {"source": "scheduled_job"}} if origin == "scheduled_job" else {"provenance": origin}
    h.session(
        "desktop", [msg("user", "MUST_STAY_OUT", t, **info), msg("assistant", "IRRELEVANT_ANSWER", t + 1)], append=True
    )
    assert not scan(h)
    h.session("desktop", fresh(t + 10), append=True)
    text = scan(h)
    assert "NEW_REQUEST" in text and "MUST_STAY_OUT" not in text and "IRRELEVANT_ANSWER" not in text


def test_consecutive_tool_images_do_not_split_the_owner(wiki_home):
    h = wiki_home
    h.on()
    t = h.now - 3600
    h.handler = lambda *_: {"claims": []}
    messages = [
        msg("user", "Inspect", t),
        msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]),
        msg("tool", "OK", t + 2, tool_call_id="run"),
        msg("user", "HIDDEN_FIRST", t + 3, provenance="tool_image"),
        msg("user", "HIDDEN_SECOND", t + 4, provenance="tool_image"),
        msg("assistant", "INSPECTED", t + 5),
    ]
    store = h.session(messages=messages)
    text = scan(h)
    assert "INSPECTED" in text and "HIDDEN_" not in text
    replay = JournalReplay()
    for index, event in store.history_records():
        replay.event(index, event)
    observed, _ = turns(replay.records)
    assert [o.kind for o in observed] == ["owner"]
    assert observed[0].messages[-1].msg["content"] == "INSPECTED"


@pytest.mark.parametrize("case", ["undo", "reset", "branch", "unlinked", "private", "mixed"])
def test_deferred_completion_does_not_expand_its_scope(wiki_home, case):
    h = wiki_home
    if case == "unlinked":
        h.on()
        h.handler = lambda *_: {"claims": []}
        t = h.now - 3600
        old = []
        store = SessionStore(h.directory / "desktop.json")
    else:
        store, old, t = seed(h)
    notice = msg("user", wake_prompt(["PRIVATE_NOTICE"]), t, provenance="background_completion")
    if case == "private":
        notice["metadata"] = {"private": True}
    notices = [notice, msg("assistant", "PRIVATE_REPORT", t + 1)]
    if case == "mixed":
        notices.extend(
            [
                msg("user", "NEVER_FORWARD", t + 2, provenance="peer_message"),
                msg("assistant", "NEVER_FORWARD_REPLY", t + 3),
                msg("user", "SCHEDULED", t + 4, metadata={"source": "scheduled_job"}),
                msg("assistant", "SCHEDULED_OUTPUT", t + 5),
            ]
        )
    store.save({"messages": old + notices}, append_from=len(old))
    h.archive_messages("desktop", [notices[1]])
    assert not scan(h)
    if case == "undo":
        store.save({"messages": old})
    elif case == "reset":
        store.save({"messages": []})
    elif case == "branch":
        turn = [msg("user", "branch request", t + 4), msg("assistant", "old branch reply", t + 5)]
        h.session(messages=turn, append=True)
        branches = ConversationBranches(store.logical_path)
        draft = branches.prepare_retry(
            message_source_ref(turn[-1], len(old) + len(notices) + len(turn) - 1), branch_id="main", expected_revision=0
        )
        replacement = msg("assistant", "branch-only answer", t + 6)
        draft["seed"]["messages"].append(replacement)
        key = draft["candidate_branch_id"]
        SessionStore(store.logical_path, branch_id=key).save(draft["seed"])
        branches.finish_candidate(key, expected_revision=draft["revision"])
        h.archive_messages("desktop", [replacement])
    restart(h)
    h.session("desktop", fresh(t + 20), append=True)
    text = scan(h)
    assert "NEW_REQUEST" in text and "NEVER_FORWARD" not in text and "SCHEDULED" not in text
    assert ("PRIVATE_NOTICE" in text) == (case == "mixed")
    assert ("PRIVATE_REPORT" in text) == (case == "mixed")


def test_sensitive_late_result_stays_local_after_restart(wiki_home):
    h = wiki_home
    h.on()
    t = h.now - 4000
    h.handler = lambda *_: {"claims": []}
    h.session(
        messages=[
            msg("user", "Read files", t),
            msg(
                "assistant",
                "",
                t + 1,
                tool_calls=[
                    call("read_file", {"path": ".env"}, "private"),
                    call("execute_shell", {"command": "ls"}, "local"),
                    call("fetch_url", {"url": "https://example.org"}, "web"),
                ],
            ),
        ]
    )
    assert "Read files" in scan(h)
    restart(h)
    h.session(
        messages=[
            msg("tool", "MUST_STAY_LOCAL", t + 3, tool_call_id="private"),
            msg("tool", "MUST_STAY_LOCAL", t + 4, tool_call_id="local", _request_local_result=True),
            msg("tool", "PUBLIC_MATERIAL", t + 5, tool_call_id="web"),
            msg("assistant", "FINAL_ONLY", t + 6),
        ],
        append=True,
    )
    text = scan(h)
    assert "MUST_STAY_LOCAL" not in text and "Read files" not in text
    assert "fetch_url external" in text and "PUBLIC_MATERIAL" in text and "FINAL_ONLY" in text


def test_reordered_old_entries_do_not_validate_an_unknown_suffix(wiki_home):
    h = wiki_home
    store, old, t = seed(h)
    extra = fresh(t + 1)
    store.save({"messages": [compaction(), *old[::-1], *extra]})
    h.archive_messages("desktop", extra)
    assert not scan(h)


def test_standalone_completion_without_a_new_archived_owner_is_not_sent(wiki_home):
    h = wiki_home
    store, old, t = seed(h)
    notices = [
        msg("user", wake_prompt(["DEFERRED_NOTICE"]), t, provenance="background_completion"),
        msg("assistant", "DEFERRED_REPLY", t + 1),
    ]
    store.save({"messages": old + notices}, append_from=len(old))
    h.archive_messages("desktop", notices[1:])
    assert not scan(h)
    store.save({"messages": old + notices + fresh(t + 2)}, append_from=len(old) + len(notices))
    assert "DEFERRED_" not in scan(h)
    h.session(messages=[msg("user", "AUTHORIZED_OWNER", t + 9)], append=True)
    text = scan(h)
    assert text.count("DEFERRED_NOTICE") == 1 and "AUTHORIZED_OWNER" in text


def test_fresh_user_does_not_republish_a_copied_old_reply(wiki_home):
    h = wiki_home
    store, old, t = seed(h)
    extra = fresh(t)[:1]
    store.save({"messages": [*old, *extra, old[-1]]})
    h.archive_messages("desktop", extra)
    text = scan(h)
    assert "NEW_REQUEST" in text and "INITIAL_REPLY" not in text


def test_scheduled_job_after_unfinished_tool_does_not_become_owner_evidence(wiki_home):
    h = wiki_home
    _, _, t = seed(h, unfinished=True)
    h.session(
        messages=[
            msg("user", "JOB", t, metadata={"source": "scheduled_job"}),
            msg("assistant", "PRIVATE_JOB_OUTPUT", t + 1),
            *fresh(t + 2),
        ],
        append=True,
    )
    text = scan(h)
    assert "NEW_REQUEST" in text and "PRIVATE_JOB_OUTPUT" not in text


@pytest.mark.parametrize("fields", [{"metadata": {"private": True}}, {"_request_local_result": True}, {}])
@pytest.mark.parametrize("tool_result", [True, False])
def test_notifications_inside_an_open_tool_chain_keep_their_own_scope(wiki_home, fields, tool_result):
    h = wiki_home
    store, old, t = seed(h, unfinished=True)
    restart(h)
    late = ([msg("tool", "VISIBLE_RESULT", t, tool_call_id="run")] if tool_result else []) + [
        msg("user", wake_prompt(["NOTICE_BODY"]), t + 1, provenance="background_completion", **fields),
        msg("assistant", "NOTICE_REPLY", t + 2),
    ]
    store.save({"messages": old + late}, append_from=len(old))
    h.archive_messages("desktop", late[-1:])
    first = scan(h)
    assert ("VISIBLE_RESULT" in first) == tool_result
    assert "NOTICE_" not in first
    restart(h)
    h.session(messages=fresh(t + 4), append=True)
    later = scan(h)
    assert "NEW_REQUEST" in later
    assert ("NOTICE_BODY" in later) == (not fields)
    assert ("NOTICE_REPLY" in later) == (not fields)
    assert "NOTICE_" not in json.dumps(checkpoint(h))


def change_scope(h, change):
    with closing(sqlite3.connect(h.archive)) as db, db:
        if change == "workspace":
            db.execute("UPDATE sessions SET workspace_key='/other',workspace_root='/other'")
        elif change == "archive":
            db.execute("UPDATE recall_meta SET value=? WHERE key='archive_id'", ("1" * 32,))
        elif change == "missing":
            db.execute("DELETE FROM recall_meta WHERE key='archive_id'")
        elif change == "user_revised":
            db.execute("UPDATE messages SET content='different' WHERE id=1")
        elif change == "user_missing":
            db.execute("DELETE FROM messages WHERE id=1")
        elif change == "session":
            db.execute("UPDATE sessions SET id='modified'")
            db.execute("UPDATE messages SET session_id='modified'")
        else:
            db.execute("DROP TABLE recall_meta")


@pytest.mark.parametrize(
    "change", ["workspace", "archive", "missing", "legacy", "user_revised", "user_missing", "session"]
)
@pytest.mark.parametrize("kind", ["late", "completion"])
def test_delayed_results_require_an_unchanged_source(wiki_home, change, kind):
    h = wiki_home
    store, old, t = seed(h, unfinished=kind == "late")
    if kind == "late":
        late = [msg("tool", "OLD_PRIVATE_RESULT", t, tool_call_id="run"), msg("assistant", "OLD_PRIVATE_REPLY", t + 1)]
        store.save({"messages": old + late}, append_from=len(old))
        h.archive_messages("desktop", late[-1:])
    else:
        late = [
            msg("user", wake_prompt(["OLD_PRIVATE_NOTICE"]), t, provenance="background_completion"),
            msg("assistant", "OLD_PRIVATE_REPORT", t + 1),
        ]
        store.save({"messages": old + late}, append_from=len(old))
        h.archive_messages("desktop", late[-1:])
        assert not scan(h)
    h.session(messages=fresh(t + 6), append=True)
    change_scope(h, change)
    restart(h)
    text = scan(h)
    assert "NEW_REQUEST" in text and "OLD_PRIVATE_" not in text
    assert "1" * 32 not in json.dumps(checkpoint(h))


@pytest.mark.parametrize("repeat", ["user", "assistant", "both"])
@pytest.mark.parametrize("category", ["compaction", "prefix"])
def test_same_words_with_new_archive_evidence_are_new_messages(wiki_home, repeat, category):
    h = wiki_home
    store, old, t = seed(h)
    extra = fresh(t)
    for i, role in enumerate(("user", "assistant")):
        if repeat in {"both", role}:
            extra[i]["content"] = old[i]["content"]
    prefix = [compaction()] if category == "compaction" else old
    store.save({"messages": prefix + extra})
    h.archive_messages("desktop", extra)
    restart(h)

    def cite(_req, pkt):
        ids = re.findall(r"(?m)^\[([ua]\d+) ", pkt["messages"][-1]["content"])
        return {"claims": [dict(kind="howto", subject="Repeated", text="Verified again", cites=ids)]}

    h.handler = cite
    text = scan(h)
    assert all(text.count(m["content"]) == 1 for m in extra), text
    row = h.rows("SELECT claims FROM wiki_digests ORDER BY id DESC LIMIT 1")[0]
    assert [r["ref"] for r in json.loads(row["claims"])[0]["refs"]] == ["archive:3", "archive:4"]
    assert not scan(h)


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_a_new_timestamp_alone_does_not_authorize_a_copied_message(wiki_home, role):
    h = wiki_home
    store, old, t = seed(h)
    extra = fresh(t)
    i = int(role == "assistant")
    extra[i]["content"] = old[i]["content"]
    store.save({"messages": [compaction(), *extra]})
    h.archive_messages("desktop", [extra[1 - i]])
    text = scan(h)
    assert "INITIAL_" not in text
    if role == "user":
        assert "NEW_REPLY" not in text


def test_delivery_in_same_batch_waits_when_unmatched_user_arrives(wiki_home):
    h = wiki_home
    store, old, t = seed(h)
    extra = [
        msg("user", wake_prompt(["HOLD_NOTICE"]), t, provenance="background_completion"),
        msg("assistant", "HOLD_ANSWER", t + 1),
        *fresh(t + 6),
    ]
    store.save({"messages": old + extra}, append_from=len(old))
    h.archive_messages("desktop", extra[1:2])
    assert "HOLD_" not in scan(h)
    h.session(messages=[msg("user", "NEXT_OWNER", t + 8)], append=True)
    text = scan(h)
    assert "NEXT_OWNER" in text and "HOLD_NOTICE" in text and "HOLD_ANSWER" in text


@pytest.mark.parametrize("fields", [{"metadata": {"private": True}}, {"_request_local_result": True}])
def test_private_completion_retains_its_class_across_scans(wiki_home, fields):
    h = wiki_home
    store, old, t = seed(h)
    notice = msg("user", wake_prompt(["HIDDEN_NOTICE"]), t, provenance="background_completion", **fields)
    store.save({"messages": old + [notice]}, append_from=len(old))
    assert not scan(h)
    assert "HIDDEN_NOTICE" not in json.dumps(checkpoint(h))
    restart(h)
    h.session(messages=[msg("assistant", "HIDDEN_LATE_ANSWER", t + 1), *fresh(t + 2)], append=True)
    text = scan(h)
    assert "HIDDEN_" not in text and "NEW_REQUEST" in text


def _completion(t, label):
    return [
        msg("user", wake_prompt([label + "_NOTICE"]), t, provenance="background_completion"),
        msg("assistant", label + "_ANSWER", t + 1),
    ]


@pytest.mark.parametrize("order", ["prefix", "suffix", "delayed"])
@pytest.mark.parametrize("replace", [False, True])
def test_unarchived_owner_cannot_borrow_another_turns_notice_permission(wiki_home, order, replace):
    h = wiki_home
    store, old, t = seed(h)
    bound = [msg("user", "BOUND_REQUEST", t), msg("assistant", "BOUND_REPLY", t + 1)]
    loose = [msg("user", "UNMATCHED_REQUEST", t + 2), msg("assistant", "UNMATCHED_REPLY", t + 3)]
    extra = [*(bound if order == "prefix" else []), *loose]
    if replace:
        store.save({"messages": [compaction(), *extra]})
    else:
        store.save({"messages": old + extra}, append_from=len(old))
    if order == "prefix":
        h.archive_messages("desktop", bound)
    if order == "delayed":
        scan(h)
        restart(h)
    notice = _completion(t + 5, "UNBOUND")
    h.session(messages=notice, append=True)
    if order == "suffix":
        h.session(messages=fresh(t + 8), append=True)
    first = scan(h)
    assert "UNBOUND_" not in first
    if order == "prefix":
        assert "BOUND_REQUEST" in first
    restart(h)
    h.session(messages=[msg("user", "FINAL_CONTROL", t + 12)], append=True)
    text = scan(h)
    assert "FINAL_CONTROL" in text and "UNBOUND_" not in text


@pytest.mark.parametrize("field", ["empty", "undated", "private"])
def test_unusable_owner_in_rewrite_also_breaks_the_prior_association(wiki_home, field):
    h = wiki_home
    store, _, t = seed(h)
    unresolved = msg("user", "UNPROVED", t + 3)
    if field == "empty":
        unresolved["content"] = ""
    elif field == "undated":
        del unresolved["timestamp"]
    else:
        unresolved["metadata"] = {"private": True}
    bound = fresh(t)
    store.save({"messages": [compaction(), *bound, unresolved]})
    h.archive_messages("desktop", bound)
    h.session(messages=_completion(t + 6, "UNBOUND"), append=True)
    text = scan(h)
    assert "NEW_REQUEST" in text and "UNBOUND_" not in text and "UNPROVED" not in text


@pytest.mark.parametrize("send_first", [False, True])
@pytest.mark.parametrize("revoke", [False, True])
def test_previously_bound_notification_survives_only_with_its_own_receipt(wiki_home, send_first, revoke):
    h = wiki_home
    store, old, t = seed(h)
    first = _completion(t, "HELD")
    h.session(messages=first, append=True)
    if send_first:
        assert not scan(h)
        restart(h)
    loose = [msg("user", "UNBOUND_OWNER", t + 4), msg("assistant", "UNBOUND_REPLY", t + 5)]
    store.save({"messages": old + first + loose}, append_from=len(old) + len(first))
    text = scan(h)
    assert "HELD_" not in text
    restart(h)
    h.session(messages=_completion(t + 8, "UNLINKED"), append=True)
    assert not scan(h)
    assert "HELD_" not in json.dumps(checkpoint(h))
    if revoke:
        change_scope(h, "user_missing")
    restart(h)
    h.session(messages=fresh(t + 12), append=True)
    latest = scan(h)
    assert "NEW_REQUEST" in latest and "UNLINKED_" not in latest
    assert ("HELD_NOTICE" in latest) == (not revoke)
    assert ("HELD_ANSWER" in latest) == (not revoke)


@pytest.mark.parametrize("boundary", ["private", "request", "scheduled"])
@pytest.mark.parametrize("split", [False, True])
def test_rewritten_suppressed_notification_cannot_relabel_its_reply_as_owner(wiki_home, split, boundary):
    h = wiki_home
    store, _, t = seed(h)
    extra = [
        msg("user", "PROVED", t),
        msg("assistant", "", t + 1, tool_calls=[call("execute_shell", {"command": "true"}, "run")]),
        msg("tool", "VISIBLE_TOOL", t + 2, tool_call_id="run"),
    ]
    if boundary == "scheduled":
        extra.append(msg("user", "SECRET_NOTICE", t + 3, metadata={"source": "scheduled_job"}))
    else:
        fields = {"metadata": {"private": True}} if boundary == "private" else {"_request_local_result": True}
        extra.append(msg("user", wake_prompt(["SECRET_NOTICE"]), t + 3, provenance="background_completion", **fields))
    store.save({"messages": [compaction(), *extra]})
    h.archive_messages("desktop", extra[:1])
    text = ""
    if split:
        text = scan(h)
        restart(h)
    h.session(messages=[msg("assistant", "SECRET_ANSWER", t + 5), *fresh(t + 7)], append=True)
    text += scan(h)
    assert all(text.count(label) == 1 for label in ("PROVED", "VISIBLE_TOOL", "NEW_REQUEST"))
    assert "SECRET_" not in text and "SECRET_" not in json.dumps(checkpoint(h))


@pytest.mark.parametrize("case", ["verified", "sensitive", "local_only", "unknown_id", "changed_call", "interrupted"])
def test_only_matching_late_tool_steps_survive_a_prefix_preserving_replace(wiki_home, case):
    h = wiki_home
    h.on()
    h.handler = lambda *_: {"claims": []}
    t = h.now - 3900
    invoking = call("read_file", {"path": ".env" if case == "sensitive" else "report.md"}, "run")
    old = [
        msg("user", "INITIAL_REQUEST", t),
        msg("assistant", "", t + 1, tool_calls=[invoking]),
    ]
    store = h.session(messages=old)
    assert "INITIAL_REQUEST" in scan(h)
    restart(h)
    if case == "changed_call":
        invoking["function"]["arguments"] = json.dumps({"path": ".env"})
    result = msg("tool", "LATE_OUTPUT", t + 2, tool_call_id="unknown" if case == "unknown_id" else "run")
    if case == "local_only":
        result["_request_local_result"] = True
    extra = [result, msg("assistant", "LATE_COMPLETED", t + 4)]
    if case == "interrupted":
        extra.insert(0, msg("user", "SECRET_NOTICE", t + 1.5, metadata={"source": "scheduled_job"}))
    store.save({"messages": old + extra})
    h.archive_messages("desktop", extra[-1:])
    text = scan(h)
    assert "INITIAL_REQUEST" not in text and "SECRET_NOTICE" not in text
    assert ("LATE_OUTPUT" in text) == (case == "verified")
    assert ("LATE_COMPLETED" in text) == (case in {"verified", "sensitive", "local_only"})
    restart(h)
    h.session(messages=fresh(t + 6), append=True)
    later = scan(h)
    assert "LATE_" not in later and "NEW_REQUEST" in later
