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
from agent.runtime.session_recall import SessionRecall
from agent.runtime.tools import session_recall as tools
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry

START = datetime(2025, 10, 1, 15, 30, tzinfo=UTC)
NOW = START + timedelta(days=5)
OLD = "The carnelian metronome runs on a copper spring and its case is round."
NEW = "The pendulum uses an ivory counterweight from the second workshop."
ASK = "Where is the carnelian metronome and what drives it?"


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
            [self.mid], 30
        )

    def build(self, query=ASK):
        broker = ContextIndexBroker(
            "session",
            2000,
            SessionRecommendationSource(self.archive.db_path),
            ActivityRecommendationReader(self.paths.home / "absent.db"),
        )
        pack = asyncio.run(
            broker.build(
                query, "request", "other-session", self.workspace, NOW, frozenset(), memory_path=self.paths.memory_db
            )
        )
        old = next(row for row in pack.rows if row.source == "session" and "copper spring" in row.description)
        return broker, pack, old

    def search(self):
        return tools._search(query="carnelian metronome", source_type="astra", window=2)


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


def test_consolidation_write_visible_in_all_three_entries(world):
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
    matches = json.loads(world.search())["results"]
    messages = [m for r in matches for m in (r, *r["window_context"])]
    search_date = (START + timedelta(days=1)).astimezone(datetime.now().astimezone().tzinfo).date().isoformat()
    assert all(
        m.get("later_memory") == [{"since": search_date, "memory_id": new[:8], "later": NEW}]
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
