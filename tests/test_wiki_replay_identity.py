"""Repeated words in rewritten turns must link to the right archive occurrence."""

import json
import re

import pytest

from test_memory_wiki_input_replay import compaction, fresh, restart, scan, seed
from wiki_p2_support import wiki_home as wiki_home


def replay(h, store, messages, archived):
    store.save({"messages": [compaction(), *messages]})
    h.archive_messages("desktop", archived)
    restart(h)

    def cite(_req, packet):
        ids = re.findall(r"(?m)^\[([ua]\d+) ", packet["messages"][-1]["content"])
        return {"claims": [dict(kind="howto", subject="Repeated", text="Confirmed", cites=ids)]}

    h.handler = cite
    text = scan(h)
    assert not scan(h)
    if not text:
        return text, []
    row = h.rows("SELECT claims FROM wiki_digests ORDER BY id DESC LIMIT 1")[0]
    return text, [r["ref"] for r in json.loads(row["claims"])[0]["refs"]]


@pytest.mark.parametrize("archived_reply", [False, True])
def test_old_reply_at_the_new_owners_timestamp_is_not_its_evidence(wiki_home, archived_reply):
    h = wiki_home
    store, old, t = seed(h)
    extra = fresh(t)
    extra[0]["timestamp"] = old[1]["timestamp"]
    extra[1]["content"] = old[1]["content"]
    text, refs = replay(h, store, extra, extra if archived_reply else extra[:1])
    assert text.count("NEW_REQUEST") == 1
    assert text.count("INITIAL_REPLY") == int(archived_reply)
    assert refs == (["archive:3", "archive:4"] if archived_reply else ["archive:3"])


def test_the_next_archived_owners_reply_cannot_validate_a_previous_turn(wiki_home):
    h = wiki_home
    store, old, t = seed(h)
    first, second = fresh(t), fresh(t + 10)
    first[1]["content"] = second[1]["content"] = old[1]["content"]
    second[0]["content"] = "NEXT_REQUEST"
    text, refs = replay(h, store, first + second, first[:1] + second)
    assert text.count("INITIAL_REPLY") == 1
    assert text.index("NEW_REQUEST") < text.index("NEXT_REQUEST") < text.index("INITIAL_REPLY")
    assert refs == ["archive:3", "archive:4", "archive:5"]


def test_ambiguous_repeated_reply_in_the_same_turn_stays_out(wiki_home):
    h = wiki_home
    store, old, t = seed(h)
    extra = fresh(t)
    extra[1]["content"] = old[1]["content"]
    text, refs = replay(h, store, extra, extra + extra[1:])
    assert "NEW_REQUEST" in text and "INITIAL_REPLY" not in text
    assert refs == ["archive:3"]


@pytest.mark.parametrize("wording", ["NEW_REQUEST", "new_request", " NEW_REQUEST "])
def test_ordinary_append_cannot_take_the_rewritten_owners_exact_match(wiki_home, wording):
    h = wiki_home
    store, old, t = seed(h)
    first, second = fresh(t), fresh(t + 100)
    first[0]["content"] = wording
    second[1]["content"] = "SECOND_REPLY"
    store.save({"messages": old + first}, append_from=len(old))
    text, refs = replay(h, store, second, second)
    assert text.casefold().count("new_request") == 2 and text.count("SECOND_REPLY") == 1
    assert refs == ["archive:3", "archive:4"]


def test_unique_rewritten_owner_tolerates_independent_archive_clock(wiki_home):
    h = wiki_home
    store, _, t = seed(h)
    text, refs = replay(h, store, fresh(t), fresh(t + 0.01))
    assert "NEW_REQUEST" in text and "NEW_REPLY" in text
    assert refs == ["archive:3", "archive:4"]


@pytest.mark.parametrize("archived_first", [False, True])
def test_repeated_owner_uses_its_own_exact_time(wiki_home, archived_first):
    h = wiki_home
    store, _, t = seed(h)
    first, second = fresh(t), fresh(t + 100)
    second[1]["content"] = "SECOND_REPLY"
    text, refs = replay(h, store, first + second, first + second if archived_first else second)
    assert text.count("NEW_REQUEST") == 1 + int(archived_first)
    assert text.count("NEW_REPLY") == int(archived_first)
    assert text.count("SECOND_REPLY") == 1
    assert refs == (
        ["archive:3", "archive:4", "archive:5", "archive:6"] if archived_first else ["archive:3", "archive:4"]
    )


@pytest.mark.parametrize("case", ["journal_tie", "archive_tie", "no_exact_time"])
def test_unresolved_repeated_owner_stays_out(wiki_home, case):
    h = wiki_home
    store, _, t = seed(h)
    first, second = fresh(t), fresh(t + 100)
    second[1]["content"] = "SECOND_REPLY"
    if case == "journal_tie":
        second[0]["timestamp"] = t
        archived = first
    elif case == "archive_tie":
        archived = first + first[:1]
    else:
        archived = fresh(t + 2)
    text, refs = replay(h, store, first + second, archived)
    assert not text and not refs
