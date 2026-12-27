"""Archived consolidation provenance through the real memory, broker and tool entries."""

import asyncio
from dataclasses import replace
from collections import Counter
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import patch

import pytest

from agent.evals.memory.isolation import isolated_state, path_guard
from agent.evals.memory.world import simulated_clock
from agent.runtime import memory_proposals
from agent.runtime.context_index import memory_chains, ranking
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.models import ContextIndexRow, MemoryChainNote
from agent.runtime.context_index.ranking import render_selection
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.sqlite_reader import ReadDeadlineExceeded
from agent.runtime.context_index.workspace import resolve_workspace
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall, hide_turn_messages, restore_turn_messages, turn_messages
from agent.runtime.tools import session_recall as tools
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry

pytestmark = pytest.mark.usefixtures("unhurried_memory_chains")

START = datetime(2025, 10, 1, 15, 30, tzinfo=UTC)
NOW = START + timedelta(days=5)
OLD = "The carnelian metronome runs on a copper spring and its case is round."
NEW = "The pendulum uses an ivory counterweight from the second workshop."
ASK = "Where is the carnelian metronome and what drives it?"
# Direct chain reads get the room unhurried_memory_chains gives the broker and session search.
UNHURRIED_CHAIN_MS = 5000


class Archive:
    def __init__(self, paths):
        self.paths = paths
        self.store = MemoryStore(paths.memory_db)
        self.workspace = resolve_workspace(paths.workspace)
        self.archive = SessionRecall(paths.session_recall_db)
        self.archive.init_db()
        self.scope = "synthetic-instrument-session"
        self.sid = self.archive.get_or_create_session(
            self.scope, title="Workshop repairs", workspace_key=self.workspace.key
        )
        self.mid = self.archive.log_message(self.sid, "user", OLD, timestamp=START.timestamp())
        self.archive.log_message(
            self.sid, "assistant", "The repair receipt is in the folder.", timestamp=START.timestamp() + 10
        )

    def proposal(self, text, *, old=None, days=0, message=None):
        when = START + timedelta(days=days)
        evidence = [{"session": self.scope, "message_id": message or self.mid, "at": when.isoformat()}]
        row = {
            "action": "revise" if old else "remember",
            "kind": "user_fact",
            "content": text,
            "scope": "global",
            "summary": text,
            "memory_id": old or "",
        }
        (n,) = self.store.record_store.add_proposals([(row, evidence)], model="offline")
        with simulated_clock(when + timedelta(minutes=1)):
            memory_proposals.accept_proposal(
                self.store, {**row, "id": n, "evidence": evidence}, archive=self.archive.db_path
            )
        with self.store.record_store._connection() as db:
            return db.execute("SELECT id FROM memory_records WHERE content=? AND status='active'", (text,)).fetchone()[
                0
            ]

    def revised(self):
        old = self.proposal(OLD)
        msg = self.archive.log_message(self.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
        return old, self.proposal(NEW, old=old, days=1, message=msg)

    def lookup(self, now=NOW):
        return memory_chains.ChainReader(self.paths.memory_db, self.archive.db_path, self.workspace, now).resolve(
            [self.mid], UNHURRIED_CHAIN_MS
        )

    def build(self, query=ASK, *, needle="copper spring"):
        broker = ContextIndexBroker(
            "session",
            2000,
            SessionRecommendationSource(self.archive.db_path),
            ActivityRecommendationReader(self.paths.home / "absent.db"),
            # These tests check what a build returns, not how fast: a pause in a long test process can outlast
            # the production 200 ms per-source wait, and the session row would be dropped as late.
            source_deadline_seconds=5,
        )
        pack = asyncio.run(
            broker.build(
                query, "request", "other-session", self.workspace, NOW, frozenset(), memory_path=self.paths.memory_db
            )
        )
        old = next(row for row in pack.rows if row.source == "session" and needle in row.description)
        return broker, pack, old

    def search(self):
        return tools._search(query="carnelian metronome", source_type="astra", window=2)

    def front(self, text, *, old=None, days=0, message=None, scope=None, archive=None):
        registry = ToolRegistry()
        register_memory_tools(
            registry, self.store, session_id=lambda: scope or self.scope,
            messages=lambda: [{"role": "user", "content": OLD if not days else NEW}],
        )
        args = dict(action="revise", memory_id=old) if old else dict(action="remember", kind="user_fact", scope="global")
        token = hide_turn_messages(turn_messages(archive or self.archive, message or self.mid))
        try:
            with simulated_clock(START + timedelta(days=days, minutes=1)):
                result = asyncio.run(registry.execute("memory", dict(args, summary=text, content=text)))
            assert not result.get("error"), result
        finally:
            restore_turn_messages(token)
        return next(r for r in self.store.record_store.list_records(status="active") if r.content == text)


@pytest.fixture
def world(tmp_path, monkeypatch):
    with isolated_state(tmp_path) as paths, path_guard(tmp_path):
        monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
        w = Archive(paths)
        monkeypatch.setattr(tools, "_SR", w.archive)
        try:
            yield w
        finally:
            w.archive.close()


def test_long_anchor_cannot_crowd_out_its_correction(world):
    with world.archive._get_conn() as ar:
        ar.execute("UPDATE messages SET content=? WHERE id=?", (OLD + " extra detail" * 600, world.mid))
    world.revised()
    broker, _, row = world.build()
    opened = broker.open([row.handle], 0)
    assert opened.index(OLD) < opened.index("…") < opened.index(NEW)
    assert "earlier times are unaffected." in opened


def test_consolidation_write_visible_in_all_three_entries(world, monkeypatch):
    _, new = world.revised()
    broker, pack, row = world.build()
    (note,) = row.memory_chain
    assert note.change == "revised" and note.memory_id == new
    assert f" ↳ since 2025-10-02: {NEW} [{note.handle}]" in pack.rendered
    assert "It covers only that memory; earlier times are unaffected." in pack.rendered
    assert NEW in broker.open([note.handle], 0)
    opened = broker.open([row.handle], 2)
    assert (
        opened.index(OLD)
        < opened.index(
            f"↳ A memory saved from this message changed on 2025-10-02; since then: {NEW} (#{new[:8]}). It covers only that memory; earlier times are unaffected."
        )
        < opened.index("repair receipt")
    )
    # Session search uses the configured time zone for both the message and its later correction.
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Tokyo")
    matches = json.loads(world.search())["results"]
    assert next(r for r in matches if r["message_id"] == world.mid)["timestamp"] == "2025-10-02 00:30"
    messages = [m for r in matches for m in (r, *r["window_context"])]
    assert all(
        m.get("later_memory") == [{"since": "2025-10-03", "memory_id": new[:8], "later": NEW}]
        for m in messages
        if m.get("message_id", m.get("id")) == world.mid
    )
    assert all("later_memory" not in m for m in messages if m["role"] == "assistant")
    neighborhood = json.loads(tools._search(query="repair receipt", source_type="astra", window=2))["results"][0][
        "window_context"
    ]
    assert next(m for m in neighborhood if m["id"] == world.mid)["later_memory"][0]["memory_id"] == new[:8]


def test_memory_tool_context_index_provenance_is_never_an_archive_key(world):
    registry = ToolRegistry()
    register_memory_tools(
        registry, world.store, session_id=lambda: world.scope, messages=lambda: [{"role": "user", "content": OLD}]
    )

    async def write():
        for action, text in (("remember", OLD), ("revise", NEW)):
            args = {"action": action, "content": text, "summary": text}
            if action == "remember":
                args.update(kind="user_fact", scope="global")
            else:
                with world.store.record_store._connection() as db:
                    args["memory_id"] = db.execute("SELECT id FROM memory_records").fetchone()[0]
            assert not (await registry.execute("memory", args)).get("error")

    asyncio.run(write())
    with world.store.record_store._connection() as db:
        assert [r[0] for r in db.execute("SELECT source_message_id FROM memory_records")] == ["0", "0"]
    broker, pack, row = world.build()
    assert "↳" not in pack.rendered and "↳" not in broker.open([row.handle], 1)
    assert "later_memory" not in world.search()


def test_front_turn_can_save_a_translation_and_show_a_later_edit_in_all_entries(world):
    changes = []
    world.store.on_change = changes.append
    old = world.front("旧节拍器使用铜弹簧。")
    assert "later_memory" not in world.search()
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    new = world.front("摆锤改用象牙配重。", old=old.record_id, days=1, message=mid)
    assert [old.source_message_id, new.source_message_id] == [f"turn-archive:{world.mid}", f"turn-archive:{mid}"]
    assert all("origin" not in change for change in changes)
    assert "Saved during" in world.store.read_memory(old.record_id)
    broker, pack, row = world.build()
    assert "saved during this turn" in pack.rendered and "from that message" not in pack.rendered
    assert new.content in pack.rendered
    opened = broker.open([row.handle], 1)
    assert "saved during this turn" in opened and new.content in opened
    expected = [{"link": "saved_in_turn", "since": "2025-10-02", "memory_id": new.record_id[:8], "later": new.content}]
    hit = json.loads(world.search())["results"][0]
    assert hit["later_memory"] == expected
    scroll = json.loads(tools._search(session_id=world.sid, around_message_id=world.mid))
    assert next(m for m in scroll["window"] if m["id"] == world.mid)["later_memory"] == expected


def test_same_message_edits_have_no_note_then_one_note_after_a_different_turn(world):
    first = world.front("An earlier draft")
    second = world.front("A second draft", old=first.record_id)
    last = world.front("The saved draft", old=second.record_id)
    broker, pack, row = world.build()
    assert not row.memory_chain and "↳" not in pack.rendered and "↳" not in broker.open([row.handle], 1)
    assert "later_memory" not in world.search()
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    new = world.proposal(NEW, old=last.record_id, message=mid, days=1)
    (note,) = json.loads(world.search())["results"][0]["later_memory"]
    assert note["memory_id"] == new[:8] and note["link"] == "saved_in_turn"
    assert world.lookup().counts["unlinked"] == 0


def test_same_message_consolidated_edits_do_not_imply_a_later_turn(world):
    old = world.proposal("Original extraction")
    world.proposal("Refined extraction", old=old)
    assert not world.lookup().notes
    assert "later_memory" not in world.search()


def test_mixed_links_follow_the_old_version_not_the_writer_of_the_replacement(world):
    first = world.front("The case is round.")
    second = world.proposal("The spring is copper.")
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    world.proposal("The case is oval.", old=first.record_id, message=mid, days=1)
    world.front("A steel spring.", old=second, message=mid, days=1)
    broker, pack, row = world.build()
    for text in (pack.rendered, broker.open([row.handle], 1)):
        assert "saved during this turn" in text and "saved from this message" in text
    notes = json.loads(world.search())["results"][0]["later_memory"]
    assert {n["later"]: n.get("link") for n in notes} == {"The case is oval.": "saved_in_turn", "A steel spring.": None}
    assert world.lookup().counts["unlinked"] == 0


def test_turn_reference_requires_the_matching_archive_and_session(world):
    other = SessionRecall(world.paths.home / "other.db")
    other.init_db()
    try:
        other_mid = other.log_message(other.get_or_create_session(world.scope), "user", OLD, timestamp=START.timestamp())
        assert other_mid == world.mid
        assert world.front("Different archive", archive=other).source_message_id == "0"
        old = world.front("Valid turn")
        assert old.source_message_id == f"turn-archive:{world.mid}"
        mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
        world.front(NEW, old=old.record_id, days=1, message=mid)
        assert world.mid in world.lookup().notes
        # Context Index can read a separate archive with identical local IDs and session keys.
        reader = memory_chains.ChainReader(world.paths.memory_db, other.db_path, world.workspace, NOW)
        assert not reader.resolve([other_mid], UNHURRIED_CHAIN_MS).notes
    finally:
        other.close()
    assert world.front("Another session", scope="elsewhere").source_message_id == "0"
    assert world.front("Other branch", scope="branch_123_alternate").source_message_id == "0"
    assert world.front("Assistant message", message=world.mid + 1).source_message_id == "0"


@pytest.mark.parametrize("swap", ["configure", "replace"])
def test_turn_link_survives_reopen_but_not_another_archive_with_the_same_ids(world, monkeypatch, swap):
    first = world.front("Instrument in box E.")
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    last = world.front("Instrument in box Q.", old=first.record_id, message=mid, days=1)
    path = world.archive.db_path
    world.archive.close()
    other_path = world.paths.home / "independent.db"
    other = SessionRecall(other_path)
    other.init_db()
    other_sid = other.get_or_create_session(world.scope, workspace_key=world.workspace.key)
    question = "What is the weather for a glacier hike?"
    assert other.log_message(other_sid, "user", question, timestamp=START.timestamp()) == world.mid
    other.close()

    def switch(target):
        world.archive.close()
        monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(target))
        world.archive = SessionRecall()
        world.archive.init_db()
        monkeypatch.setattr(tools, "_SR", world.archive)

    backup = path.with_suffix(".original")
    if swap == "replace":
        path.rename(backup)
        other_path.rename(path)
    switch(path if swap == "replace" else other_path)
    broker, pack, row = world.build(question, needle="glacier hike")
    opened = broker.open([row.handle], 0)
    search = tools._search(query="glacier hike", source_type="astra", window=1)
    for text in (pack.rendered, opened, search):
        assert "glacier hike" in text and last.content not in text
    assert not row.memory_chain and "later_memory" not in search

    world.archive.close()
    if swap == "replace":
        backup.replace(path)
    switch(path)
    assert world.lookup().notes[world.mid][0].memory_id == last.record_id
    assert last.content in world.search()


@pytest.mark.parametrize("change", ["archive", "message", "legacy", "invalid"])
def test_turn_link_must_still_match_the_original_archive_and_message(world, change):
    old = world.front("First cabinet")
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    new = world.front("Later cabinet", old=old.record_id, days=1, message=mid)
    assert world.lookup().notes[world.mid][0].memory_id == new.record_id
    if change == "archive":
        # Leave even the archive's internal session id, time and text identical.
        with world.archive._get_conn() as db:
            db.execute("DELETE FROM recall_meta WHERE key='archive_id'")
        world.archive.init_db()
    elif change == "message":
        with world.archive._get_conn() as db:
            db.execute("UPDATE messages SET content=? WHERE id=?", (OLD + " corrected", world.mid))
    else:
        with world.store.record_store._connection() as db:
            data = dict(old.metadata)
            data.pop("turn_receipt", None)
            if change == "invalid":
                data["turn_receipt"] = {"bad": True}
            db.execute("UPDATE memory_records SET metadata_json=? WHERE id=?", (json.dumps(data), old.record_id))
    assert not world.lookup().notes
    assert "later_memory" not in world.search()
    assert world.store.resolve_record(new.record_id, active_only=True).content == new.content


def test_turn_changed_before_tool_save_preserves_local_fallback(world):
    token = hide_turn_messages(turn_messages(world.archive, world.mid))
    try:
        with world.archive._get_conn() as db:
            db.execute("UPDATE messages SET content=? WHERE id=?", ("Different user request", world.mid))
        registry = ToolRegistry()
        register_memory_tools(registry, world.store, session_id=lambda: world.scope,
                              messages=lambda: [{"role": "user", "content": OLD}])
        result = asyncio.run(registry.execute("memory", {"action": "remember", "kind": "user_fact", "summary": OLD}))
        assert not result["error"]
        saved, = world.store.record_store.list_records(status="active")
        assert saved.source_message_id == "0" and "turn_receipt" not in saved.metadata
    finally:
        restore_turn_messages(token)


def test_archive_move_keeps_the_link_and_revisions_do_not_inherit_turn_receipts(world, monkeypatch):
    first = world.front("First cabinet")
    path = world.archive.db_path
    moved = path.with_name("relocated.db")
    world.archive.close()
    path.rename(moved)
    monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(moved))
    world.archive = SessionRecall()
    world.archive.init_db()
    monkeypatch.setattr(tools, "_SR", world.archive)
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    second = world.front("Second cabinet", old=first.record_id, message=mid, days=1)
    assert first.metadata["turn_receipt"] != second.metadata["turn_receipt"]
    assert world.lookup().notes[world.mid][0].memory_id == second.record_id
    assert first.metadata["turn_receipt"] not in world.store.read_memory(first.record_id)
    assert first.metadata["turn_receipt"] not in world.search()
    assert OLD not in json.dumps(first.metadata)

    # A correction proposed by consolidation uses its own evidence, never the
    # preceding foreground turn's receipt.
    last_mid = world.archive.log_message(
        world.sid, "user", "Other cabinet", timestamp=(START + timedelta(days=2)).timestamp()
    )
    last = world.proposal("Third cabinet", old=second.record_id, message=last_mid, days=2)
    saved = world.store.resolve_record(last, active_only=True)
    assert saved.source_message_id == f"archive:{last_mid}" and "turn_receipt" not in saved.metadata
    assert world.lookup().notes[world.mid][0].memory_id == last


def test_turn_receipt_belongs_to_the_saved_version_even_if_a_later_archive_reuses_the_number(world, monkeypatch):
    first = world.front("Original cabinet")
    other = SessionRecall(world.paths.home / "separate.db")
    other.init_db()
    try:
        other_mid = other.log_message(other.get_or_create_session(world.scope), "user", NEW,
                                      timestamp=(START + timedelta(days=1)).timestamp())
        assert other_mid == world.mid
        with monkeypatch.context() as patch_env:
            patch_env.setenv("ASTRA_SESSION_RECALL_DB", str(other.db_path))
            revised = world.front("Moved cabinet", old=first.record_id, message=other_mid, days=1, archive=other)
            reader = memory_chains.ChainReader(world.paths.memory_db, other.db_path, world.workspace, NOW)
            assert not reader.resolve([other_mid], UNHURRIED_CHAIN_MS).notes
        assert world.lookup().notes[world.mid][0].memory_id == revised.record_id
    finally:
        other.close()


def test_front_turn_does_not_move_on_duplicate_save_or_enter_historical_redating(world):
    from agent.cli.memory_redate import _plan

    first = world.front("The dial is blue.")
    mid = world.archive.log_message(world.sid, "user", "Keep that.", timestamp=(START + timedelta(days=1)).timestamp())
    again = world.front(first.content, days=1, message=mid)
    assert again.record_id == first.record_id and again.source_message_id == f"turn-archive:{world.mid}"
    with world.store.record_store._connection() as db:
        assert _plan(db, world.archive._get_conn()) == ([], [])


def test_truncated_front_summary_keeps_link_kind_and_date(world):
    first = world.front("First version")
    mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
    world.front("座钟" * 50, old=first.record_id, days=1, message=mid)
    _, pack, row = world.build()
    (note,) = row.memory_chain
    assert len(note.summary) < 100
    assert "saved during this turn" in pack.rendered and note.date in pack.rendered


def test_terminal_version_and_future_successor(world):
    _, middle = world.revised()
    msg = world.archive.log_message(
        world.sid, "user", "Another revision.", timestamp=(START + timedelta(days=3)).timestamp()
    )
    last = world.proposal("The lever now uses a wooden cam.", old=middle, days=3, message=msg)
    assert world.lookup().notes[world.mid][0].memory_id == last
    early = world.lookup(START + timedelta(days=2))
    assert not early.notes and early.counts["future_successor"] == 1


def test_expiry_and_multiple_origins(world):
    when = START + timedelta(days=2)
    with simulated_clock(START + timedelta(seconds=1)):
        world.store.record_store.add(
            kind="user_fact",
            content=OLD,
            source_session_id=world.scope,
            source_message_id=f"archive:{world.mid}",
            valid_until=when.isoformat(),
        )
    world.proposal("The metronome base remains round.")
    assert not world.lookup(when - timedelta(seconds=1)).notes
    expired = world.lookup(when)
    assert not expired.notes and expired.counts["ended"] == 1
    broker, pack, row = world.build()
    assert not row.memory_chain and "↳" not in pack.rendered
    assert broker.last_trace.memory_chains["ended"] == 1
    opened = broker.open([row.handle], 1)
    assert OLD in opened and "↳" not in opened
    assert broker.last_trace.memory_chains["open_ended"] == 1
    found = [m for r in json.loads(world.search())["results"] for m in (r, *r["window_context"])
             if m.get("message_id", m.get("id")) == world.mid]
    assert found and all("later_memory" not in m for m in found)


def test_expired_successor_has_no_revision_note(world):
    _, successor = world.revised()
    until = START + timedelta(days=3)
    with world.store.record_store._connection() as db:
        db.execute("UPDATE memory_records SET valid_until=? WHERE id=?", (until.isoformat(), successor))
    assert world.lookup(until - timedelta(seconds=1)).notes[world.mid][0].memory_id == successor
    expired = world.lookup(until)
    assert not expired.notes and expired.counts["ended"] == 1


@pytest.mark.parametrize(
    "reason", ["forgotten", "conflict_pending", "scope_mismatch", "pinned", "future_valid_from", "broken_chain"]
)
def test_ineligible_terminal_is_content_free(world, reason):
    old, new = world.revised()
    with world.store.record_store._connection() as db:
        if reason == "forgotten":
            world.store.forget_record(new)
        elif reason == "future_valid_from":
            db.execute(
                "UPDATE memory_records SET valid_from=? WHERE id=?", ((NOW + timedelta(days=1)).isoformat(), new)
            )
        elif reason == "broken_chain":
            db.execute("UPDATE memory_records SET supersedes_id=? WHERE id=?", (new, old))
        else:
            value = {
                "conflict_pending": {"conflict_state": "pending"},
                "scope_mismatch": {"scope": "project", "workspace_key": "other"},
                "pinned": {"pinned": True},
            }[reason]
            db.execute("UPDATE memory_records SET metadata_json=? WHERE id=?", (json.dumps(value), new))
    result = world.lookup()
    assert not result.notes and result.counts[reason] == 1


@pytest.mark.parametrize(
    "source", ["archive:", "archive:abc", "archive:007", "42", "", "wrong_session", "assistant", "missing", "too_early"]
)
def test_trusted_origin_requires_real_user_message(world, source):
    old, _ = world.revised()
    with world.store.record_store._connection() as db:
        if source == "wrong_session":
            db.execute("UPDATE memory_records SET source_session_id='other' WHERE id=?", (old,))
        elif source == "too_early":
            db.execute(
                "UPDATE memory_records SET created_at=? WHERE id=?", ((START - timedelta(seconds=1)).isoformat(), old)
            )
        elif source == "assistant":
            with world.archive._get_conn() as ar:
                ar.execute("UPDATE messages SET role='assistant' WHERE id=?", (world.mid,))
        else:
            db.execute(
                "UPDATE memory_records SET source_message_id=? WHERE id=?",
                ("archive:99999" if source == "missing" else source, old),
            )
    assert not world.lookup().notes


def test_failed_batch_and_switch_off_return_same_three_outputs(world, monkeypatch):
    world.revised()

    def output():
        broker, pack, row = world.build()
        return pack.rendered, broker.open([row.handle], 1), world.search(), broker.last_trace

    def same_handles():
        counter = iter(range(1, 200))
        return patch("secrets.token_hex", side_effect=lambda n: format(next(counter), f"0{2 * n}x"))

    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    with same_handles():
        ref = output()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
    captured = Counter()
    tok = memory_chains.chain_observer.set(captured.update)
    try:
        with (
            same_handles(),
            patch.object(memory_chains, "open_readonly_with_deadline", side_effect=ReadDeadlineExceeded("stop")),
        ):
            actual = output()
    finally:
        memory_chains.chain_observer.reset(tok)
    assert ref[:3] == actual[:3] and actual[3].memory_chains["deadline"] == 1
    assert actual[3].memory_chains["open_deadline"] == 1 and captured["deadline"] == 1


def test_only_two_latest_notes_and_effective_root_omitted(world):
    for days in (1, 2, 3):
        root = world.proposal(f"Fixture permit {days}")
        when = START + timedelta(days=days)
        text = f"Fixture permit {days} was renewed."
        msg = world.archive.log_message(world.sid, "user", text, timestamp=when.timestamp())
        world.proposal(text, old=root, days=days, message=msg)
    world.proposal("This case is still round.")
    notes = world.lookup().notes[world.mid]
    assert [n.date for n in notes] == ["2025-10-04", "2025-10-03"]


def test_successor_already_in_block_uses_its_row_handle():
    note = MemoryChainNote("revised", "2025-10-02", "current", "Replacement text.", handle="ctx:m:1234")
    old = ContextIndexRow("ctx:s:b000", "session", "S1", "historical note", "related", memory_chain=(note,))
    new = ContextIndexRow("ctx:m:1234", "memory", "R1", "Replacement text.", "related", memory_id="current")
    rendered, rows = render_selection([old, new], NOW, 900)
    assert rendered.count("Replacement text.") == 1
    assert "since 2025-10-02: [ctx:m:1234]" in rendered
    assert rows[0].memory_chain[0].summary == ""


def _rows_with_notes(summaries, description="long wording " * 20):
    return [
        ContextIndexRow(
            f"ctx:s:{i:04x}", "session", f"S{i + 1}", description, "related",
            memory_chain=tuple(MemoryChainNote("revised", "2025-10-01", f"m{i}-{j}", text,
                                                handle=f"ctx:m:{2*i+j:04x}") for j, text in enumerate(notes)),
        ) for i, notes in enumerate(summaries)
    ]


def _budget_pair(rows, budget=900):
    omissions, base_omissions, dropped = {}, {}, []
    base, plain = render_selection([replace(r, memory_chain=()) for r in rows], NOW, budget, omissions=base_omissions)
    text, shown = render_selection(rows, NOW, budget, omissions=omissions, dropped=dropped)
    stripped = "\n".join(line.split(" ↳ ", 1)[0] for line in text.split("\n") if not line.startswith("↳ "))
    assert stripped.encode() == base.encode()
    assert tuple(replace(r, memory_chain=()) for r in shown) == plain and omissions == base_omissions
    assert len(text) - len(base) <= 280
    assert ranking.estimate_value_tokens(text) - ranking.estimate_value_tokens(base) <= 140
    return text, shown, dropped, base


def test_annotation_keeps_truncated_descriptions_and_six_rows():
    rows = _rows_with_notes([["a replacement"], [], [], [], [], []])
    _, shown, _, _ = _budget_pair(rows, 1150)
    assert len(shown) == 6 and any(r.description.endswith("…") for r in shown)
    _, fewer, _, _ = _budget_pair(rows, 520)
    assert 0 < len(fewer) < 6 and fewer[0].description.endswith("…")


def test_common_summary_cap_is_largest_and_dates_survive_without_summaries():
    rows = _rows_with_notes([["w" * 90]] * 2)
    text, shown, dropped, base = _budget_pair(rows, 2000)
    caps = [len(r.memory_chain[0].summary) for r in shown]
    assert not dropped and caps[0] == caps[1] and 24 <= caps[0] < 80
    assert len(text) - len(base) + 2 > 280
    text, shown, dropped, _ = _budget_pair(_rows_with_notes([["w" * 90]] * 3), 2000)
    assert not dropped and all(not r.memory_chain[0].summary for r in shown)
    assert all(f" ↳ since 2025-10-01: [{r.memory_chain[0].handle}]" in text for r in shown)


def test_drop_lowest_annotated_slot_then_restore_summary_and_remove_empty_explanation(monkeypatch):
    monkeypatch.setattr(ranking, "_CHAIN_EXTRA_CHARS", 205)
    rows = _rows_with_notes([["w" * 80], [], ["z" * 80, "y" * 80]])
    text, shown, dropped, _ = _budget_pair(rows, 2000)
    assert dropped == ["S3"] and len(shown) == 3 and 24 < len(shown[0].memory_chain[0].summary) < 80
    assert not shown[2].memory_chain and "earlier times are unaffected." in text
    monkeypatch.setattr(ranking, "_CHAIN_EXTRA_CHARS", 0)
    text, shown, dropped, base = _budget_pair(rows, 2000)
    assert text == base and dropped == ["S3", "S1"] and not any(r.memory_chain for r in shown)


def test_broker_records_dropped_slot_without_omitting_the_row(world, monkeypatch):
    world.revised()
    monkeypatch.setattr(ranking, "_CHAIN_EXTRA_CHARS", 0)
    broker, pack, row = world.build()
    trace = broker.last_trace
    assert trace.memory_chain_dropped == [row.slot] and row.slot not in trace.render_omissions
    assert row in pack.rows and not row.memory_chain and "↳" not in pack.rendered


def test_cjk_summary_hits_token_allowance_before_characters():
    rows = _rows_with_notes([["词" * 46], ["词" * 80]], "x" * 11)
    text, shown, dropped, base = _budget_pair(rows, 2000)
    cap = len(shown[1].memory_chain[0].summary)
    assert not dropped and 46 < cap < 80
    longer = text.replace("词" * (cap - 1) + "…", "词" * cap + "…")
    assert len(longer) - len(base) <= 280 and ranking.estimate_value_tokens(longer) - ranking.estimate_value_tokens(base) > 140


def test_chain_batch_opens_each_database_once_in_read_order(world, monkeypatch):
    world.revised()
    actual = memory_chains.open_readonly_with_deadline
    visited = []

    def observe(path, *args, **kwargs):
        visited.append(path)
        return actual(path, *args, **kwargs)

    monkeypatch.setattr(memory_chains, "open_readonly_with_deadline", observe)
    assert world.lookup().notes
    assert visited == [world.paths.memory_db, world.archive.db_path]


def deterministic_handles():
    serial = iter(range(1, 200))
    return patch("secrets.token_hex", side_effect=lambda n: format(next(serial), f"0{2*n}x"))


@pytest.mark.parametrize("setting, expected", [(None, True), ("off", False), ("on", True), ("OFF", True),
                                                 ("", True), (" off ", True), ("unknown", True)])
def test_chain_switch_reads_the_current_environment(monkeypatch, setting, expected):
    if setting is None:
        monkeypatch.delenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", raising=False)
    else:
        monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", setting)
    assert memory_chains.enabled() is expected


def test_default_matches_explicit_on_at_all_entries(world, monkeypatch):
    world.revised()

    def capture_entries():
        with deterministic_handles():
            broker, pack, row = world.build()
            return pack.rendered, broker.open([row.handle], 2), world.search()

    monkeypatch.delenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS")
    default = capture_entries()
    assert " ↳ since " in default[0] and "since then:" in default[1] and "later_memory" in default[2]
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
    assert capture_entries() == default


def test_open_rereads_chain_switch_for_each_call(world, monkeypatch):
    world.revised()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    broker, pack, row = world.build()
    assert " ↳ since " not in pack.rendered
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
    assert "since then:" in broker.open([row.handle], 1)
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    plain = broker.open([row.handle], 1)
    assert OLD in plain and "since then:" not in plain


@pytest.mark.parametrize("stage", ["resolve", "attach", "layout"])
def test_chain_exception_preserves_plain_selection(world, monkeypatch, caplog, stage):
    world.revised()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    with deterministic_handles():
        _, expected, _ = world.build()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
    target, name = {
        "resolve": (memory_chains.ChainReader, "resolve"),
        "attach": (ContextIndexBroker, "_attach_chain_notes"),
        "layout": (ranking, "_fit_chain_notes"),
    }[stage]
    with deterministic_handles(), patch.object(target, name, side_effect=KeyError("private diagnostic marker")):
        broker, actual, _ = world.build()
    assert actual.rendered == expected.rendered and actual.rows == expected.rows
    trace = broker.last_trace
    assert trace.decision == "selected" and trace.memory_chains == {"source_error": 1}
    assert not trace.memory_chain_dropped
    assert "KeyError" in caplog.text and "private diagnostic marker" not in caplog.text


@pytest.mark.parametrize("stage", ["resolve", "format"])
def test_context_open_returns_plain_evidence_on_chain_exception(world, monkeypatch, caplog, stage):
    world.revised()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    with deterministic_handles():
        broker, _, row = world.build()
        plain = broker.open([row.handle], 2)
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
    with deterministic_handles():
        broker, _, row = world.build()
    target, name = (memory_chains.ChainReader, "resolve") if stage == "resolve" else (memory_chains, "opened_lines")
    with patch.object(target, name, side_effect=IndexError("private diagnostic marker")):
        assert broker.open([row.handle], 2) == plain
    assert OLD in plain
    assert broker.last_trace.memory_chains["open_source_error"] == 1
    assert "IndexError" in caplog.text and "private diagnostic marker" not in caplog.text


def test_session_search_chain_error_returns_plain_results_and_notifies_observer(world, monkeypatch, caplog):
    world.revised()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    plain = world.search()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "on")
    captured = []
    token = memory_chains.chain_observer.set(captured.append)
    try:
        with patch.object(memory_chains.ChainReader, "resolve", side_effect=AttributeError("private diagnostic marker")):
            assert world.search() == plain
    finally:
        memory_chains.chain_observer.reset(token)
    assert captured == [{"source_error": 1}]
    assert "AttributeError" in caplog.text and "private diagnostic marker" not in caplog.text


@pytest.mark.parametrize("entry", ["build", "open", "search"])
def test_chain_cancellation_propagates(world, entry):
    world.revised()
    broker, _, row = world.build()
    if entry == "open":
        with patch.object(memory_chains, "opened_lines", side_effect=asyncio.CancelledError), pytest.raises(asyncio.CancelledError):
            broker.open([row.handle], 1)
    else:
        with patch.object(memory_chains.ChainReader, "resolve", side_effect=asyncio.CancelledError), pytest.raises(asyncio.CancelledError):
            if entry == "build":
                world.build()
            else:
                world.search()


def test_source_message_index_migration_preserves_readonly_chains(world):
    from agent.runtime.memory_records import MemoryRecordRepository

    name = "idx_memory_records_source_message"
    repo = world.store.record_store
    world.revised()
    indexed = world.lookup()
    assert indexed.notes[world.mid]

    def query_plan(connection):
        sql = ("EXPLAIN QUERY PLAN SELECT * FROM memory_records WHERE source_message_id <> '' "
               "AND source_message_id IN (SELECT value FROM json_each(?)) ORDER BY id")
        return " ".join(r[3] for r in connection.execute(sql, (json.dumps([f"archive:{world.mid}"]),)))

    with repo._connection() as db:
        assert (name, 1) in [(r["name"], r["partial"]) for r in db.execute("PRAGMA index_list(memory_records)")]
        assert name in query_plan(db)
        db.execute("DROP INDEX idx_memory_records_source_message")
    assert world.lookup() == indexed
    with repo._connection() as db:
        assert name not in query_plan(db)
    reopened = MemoryRecordRepository(repo.path)
    with reopened._connection() as db:
        assert name in query_plan(db)
    assert world.lookup() == indexed


@pytest.mark.parametrize("kind", ["turn", "proposal", "unverified"])
def test_explicit_session_rename_retains_only_verified_archive_links(world, monkeypatch, kind):
    from agent.cli import sessions
    from agent.runtime.session_store import SessionStore

    monkeypatch.setattr(sessions, "SESSION_DIR", world.paths.sessions)
    path = sessions.session_path(world.scope)
    SessionStore(path).save({"messages": [{"role": "user", "content": OLD}]})
    if kind == "proposal":
        world.revised()
    else:
        record = world.front("A first instrument cabinet")
        mid = world.archive.log_message(world.sid, "user", NEW, timestamp=(START + timedelta(days=1)).timestamp())
        world.front("A revised instrument cabinet", old=record.record_id, days=1, message=mid)
        if kind == "unverified":
            with world.archive._get_conn() as db:
                db.execute("UPDATE messages SET content=content||' changed' WHERE id=?", (world.mid,))
    valid = kind != "unverified"
    assert bool(world.lookup().notes) == valid
    sessions.rename_session(world.scope, "renamed")
    assert world.archive.get_or_create_session("renamed") == world.sid
    assert world.archive.get_or_create_session(world.scope) != world.sid
    assert bool(world.lookup().notes) == valid
    assert ("later_memory" in world.search()) == valid
