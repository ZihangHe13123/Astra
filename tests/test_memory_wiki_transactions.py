import json
import re

import httpx
import pytest

from agent.runtime.wiki.common import local_day
from wiki_p2_support import call, msg, page, update, wiki_home as wiki_home


def on_merge(h, operations):
    def respond(request, packet):
        prompt = packet["messages"][-1]["content"]
        if prompt.startswith("Session:"):
            return h.answer(request, packet)
        cid = re.search(r"(?m)^(c\d+) \|", prompt)[1]
        return {"operations": operations(cid)}

    h.handler = respond


def citations(h):
    return {(r["page_id"], r["archive_message_id"]) for r in h.rows("SELECT * FROM wiki_citations")}


def active(h):
    return {r.metadata["page"]["id"]: r for r in h.writer.storage.pages()}


def test_page_versions_citations_and_transactional_undo(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda c: [page(c, project="project")])
    h.run()
    first = active(h)["p1"]
    assert first.content.splitlines()[:2] == ["# Hidden project", "Private wiki summary"]
    assert all(name in first.content for name in ("## 现状", "## 经过", "## 没定的事", "出处"))
    assert first.metadata["origin"] == "wiki" and first.metadata["workspace_key"] == "/synthetic/project"
    assert first.metadata["pass_id"] == 1 and first.metadata["citations"][0]["grade"] == "verified"
    initial = citations(h)
    assert initial == {(first.record_id, 1)}

    h.session("second")
    on_merge(h, lambda c: [update("p1", 1, c, "revised canonical text")])
    h.run(manual=True)
    second = active(h)["p1"]
    assert second.content != first.content and second.supersedes_id == first.record_id
    assert h.memory.record_store.get(first.record_id, include_pages=True).status == "superseded"
    assert citations(h) == {(second.record_id, 3)}

    h.session("third")
    on_merge(h, lambda c: [{"op": "retire", "page": "p1", "version": 2, "reason": "project ended"}])
    h.run(manual=True)
    retired = h.memory.record_store.get(second.record_id, include_pages=True)
    assert retired.status == "expired" and retired.valid_until and not active(h) and not citations(h)
    edit = h.writer.storage.history(1)[0]["operations"][0]
    assert (edit["op"], edit["before"], edit["after"], edit["reason"]) == (
        "retire",
        second.record_id,
        None,
        "project ended",
    )
    assert "跳过" not in h.command("undo", "3")
    assert active(h)["p1"] == second and citations(h) == {(second.record_id, 3)}
    assert "跳过" not in h.command("undo", "2")
    assert active(h)["p1"] == first and citations(h) == initial
    assert "跳过" not in h.command("undo", "1")
    assert not active(h) and not citations(h)
    assert all(
        r["status"] == "undone"
        for r in h.rows("SELECT status FROM wiki_digests UNION ALL SELECT status FROM wiki_passes")
    )
    attempts = len(h.sent)
    h.run(manual=True)
    assert len(h.sent) == attempts and not active(h)


def test_undo_skips_modified_missing_and_changed_in_place_pages(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda c: [page(c, f"Page {n}") for n in range(1, 5)])
    h.run()
    before = active(h)
    assert h.notices == [
        {
            "type": "memory_notice",
            "event": "wiki",
            "count": 4,
            "summary": "Page 1（新）、Page 2（新）、Page 3（新）等 4 页",
        }
    ]
    h.session("another")
    on_merge(h, lambda c: [update("p1", 1, c, "later revision")])
    h.run(manual=True)
    later = active(h)["p1"]
    with h.memory.record_store.core_transaction() as db:
        db.execute("DELETE FROM memory_records WHERE id=?", (before["p2"].record_id,))
        db.execute("UPDATE memory_records SET content=? WHERE id=?", ("locally edited", before["p3"].record_id))
    result = h.command("undo", "1")
    assert "跳过" in result and all(v in result for v in ("p1", "p2", "p3")) and "p4" not in result
    assert active(h)["p1"] == later and active(h)["p3"].content == "locally edited"
    assert set(active(h)) == {"p1", "p3"}
    assert h.rows("SELECT status,pass_id FROM wiki_digests ORDER BY id") == [
        {"status": "undone", "pass_id": 1},
        {"status": "merged", "pass_id": 2},
    ]
    attempts = len(h.sent)
    h.run(manual=True)
    assert len(h.sent) == attempts


def test_write_conflict_skips_only_that_page_and_logs_the_outcome(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda c: [page(c, "First"), page(c, "Second")])
    h.run()
    before = active(h)
    prior_citations = citations(h)
    h.session("second")

    def concurrent_edit(c):
        with h.memory.record_store.core_transaction() as db:
            db.execute("UPDATE memory_records SET content=? WHERE id=?", ("independent write", before["p1"].record_id))
        return [update("p1", 1, c, "lost edit"), update("p2", 1, c, "new second page")]

    on_merge(h, concurrent_edit)
    h.run(manual=True)
    first, second = h.writer.storage.history(1)[0]["operations"]
    assert first["skipped"] == "expected_content" and first["before"] == before["p1"].record_id
    assert second["after"] == active(h)["p2"].record_id and "skipped" not in second
    assert active(h)["p1"].content == "independent write" and "new second page" in active(h)["p2"].content
    assert citations(h) & prior_citations == {(before["p1"].record_id, 1)}
    assert h.notices[-1]["summary"] == "Second（改）"


def test_sql_failure_halfway_rolls_back_pages_citations_pass_and_digest_changes(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda c: [page(c, "First"), page(c, "Second")])
    with h.memory.record_store.core_transaction() as db:
        db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON memory_records
                      WHEN new.kind='page' AND json_extract(new.metadata_json,'$.title')='Second'
                      BEGIN SELECT RAISE(ABORT,'synthetic fault'); END""")
    h.run()
    assert not active(h) and not citations(h) and not h.writer.storage.history() and not h.notices
    assert h.rows("SELECT status,pass_id FROM wiki_digests") == [{"status": "pending", "pass_id": None}]
    assert h.writer.storage.summary(local_day(h.now))["last_error"] == {"error": "IntegrityError", "code": ""}
    with h.memory.record_store.core_transaction() as db:
        db.execute("DROP TRIGGER fail_second")
    h.now += 601
    h.run()
    assert set(active(h)) == {"p1", "p2"} and len(citations(h)) == 2 and len(h.notices) == 1


def test_whole_digests_unique_to_each_pass_and_unfinished_blocks_pending(wiki_home):
    h = wiki_home
    for i in range(5):
        h.session(f"visit-{i}")
    h.on()
    requests = []

    def respond(request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            claim = h.answer(request, packet)["claims"][0]
            return {"claims": [{**claim, "text": f"fact {n}"} for n in range(45)]}
        ids = re.findall(r"(?m)^(c\d+) \|", text)
        requests.append(ids)
        if len(requests) == 2:
            return httpx.Response(400, json={"error": {"message": "private response body"}})
        return {"operations": [page(ids[0], f"Fixture {len(requests)}")]}

    h.handler = respond
    h.run()
    assert list(map(len, requests)) == [80, 80, 40]
    digests = h.rows("SELECT id,claims,pass_id,status FROM wiki_digests ORDER BY id")
    assert all(len(json.loads(r["claims"])) == 40 for r in digests)
    assert [r["pass_id"] for r in digests] == [1, 1, None, None, 2]
    first, last, failed = reversed(h.writer.storage.history())
    assert [json.loads(r["digest_ids"]) for r in (first, last, failed)] == [[1, 2], [5], [3, 4]]
    assert failed["status"] == "failed" and failed["error_type"] == "http_error" and failed["error_code"] == "400"
    assert "private response" not in str(failed) and len(h.notices) == 1
    assert [d["id"] for d in h.writer.storage.pending()] == [3, 4]


def test_invalid_titles_cross_project_and_howto(wiki_home):
    h = wiki_home
    h.session("guide")
    h.on()

    def howto(req, packet):
        claims = h.answer(req, packet)["claims"]
        return {"claims": [{**c, "kind": "howto"} for c in claims]}

    h.handler = howto
    h.run()
    assert len(h.sent) == 1 and "howto" in h.rows("SELECT claims FROM wiki_digests")[0]["claims"]
    assert not active(h) and not h.notices
    h.session("left", ws="/lab/left")
    h.session("right", ws="/lab/right")

    def mismatch(request, packet):
        prompt = packet["messages"][-1]["content"]
        if prompt.startswith("Session:"):
            return h.answer(request, packet)
        left = re.search(r"(?m)^(c\d+) \|.*? \| project left \|", prompt)[1]
        return {"operations": [page(left, "Bad\nheading"), page(left, project="right"), page(left, project="left")]}

    h.handler = mismatch
    h.run(manual=True)
    edits = h.writer.storage.history(1)[0]["operations"]
    assert [e.get("skipped") for e in edits] == ["title_or_summary", "cross_project", None]
    assert active(h)["p1"].metadata["workspace_key"] == "/lab/left"


def test_digest_batch_success_keeps_empty_part_and_commits_cursor_once(wiki_home):
    h = wiki_home
    stamp = h.now - 3500
    h.session(
        messages=[
            m
            for i in range(9)
            for m in (msg("user", str(i) + "x" * 5000, stamp + i * 2), msg("assistant", "ok", stamp + i * 2 + 1))
        ]
    )
    h.on()

    def empty_second(request, packet):
        if "Part 2 of" in packet["messages"][-1]["content"]:
            return {"claims": []}
        return h.answer(request, packet)

    h.handler = empty_second
    h.run()
    rows = h.rows("SELECT * FROM wiki_digests ORDER BY id")
    assert [r["status"] for r in rows] == ["merged", "empty"]
    assert json.loads(rows[0]["checkpoint"]) == {} and json.loads(rows[1]["checkpoint"])["sequence"] >= 18
    first, second = (set(json.loads(r["fingerprints"])) for r in rows)
    assert first and second and not first.intersection(second)
    sent = len(h.sent)
    h.writer = h.new_writer()
    h.run(manual=True)
    assert len(h.sent) == sent


def test_tool_citation_excerpt_and_archive_index_have_different_targets(wiki_home, monkeypatch):
    h = wiki_home
    time = h.now - 3000
    h.session(
        messages=[
            msg("user", "look up project notes", time),
            msg("assistant", "", time + 1, tool_calls=[call("read_file", {"path": "notes.txt"}, "notes")]),
            msg("tool", "observed text " * 50, time + 2, tool_call_id="notes"),
            msg("assistant", "read it", time + 3),
        ]
    )
    h.on()

    def evidence(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            tool_id = re.search(r"\[(t\d+\.\d+) read_file", text)[1]
            return {
                "claims": [
                    {
                        "kind": "finding",
                        "subject": "Live notes",
                        "text": "The notes were read",
                        "cites": ["u1", tool_id],
                    }
                ]
            }
        return h.answer(req, packet)

    h.handler = evidence
    h.run()
    record = active(h)["p1"]
    archived, trace = record.metadata["citations"]
    assert archived["number"] == trace["number"] == 1
    assert archived["ref"] == "archive:1" and archived["grade"] == trace["grade"] == "verified"
    assert trace["ref"] == "tool:desktop:notes" and trace["excerpt"] == ("observed text " * 50)[:200]
    assert citations(h) == {(record.record_id, 1)}
    assert all(ref["date"] in h.command("show", "p1") for ref in (archived, trace))

    from agent.cli import sessions

    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
    sessions.rename_session("desktop", "revised")
    moved = active(h)["p1"].metadata["citations"]
    assert moved == [archived, {**trace, "ref": "tool:revised:notes"}]
    [claim] = h.writer.storage.snapshot([]).wiki.claims.values()
    assert claim.session == "revised" and [r.ref for r in claim.refs] == ["archive:1", "tool:revised:notes"]
    assert citations(h) == {(record.record_id, 1)}


@pytest.mark.parametrize("action", ["rename", "delete", "orphan"])
@pytest.mark.parametrize("forget", ["before", "after"])
def test_forgotten_page_does_not_own_a_replacement_sessions_tool_id(wiki_home, monkeypatch, action, forget):
    from agent.cli import sessions

    h = wiki_home
    monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)

    def conversation(key, topic, stamp):
        h.session(key, [
            msg("user", f"read {topic}", stamp),
            msg("assistant", "", stamp + 1, tool_calls=[call("read_file", {"path": topic}, "call_0")]),
            msg("tool", f"{topic} result", stamp + 2, tool_call_id="call_0"),
            msg("assistant", "done", stamp + 3),
        ])

    def evidence(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            tool_id = re.search(r"\[(t\d+\.\d+) read_file", text)[1]
            return {"claims": [{"kind": "finding", "subject": topic, "text": f"{topic} finding",
                                "cites": ["u1", tool_id]}]}
        cid = re.search(r"(?m)^(c\d+) \|", text)[1]
        return {"operations": [page(cid, topic, text=f"{topic} finding")]}

    topic = "prior"
    conversation("desktop", topic, h.now - 4000)
    h.on()
    h.handler = evidence
    h.run()
    first = active(h)["p1"]
    if forget == "before":
        h.command("forget", "p1")
    if action == "rename":
        sessions.rename_session("desktop", "earlier")
    elif action == "delete":
        sessions.delete_session("desktop")
    else:
        h.directory.rename(h.root / "detached")
        h.directory.mkdir()
    topic = "replacement"
    conversation("other" if action == "orphan" else "desktop", topic, h.now - 3000)
    if action == "orphan":
        sessions.rename_session("other", "desktop")
    if forget == "after":
        h.command("forget", "p1")
    assert not active(h)
    assert not h.writer.storage.snapshot(h.rows("SELECT * FROM wiki_digests")).new
    h.sent.clear()
    h.now += 601
    h.writer = h.new_writer()
    h.run(manual=True)
    assert any("replacement result" in text for _, text, _ in h.sent)
    assert all("prior result" not in text and "prior finding" not in text for _, text, _ in h.sent)
    [replacement] = active(h).values()
    assert replacement.record_id != first.record_id and "replacement finding" in replacement.content
    assert replacement.metadata["citations"][1]["ref"] == "tool:desktop:call_0"
    old = h.memory.record_store.get(first.record_id, include_pages=True)
    assert old.status == "forgotten" and old.metadata["citations"][1]["ref"] != "tool:desktop:call_0"
    assert old.metadata["citations"][0] == first.metadata["citations"][0]
    [claim] = h.writer.storage.snapshot([]).wiki.claims.values()
    assert claim.text == "replacement finding"


def _keep_source(cid, version):
    change = update("p2", version, cid, f"Later finding v{version + 1}")
    change["current"].append({"text": "Shared evidence", "cites": ["c1"]})
    return change


@pytest.mark.parametrize("operation", ["undo", "forget"])
def test_surviving_page_keeps_its_old_citation_for_updates_only(wiki_home, operation):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "Removed topic"), page(cid, "Kept topic")])
    h.run()
    storage = h.writer.storage
    if operation == "undo":
        h.session("second")
        on_merge(h, lambda cid: [_keep_source(cid, 1)])
        h.run(manual=True)
        assert storage.undo(1, h.now) == ["p2"]  # Only the later version survives.
    else:
        h.command("forget", "p1")
    before = active(h)
    assert set(before) == {"p2"}
    version = before["p2"].metadata["page"]["version"]
    h.session("third")

    def revise(request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            return h.answer(request, packet)
        cid = re.search(r"(?m)^(c\d+) \|", text)[1]
        change = (_keep_source(cid, version) if f"p2 version {version}:" in text
                  else page(cid, "Kept topic"))
        return {"operations": [change]}

    h.handler = revise
    h.run(manual=True)
    after = active(h)
    assert set(after) == {"p2"}
    kept = after["p2"]
    assert kept.supersedes_id == before["p2"].record_id
    assert kept.metadata["page"]["version"] == version + 1
    assert citations(h) == {(kept.record_id, 1), (kept.record_id, 3 if operation == "forget" else 5)}
    original = h.rows("SELECT * FROM wiki_digests WHERE id=1")
    snapshot = h.new_writer().storage.snapshot(original)
    assert snapshot.heads == after and "c1" in snapshot.wiki.claims
    assert not snapshot.new
    assert storage.undo(kept.metadata["pass_id"], h.now) == []
    assert storage.snapshot([]).heads == before


@pytest.mark.parametrize("source", ["archive:1", "turn-archive:1"])
def test_forgotten_memory_source_cannot_be_kept_as_page_evidence(wiki_home, source):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "Removed topic"), page(cid, "Kept topic")])
    h.run()
    h.command("forget", "p1")
    memory = h.memory.add_record(kind="observation", content="Original evidence", source_message_id=source)
    assert h.memory.forget_record(memory.record_id)
    assert not h.writer.storage.snapshot([]).heads
    h.session("second")
    on_merge(h, lambda cid: [page(cid, "Kept topic")])
    h.run(manual=True)
    assert set(active(h)) == {"p2"}
    assert h.writer.storage.history(1)[0]["operations"][0]["cause"] == "duplicate_title"


@pytest.mark.parametrize("mixed", [False, True])
def test_forgotten_memory_can_be_removed_on_the_next_page_revision(wiki_home, mixed):
    h = wiki_home
    h.session()
    h.on()

    def initial(cid):
        draft = page(cid, "Local topic", text="withdrawn detail")
        draft["summary"] = "withdrawn summary"
        draft["open"] = [{"text": "withdrawn question"}]
        return [draft]

    on_merge(h, initial)
    h.run()
    if mixed:
        h.session("second")

        def extend(cid):
            change = update("p1", 1, cid, "Still supported")
            change["current"].append({"text": "withdrawn detail", "cites": ["c1"]})
            change["summary"] = "withdrawn summary"
            return [change]

        on_merge(h, extend)
        h.run(manual=True)
    memory = h.memory.add_record(kind="observation", content="old observation", source_message_id="turn-archive:1")
    assert h.memory.forget_record(memory.record_id)
    original = active(h)["p1"]
    version = original.metadata["page"]["version"]
    start = len(h.sent)

    def revise(request, packet):
        prompt = packet["messages"][-1]["content"]
        if prompt.startswith("Session:"):
            return h.answer(request, packet)
        cid = re.search(r"(?m)^(c\d+) \|", prompt)[1]
        if f"p1 version {version}:" not in prompt:
            return {"operations": [page(cid, "Local topic")]}
        return {"operations": [update("p1", version, cid, f"Current fact {version}")]}

    h.handler = revise
    for name in ("third", "fourth"):
        h.session(name)
        h.run(manual=True)
        assert set(active(h)) == {"p1"}
        revised = active(h)["p1"]
        assert revised.metadata["page"]["version"] == version + 1
        assert f"Current fact {version}" in revised.content and "withdrawn detail" not in revised.content
        assert (revised.record_id, 1) not in citations(h)
        version += 1
    prompts = "\n".join(text for _, text, _ in h.sent[start:])
    for old in ("withdrawn detail", "withdrawn summary", "withdrawn question"):
        assert old not in prompts
    if mixed:
        assert "Still supported" in prompts


@pytest.mark.parametrize(("subject", "body", "visible"), [
    ("AI deployment", "Review complete", True),
    ("Notes", "AI deployment is ready", True),
    ("Notes", "daily update on something else", False),
    ("Forecast", "cloudy with rain", False),
])
def test_reopening_a_topic_needs_a_matching_name_in_independent_evidence(wiki_home, subject, body, visible):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "AI", text="withdrawn sentence")])
    h.run()
    memory = h.memory.add_record(kind="observation", content="past", source_message_id="turn-archive:1")
    assert h.memory.forget_record(memory.record_id)
    h.session("second")
    prompts = []

    def respond(request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            answer = h.answer(request, packet)
            for claim in answer["claims"]:
                claim.update(subject=subject, text=body)
            return answer
        prompts.append(text)
        cid = re.search(r"(?m)^(c\d+) \|", text)[1]
        if "p1 version 1:" in text:
            return {"operations": [update("p1", 1, cid, "verified new statement")]}
        return {"operations": [page(cid, "AI")]}

    h.handler = respond
    h.run(manual=True)
    assert prompts and all("withdrawn sentence" not in text for text in prompts)
    assert ("p1 version 1:" in prompts[0]) is visible
    assert set(active(h)) == {"p1"}
    assert active(h)["p1"].metadata["page"]["version"] == (2 if visible else 1)


def test_a_filtered_claim_cannot_reopen_a_withdrawn_topic_in_an_unrelated_merge(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "Local topic")])
    h.run()
    memory = h.memory.add_record(kind="observation", content="old", source_message_id="archive:1")
    assert h.memory.forget_record(memory.record_id)
    h.session("second")
    snapshots = []

    def respond(request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            answer = h.answer(request, packet)
            claim = answer["claims"][0]
            claim["text"] = "filtered-marker"
            answer["claims"].append({**claim, "subject": "Recipes", "text": "Add sugar."})
            return answer
        snapshots.append(h.writer.storage.snapshot(h.writer.storage.pending()))
        return {"operations": [{"op": "skip", "claims": re.findall(r"(?m)^(c\d+) \|", text), "reason": "duplicate"}]}

    h.handler = respond
    h.run(manual=True)
    snapshot = snapshots[0]
    assert "p1" in snapshot.heads
    snapshot.exclude_credentials(["filtered-marker"])
    assert [c.subject for c in snapshot.new] == ["Recipes"]
    assert not snapshot.heads and not snapshot.wiki.pages
    assert "Local topic" not in snapshot.wiki.prompt(local_day(h.now), 3, snapshot.new)


@pytest.mark.parametrize("action", ["update", "retire"])
def test_undo_skips_only_pages_that_would_restore_forgotten_memory_evidence(wiki_home, action):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "Local topic", text="withdrawn statement")])
    h.run()
    memory = h.memory.add_record(kind="observation", content="old", source_message_id="turn-archive:1")
    assert h.memory.forget_record(memory.record_id)
    h.session("second")
    on_merge(h, lambda cid: [
        update("p1", 1, cid, "fresh statement") if action == "update"
        else {"op": "retire", "page": "p1", "version": 1, "reason": "obsolete"},
        page(cid, "Other topic"),
    ])
    h.run(manual=True)
    assert set(active(h)) == ({"p1", "p2"} if action == "update" else {"p2"})
    result = h.command("undo", "2")
    assert "跳过" in result and "p1" in result and "p2" not in result
    assert all(number != 1 for _, number in citations(h))
    remaining = h.new_writer().storage.pages()
    if action == "retire":
        assert not remaining
    else:
        [kept] = remaining
        assert "fresh statement" in kept.content and "withdrawn statement" not in kept.content
        h.session("third")
        on_merge(h, lambda cid: [update("p1", 2, cid, "third statement")])
        h.run(manual=True)
        assert "third statement" in active(h)["p1"].content


def test_same_title_is_allowed_in_distinct_project_scopes(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "Shared title"), page(cid, "Shared title", project="project")])
    h.run()
    assert {record.metadata["scope"] for record in active(h).values()} == {"global", "project"}


def test_forgetting_one_page_does_not_make_its_old_claim_available_to_new_pages(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    on_merge(h, lambda cid: [page(cid, "Removed topic"), page(cid, "Kept topic")])
    h.run()
    h.command("forget", "p1")
    before = active(h)
    h.session("later")
    on_merge(h, lambda cid: [
        page(cid, "Kept topic"), page("c1", "Copied evidence"), page(cid, "Kept topic", project="project"),
    ])
    h.run(manual=True)
    same, copied, independent = h.writer.storage.history(1)[0]["operations"]
    assert same["cause"] == "duplicate_title" and copied["skipped"] == "invalid_cite"
    assert {r.record_id for r in active(h).values()} == {before["p2"].record_id, independent["after"]}
    assert active(h)[independent["page"]].metadata["workspace_key"] == "/synthetic/project"
