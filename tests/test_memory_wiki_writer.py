import asyncio
import json
import os

import httpx
import pytest

from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.context import AgentContext
from agent.runtime import history_receipts
from agent.runtime.message_source import message_source_ref
from agent.runtime.session_store import SessionStore
from agent.runtime.wiki import source
from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.source import eligible_key
from agent.runtime.wiki.writer import LIMIT, digest_blocks

from wiki_p2_support import call, msg, wiki_home as wiki_home


def test_defaults_missing_merge_and_independent_grants(wiki_home):
    h = wiki_home
    status = h.command()
    assert "Wiki: off" in status and "deepseek::deepseek-flash" in status and "open::gpt-6.2-sol" in status
    h.entries.pop(1)
    status = h.command()
    assert "merge: 未选" in status and "/connect" in status and "https://api.openai.com/v1" in status
    h.entry("open", "gpt-6.2-sol", "https://api.openai.com/v1")
    h.session()
    h.on(grants=False)
    h.run()
    assert h.sent == []
    for stage in ("digest", "merge"):
        selected = h.prefs.selection(h.prefs.settings(), stage)
        h.command("allow", stage, selected.destination.identifier)
        assert set(h.prefs.settings()[f"memory_wiki_{stage}_egress"]) == {
            "provider_id",
            "provider",
            "base_url",
            "consent",
        }
        if stage == "digest":
            h.run()
            assert h.sent == []
    h.run()
    assert len(h.sent) == 2
    dp, mp = [p for _, _, p in h.sent]
    assert dp["max_tokens"] == 32000 and dp["reasoning_effort"] == "high"
    assert (
        mp["max_completion_tokens"] == 32000
        and "temperature" not in mp
        and mp["response_format"] == {"type": "json_object"}
    )
    h.command("model", "digest", "local::other")
    assert "memory_wiki_digest_egress" not in h.prefs.settings() and "memory_wiki_merge_egress" in h.prefs.settings()
    assert h.prefs.selection(h.prefs.settings(), "digest").status.egress == "not_needed"
    h.command("model", "digest", "deepseek::deepseek-flash")
    assert h.prefs.selection(h.prefs.settings(), "digest").status.reason == "consent_needed"
    h.command("revoke")
    assert "memory_wiki_merge_egress" not in h.prefs.settings()
    assert "fixture-key-value" not in h.settings.read_text()


def test_off_does_not_open_sessions_or_transport(wiki_home, monkeypatch):
    h = wiki_home

    def forbidden(*args, **kwargs):
        raise AssertionError("Session access while off")

    monkeypatch.setattr(h.writer.source, "candidates", forbidden)
    asyncio.run(h.writer.run_idle())

    async def tick():
        h.writer.tick(busy=False)
        await h.writer.task

    asyncio.run(tick())
    assert "未扫描" in h.command("status") and not h.sent


def test_real_entry_points_cursor_read_only_restart_and_empty_digest(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    before = {p.relative_to(h.directory): p.read_bytes() for p in h.directory.rglob("*") if p.is_file()}
    h.run()
    assert [m for m, _, _ in h.sent] == ["deepseek-flash", "gpt-6.2-sol"], h.writer.pause
    rows = h.rows("SELECT * FROM wiki_digests")
    assert len(rows) == 1 and rows[0]["status"] == "merged" and rows[0]["end_offset"] > 0
    assert "desktop owner" not in rows[0]["checkpoint"] and json.loads(rows[0]["fingerprints"])
    assert h.notices == [{"type": "memory_notice", "event": "wiki", "count": 1, "summary": "Hidden project（新）"}]
    assert before == {p.relative_to(h.directory): p.read_bytes() for p in h.directory.rglob("*") if p.is_file()}
    assert "Hidden project" in h.command("pages") and "archive:" in h.command("show", "p1")
    assert "create Hidden project" in h.command("history")
    assert "今日 1/80" in h.command("status")
    h.writer = h.new_writer()
    h.run()
    assert len(h.sent) == 2
    stamp = h.now - 100
    h.session(messages=[msg("user", "new identity", stamp), msg("assistant", "new reply", stamp + 1)], append=True)
    h.handler = lambda *_: {"claims": []}
    h.run()
    newest = h.rows("SELECT * FROM wiki_digests ORDER BY id")[-1]
    assert newest["status"] == "empty" and newest["start_offset"] == rows[0]["end_offset"]
    assert len(h.sent) == 3 and "new identity" in h.sent[-1][1] and "desktop owner" not in h.sent[-1][1]
    h.run()
    assert len(h.sent) == 3


@pytest.mark.parametrize("rewrite", ["replace_inode", "same_inode", "shorter"])
def test_rewritten_head_skips_every_already_digested_fingerprint(wiki_home, rewrite):
    h = wiki_home
    store = h.session()
    h.on()
    h.run()
    old = h.rows("SELECT * FROM wiki_digests")[0]
    cached = store.load(readonly=True)["messages"]
    stamp = h.now - 100
    new = [msg("user", "after rewrite", stamp), msg("assistant", "different", stamp + 1)]
    # A compacted or replaced physical journal can start from a new snapshot.
    record = {"type": "replace", "messages": cached}
    lines = [record, *[{"type": "message", "index": len(cached) + i, "message": m} for i, m in enumerate(new)]]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    if rewrite == "replace_inode":
        temp = store.jsonl_path.with_suffix(".replacement")
        temp.write_bytes(raw)
        os.replace(temp, store.jsonl_path)
    elif rewrite == "same_inode":
        with store.jsonl_path.open("wb") as f:
            f.write(b" " * old["end_offset"] + raw)
    else:
        store.jsonl_path.write_bytes(
            b"".join(json.dumps(line, separators=(",", ":")).encode() + b"\n" for line in lines[1:])
        )
        assert store.jsonl_path.stat().st_size < old["end_offset"]
    h.archive_messages("desktop", new)
    h.run()
    assert len(h.sent) == 3 and "after rewrite" in h.sent[-1][1] and "desktop owner" not in h.sent[-1][1]
    assert h.rows("SELECT start_offset FROM wiki_digests ORDER BY id")[-1]["start_offset"] == 0


@pytest.mark.parametrize("certified", [True, False])
def test_normal_append_parses_only_the_delta_and_checks_the_required_bytes(wiki_home, monkeypatch, certified):
    h = wiki_home
    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(h.directory / "desktop.json"))
    ctx.add_user("original archived turn")
    ctx.add_assistant("first answer")
    ctx.save()
    h.archive_messages("desktop", ctx.messages)
    h.on()
    h.run()
    store = ctx._session_store
    cursor = h.writer.storage.cursor("desktop", "main")
    assert cursor and cursor.offset > 0
    ctx.add_user("certified addition")
    ctx.save()
    h.archive_messages("desktop", ctx.messages[-1:])
    before = cursor.identity["signature"]
    after = history_receipts.sources(store).signature()
    assert history_receipts.matching_chain(store, before, after)
    if not certified:
        history_receipts.discard(store.legacy_path)
    original_hash, original_event = source._hash_range, source.JournalReplay.event
    checked, parsed = [], []

    def observe_bytes(file, start, end):
        checked.append((start, end))
        return original_hash(file, start, end)

    def observe_event(replay, position, event):
        parsed.append(position)
        return original_event(replay, position, event)

    monkeypatch.setattr(source, "_hash_range", observe_bytes)
    monkeypatch.setattr(source.JournalReplay, "event", observe_event)
    h.run()
    assert min(parsed) == cursor.offset
    assert min(start for start, end in checked) == (cursor.offset if certified else 0)
    assert "certified addition" in h.sent[-1][1] and "original archived turn" not in h.sent[-1][1]


@pytest.mark.parametrize("combined", [False, True])
def test_undo_before_digest_excludes_removed_text(wiki_home, combined):
    h = wiki_home
    stamp = h.now - 4000
    prefix = [msg("user", "retained", stamp), msg("assistant", "reply", stamp + 1)]
    old = prefix + [
        msg("user", "withdrawn private input", stamp + 2),
        msg("assistant", "withdrawn private output", stamp + 3),
    ]
    new = [msg("user", "replacement", stamp + 4), msg("assistant", "changed", stamp + 5)]
    store = h.session(messages=old)
    if not combined:
        store.save({"messages": prefix})
    store.save({"messages": prefix + new}, append_from=0 if combined else len(prefix))
    h.archive_messages("desktop", new)
    h.on()
    h.run()
    assert h.sent and all("withdrawn private" not in text for _, text, _ in h.sent)
    assert "replacement" in h.sent[0][1] and "retained" in h.sent[0][1]


def test_only_current_branch_gets_its_own_cursor(wiki_home):
    h = wiki_home
    stamp = h.now - 3600
    old = [msg("user", "question", stamp), msg("assistant", "discarded branch answer", stamp + 1)]
    store = h.session(messages=old)
    branches = ConversationBranches(store.logical_path)
    handoff = branches.prepare_retry(message_source_ref(old[1], 1), branch_id="main", expected_revision=0)
    new = handoff["seed"]
    new["messages"].append(msg("assistant", "active branch answer", stamp + 2))
    branch = handoff["candidate_branch_id"]
    SessionStore(store.logical_path, branch_id=branch).save(new)
    branches.finish_candidate(branch, expected_revision=handoff["revision"])
    h.on()
    h.run()
    assert "active branch answer" in h.sent[0][1] and "discarded branch answer" not in h.sent[0][1]
    assert h.rows("SELECT branch FROM wiki_digests") == [{"branch": branch}]


def test_hidden_tool_arguments_results_scheduled_turns_and_outbound_are_not_sent(wiki_home):
    h = wiki_home
    stamp = h.now - 3600
    tools = [
        ("mail", {"query": "hidden-arg"}),
        ("read_file", {"path": ".env"}),
        ("execute_shell", {"command": "hidden-arg"}),
        ("session_search", {"query": "hidden-arg"}),
        ("memory", {"query": "hidden-arg"}),
    ]
    messages = [
        msg("assistant", "outbound-only", stamp),
        msg("user", "inspect", stamp + 1),
        msg("assistant", "", stamp + 2, tool_calls=[call(n, args, str(i)) for i, (n, args) in enumerate(tools)]),
    ]
    messages.extend(
        msg("tool", "forbidden-output", stamp + 3, tool_call_id=str(i), _request_local_result=i == 2)
        for i in range(len(tools))
    )
    messages.extend(
        [
            msg("assistant", "done", stamp + 4),
            msg("user", "scheduled-only", stamp + 5, metadata={"source": "scheduled_job"}),
            msg("assistant", "scheduled-answer", stamp + 6),
        ]
    )
    h.session("channel_demo_private_id", messages)
    for key in (
        "test",
        "pytest:a",
        "test-temporary",
        "scheduled_job_2",
        "hermes:old",
        "channel_demo_group_a",
        "session_api_remote",
    ):
        assert not eligible_key(key)
        if os.name == "nt" and ":" in key:
            # Imported identifiers are valid archive keys, not Windows filenames.
            h.archive_messages(key, [msg("user", "forbidden-output", stamp)])
        else:
            h.session(key)
    assert eligible_key("testing-project")
    h.on()
    h.run()
    assert len(h.sent) == 2 and "channel_demo_private_id" in h.sent[0][1]
    text = h.sent[0][1]
    assert all(
        v not in text for v in ("forbidden-output", "hidden-arg", "outbound-only", "scheduled-only", "scheduled-answer")
    )
    assert all(f"[tool {n}: not included]" in text for n, _ in tools)


def test_second_part_failure_is_atomic_and_revocation_prevents_retry(wiki_home):
    h = wiki_home
    stamp = h.now - 3600
    messages = [
        m
        for i in range(9)
        for m in (msg("user", "prefix" + str(i) + "x" * 5000, stamp + 2 * i), msg("assistant", "ok", stamp + 2 * i + 1))
    ]
    h.session(messages=messages)
    h.on()

    def fail_second(request, packet):
        if "Part 2 of" in packet["messages"][-1]["content"]:
            raise httpx.ReadTimeout("private application text")
        return h.answer(request, packet)

    h.handler = fail_second
    h.run()
    assert len(h.sent) == 2 and h.rows("SELECT id FROM wiki_digests") == []
    summary = h.writer.storage.summary(local_day(h.now))
    assert summary["backoff"]["until"] == h.now + 600 and summary["budget"]["digest"]["unknown"] == 1
    h.run()
    assert len(h.sent) == 2
    h.now += 601

    def revoke_before_retry(request, packet):
        h.prefs.revoke("digest")
        return httpx.Response(503)

    h.handler = revoke_before_retry
    h.run()
    assert len(h.sent) == 3 and h.rows("SELECT id FROM wiki_digests") == [] and not h.notices


def test_lock_and_idle_gates_with_two_schedulers(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    other = h.new_writer()

    async def check():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold(request, packet):
            entered.set()
            await release.wait()
            return h.answer(request, packet)

        h.handler = hold
        h.writer.tick(busy=True)
        assert h.writer.task is None
        h.writer.tick(busy=False)
        await asyncio.wait_for(entered.wait(), 2)
        await other.run_idle()
        assert len(h.sent) == 1
        release.set()
        await h.writer.task

    asyncio.run(check())
    assert len(h.sent) == 1 and not h.notices  # No ten minutes of idle time yet.
    h.now += 601
    h.run()
    assert len(h.sent) == 2 and len(h.notices) == 1


def test_failure_backoff_is_persistent_and_daily_caps_reset(wiki_home, monkeypatch):
    h = wiki_home
    h.session()
    h.on()

    def fail(*_):
        raise httpx.RemoteProtocolError("private exception")

    h.handler = fail
    for delay in (600, 3600, 21600):
        h.writer = h.new_writer()
        h.run()
        state = h.writer.storage.summary(local_day(h.now))
        assert state["backoff"]["until"] == h.now + delay and state["last_error"]["error"] == "transport_error"
        h.now += delay
    h.handler = h.answer
    h.run(manual=True)
    assert h.writer.storage.summary(local_day(h.now))["backoff"] == {}
    h.now += 86400
    monkeypatch.setitem(LIMIT, "digest", 2)
    h.session("second-day")
    h.handler = lambda *_: httpx.Response(429)
    count = len(h.sent)
    h.run()
    assert len(h.sent) == count + 2 and h.writer.pause == "digest_daily_limit" and h.delays[-2:] == [5, 20]
    assert "digest_daily_limit" in h.command("status")
    h.run()
    assert len(h.sent) == count + 2
    h.now += 86400
    h.handler = h.answer
    h.run()
    assert len(h.sent) > count + 2


def test_whole_pending_digests_daily_or_five_rule(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.run()
    h.session("next-one")
    h.run()
    assert len(h.notices) == 1 and len(h.writer.storage.pending()) == 1
    for i in range(4):
        h.session("more-" + str(i))
    h.run()
    assert len(h.notices) == 2 and not h.writer.storage.pending()
    h.session("later")
    h.run()
    h.now += 86400
    h.run()
    assert len(h.notices) == 3
    rows = [{"id": i, "claims": json.dumps([{"kind": "state"}] * n)} for i, n in enumerate((31, 40, 13, 40, 40))]
    assert [[d["id"] for d in block] for block in digest_blocks(rows)] == [[0, 1], [2, 3], [4]]


def test_rename_moves_wiki_progress_and_only_new_turns_are_summarized(wiki_home, monkeypatch):
    from contextlib import closing
    import sqlite3

    from agent.cli import sessions
    from agent.runtime.session_recall import turn_receipts

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    h.session()
    h.on()
    h.run()
    [digest] = h.rows("SELECT * FROM wiki_digests")
    [state] = h.rows("SELECT * FROM wiki_session_work")
    [citation] = h.rows("SELECT * FROM wiki_citations")
    assert digest["status"] == "merged" and state["complete"]
    history = h.command("history")
    h.sent.clear()
    sessions.rename_session("desktop", "second")
    sessions.rename_session("second", "final")
    [moved] = h.rows("SELECT * FROM wiki_digests")
    assert moved == {**digest, "session_key": "final", "claims": moved["claims"], "checkpoint": moved["checkpoint"]}
    assert json.loads(moved["claims"]) == [{**c, "session": "final"} for c in json.loads(digest["claims"])]
    assert h.rows("SELECT * FROM wiki_session_work") == [{**state, "session_key": "final"}]
    h.writer = h.new_writer()
    h.run(manual=True)
    assert not h.sent and history == h.command("history")
    # A changed ctime can produce a local empty checkpoint after revalidating the files.
    assert h.rows("SELECT * FROM wiki_digests WHERE status!='empty'") == [moved]
    snapshot = h.writer.storage.snapshot([])
    assert "p1" in snapshot.wiki.pages and snapshot.wiki.claims
    [current] = h.rows("SELECT * FROM wiki_session_work")
    assert current["session_key"] == "final" and current["complete"]
    mid = citation["archive_message_id"]
    assert f"archive:{mid}" in h.command("show", "p1")
    with closing(sqlite3.connect(h.archive)) as db:
        proof = turn_receipts(db, [mid], scope="final")[mid]
        assert json.loads(moved["checkpoint"]) == {
            **json.loads(digest["checkpoint"]), "owner_receipt": proof, "owner_moved": 1,
        }
        assert db.execute("SELECT source_key, receipt FROM wiki_input_proofs WHERE message_id=?", (mid,)).fetchone() == (
            "final", proof,
        )
    assert h.rows("SELECT receipt FROM wiki_input_receipts") == [{"receipt": proof}]

    h.session("final", [msg("user", "added after rename", h.now - 100),
                        msg("assistant", "new reply", h.now - 99)], append=True)
    h.handler = lambda *_: {"claims": []}
    h.run(manual=True)
    assert len(h.sent) == 1 and "added after rename" in h.sent[0][1] and "desktop owner" not in h.sent[0][1]
    assert h.rows("SELECT start_offset FROM wiki_digests ORDER BY id")[-1]["start_offset"] == digest["end_offset"]
    h.command("undo", "1")
    assert not h.rows("SELECT * FROM wiki_citations")
    h.session("desktop", [msg("user", "independent old name", h.now - 95), msg("assistant", "answer", h.now - 94)])
    h.run(manual=True)
    assert len(h.sent) == 2 and "independent old name" in h.sent[1][1]


@pytest.mark.parametrize("conflict", ["wiki_digests", "wiki_session_work", "abort"])
def test_wiki_rename_rolls_back_on_a_conflict_or_partial_failure(wiki_home, monkeypatch, conflict):
    from contextlib import closing
    import sqlite3

    from agent.cli import sessions

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    original = h.session()
    h.on()
    h.run()
    with h.memory.record_store.core_transaction() as db:
        if conflict == "abort":
            db.execute("CREATE TRIGGER refuse_progress BEFORE UPDATE OF session_key ON wiki_session_work "
                       "BEGIN SELECT raise(ABORT, 'refused'); END")
        else:
            db.execute(f"UPDATE {conflict} SET session_key='independent'")
    if conflict != "abort":
        # A separate reserved archive is live even before its first turn.
        h.archive_messages("independent", [])

    def state():
        with closing(sqlite3.connect(h.archive)) as db:
            archive = db.execute("SELECT id, source_session_key FROM sessions").fetchall()
            proofs = db.execute("SELECT * FROM wiki_input_proofs").fetchall()
        return (archive, proofs, h.rows("SELECT * FROM wiki_digests"), h.rows("SELECT * FROM wiki_session_work"),
                h.rows("SELECT * FROM wiki_input_receipts"), original.jsonl_path.read_bytes())

    before = state()
    with pytest.raises(OSError):
        sessions.rename_session("desktop", "independent")
    assert state() == before and not sessions.session_exists("independent")


def test_wiki_observation_follows_rename_even_without_a_user_receipt(wiki_home, monkeypatch):
    from agent.cli import sessions

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    h.session(messages=[msg("assistant", "unanswered", h.now - 2000)])
    h.writer.storage.observe("desktop", "main", "observed")
    sessions.rename_session("desktop", "renamed")
    assert h.rows("SELECT session_key,stamp FROM wiki_session_work") == [{"session_key": "renamed", "stamp": "observed"}]


@pytest.mark.parametrize("action", ["rename", "retire"])
def test_pending_wiki_claims_follow_only_an_explicit_rename(wiki_home, monkeypatch, action):
    from agent.cli import sessions

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    h.session()
    h.on()

    def postpone(req, packet):
        h.writer.tick(busy=True)
        return h.answer(req, packet)

    h.handler = postpone
    h.run()
    [pending] = h.writer.storage.pending()
    if action == "rename":
        sessions.rename_session("desktop", "moved")
    else:
        sessions.delete_session("desktop")
    h.writer = h.new_writer()
    h.handler = h.answer
    h.sent.clear()
    h.run(manual=True)
    if action == "rename":
        assert len(h.sent) == 1 and not h.sent[0][1].startswith("Session:")
        assert "p1" in h.writer.storage.snapshot([]).wiki.pages
        assert len(h.writer.storage.history()) == 1
    else:
        assert not h.sent and not h.writer.storage.pending() and not h.writer.storage.snapshot([]).wiki.pages
        assert h.rows("SELECT claims FROM wiki_digests WHERE id=?", (pending["id"],))[0]["claims"] == pending["claims"]


@pytest.mark.parametrize("retirement", ["cli", "desktop", "legacy", "observation_only", "digest_only"])
def test_reusing_a_deleted_wiki_name_does_not_adopt_or_erase_previous_digests(wiki_home, monkeypatch, retirement):
    from contextlib import closing
    import sqlite3

    from agent.cli import sessions
    from agent.ui.session_actions import act

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    original = h.session("retired")
    h.on()
    h.run()
    [previous] = h.rows("SELECT id,claims FROM wiki_digests")
    if retirement == "cli":
        sessions.delete_session("retired")
    elif retirement == "desktop":
        assert act({"action": "delete", "name": "retired"})["deleted"]
    else:
        # Older installs could leave either cursor after the file and its archive disappeared.
        for file in original.related_paths():
            file.unlink(missing_ok=True)
        with closing(sqlite3.connect(h.archive)) as db, db:
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM sessions")
        with h.memory.record_store.core_transaction() as db:
            if retirement == "observation_only":
                db.execute("DELETE FROM wiki_digests")
            if retirement == "digest_only":
                db.execute("DELETE FROM wiki_session_work")
    h.session("fresh")
    sessions.rename_session("fresh", "retired")
    assert not h.rows("SELECT id FROM wiki_digests WHERE session_key='retired'")
    assert not h.rows("SELECT session_key FROM wiki_session_work WHERE session_key='retired'")
    if retirement != "observation_only":
        assert h.rows("SELECT id,claims FROM wiki_digests") == [previous]
    assert not h.writer.storage.snapshot([]).wiki.claims
    h.sent.clear()
    h.writer = h.new_writer()
    h.run(manual=True)
    prompts = [text for _, text, _ in h.sent if text.startswith("Session:")]
    assert len(prompts) == 1 and "fresh owner" in prompts[0] and "retired owner" not in prompts[0]
