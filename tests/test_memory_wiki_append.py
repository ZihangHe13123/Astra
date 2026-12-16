"""Publishing and resuming exactly the bytes that went into a paid digest."""

import json
from pathlib import Path

import pytest

from agent.runtime.wiki import source
from wiki_p2_support import fail_part_two, msg, part_numbers, two_parts, wiki_home as wiki_home


def append_owner(h):
    h.session(messages=[msg("user", "one more question after the paid batch", h.now - 100)], append=True)


def assert_only_new_owner(h, start):
    prompts = [text for _, text, _ in h.sent[start:] if text.startswith("Session:")]
    assert len(prompts) == 1 and "one more question after the paid batch" in prompts[0]
    assert "owner 0" not in prompts[0] and "owner 8" not in prompts[0]


def test_same_session_append_and_busy_publish_only_the_inflight_prefix(wiki_home):
    h = wiki_home
    store = two_parts(h)
    before = store.jsonl_path.stat().st_size
    h.on()

    def answer(request, packet):
        if len(h.sent) == 1:
            append_owner(h)
            h.writer.tick(busy=True)
        return h.answer(request, packet)

    h.handler = answer
    h.run()
    assert part_numbers(h) == [1, 2] and h.writer.pause == "busy"
    assert h.rows("SELECT status,end_offset FROM wiki_digests") == [{"status": "pending", "end_offset": before}] * 2
    assert not h.writer.storage.history() and store.jsonl_path.stat().st_size > before
    h.now += 3601
    h.writer = h.new_writer()
    h.handler = h.answer
    h.run(manual=True)
    assert_only_new_owner(h, 2)
    assert h.rows("SELECT start_offset FROM wiki_digests ORDER BY id")[-1]["start_offset"] == before


@pytest.mark.parametrize("appended", [False, True])
@pytest.mark.parametrize("committed_prefix", [False, True])
def test_paid_prefix_is_hashed_once_on_resume(wiki_home, monkeypatch, appended, committed_prefix):
    h = wiki_home
    h.on()
    if committed_prefix:
        h.session()
        h.run()
        h.now += 7200
        h.sent.clear()
    store = two_parts(h, append=committed_prefix)
    before = store.jsonl_path.stat().st_size
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2] and not h.writer.storage.pending()
    if appended:
        append_owner(h)

    opened = Path.open
    reads = []

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def read(self, size=-1):
            chunk = self.stream.read(size)
            reads.append(len(chunk))
            return chunk

        def readline(self, size=-1):
            chunk = self.stream.readline(size)
            reads.append(len(chunk))
            return chunk

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

    def count(path, *args, **kwargs):
        stream = opened(path, *args, **kwargs)
        return Reader(stream) if path == store.jsonl_path and args[:1] == ("rb",) else stream

    h.now += 3601
    h.writer = h.new_writer()
    h.handler = h.answer
    with monkeypatch.context() as watch:
        watch.setattr(Path, "open", count)
        h.run(manual=True)
    assert part_numbers(h) == [1, 2, 2]
    assert sum(reads) == before and before > 0
    assert h.rows("SELECT end_offset FROM wiki_digests ORDER BY id DESC LIMIT 2") == [{"end_offset": before}] * 2
    if appended:
        start = len(h.sent)
        h.run(manual=True)
        assert_only_new_owner(h, start)


@pytest.mark.parametrize("change", ["overwrite_then_grow", "replace", "truncate"])
def test_file_mutations_invalidate_staged_proofs(wiki_home, change):
    h = wiki_home
    store = two_parts(h)
    h.on()
    fail_part_two(h, "network")
    h.run()
    assert part_numbers(h) == [1, 2]
    path = store.jsonl_path
    raw = path.read_bytes()
    if change == "overwrite_then_grow":
        assert raw.endswith(b"\n")
        path.write_bytes(raw[:-1] + b" \n")
    elif change == "replace":
        other = path.with_suffix(".replacement")
        other.write_bytes(raw + b"\n")
        other.replace(path)
    else:
        path.write_bytes(raw[:-1])
    h.writer = h.new_writer()
    h.now += 3601
    h.handler = h.answer
    h.run(manual=True)
    assert h.rows("SELECT staged FROM wiki_session_work") == [{"staged": ""}]
    assert part_numbers(h)[2:3] == [1]


def test_inflight_same_inode_rewrite_then_growth_cannot_publish_paid_results(wiki_home):
    h = wiki_home
    store = two_parts(h)
    h.on()

    def change(request, packet):
        if len(h.sent) == 1:
            raw = store.jsonl_path.read_bytes()
            store.jsonl_path.write_bytes(raw[:-1] + b" \n")
        return h.answer(request, packet)

    h.handler = change
    h.run()
    assert part_numbers(h) == [1, 2] and not h.rows("SELECT id FROM wiki_digests")
    assert h.rows("SELECT staged FROM wiki_session_work") == [{"staged": ""}]
    h.handler = h.answer
    h.run()
    assert part_numbers(h) == [1, 2, 1, 2]


@pytest.mark.parametrize("change", ["grant", "model", "revoke"])
def test_digest_staging_survives_changes_to_merge_only(wiki_home, change):
    h = wiki_home
    two_parts(h)
    h.on()
    fail_part_two(h, "network")
    h.run()
    original = h.rows("SELECT staged FROM wiki_session_work")[0]["staged"]
    assert original
    if change == "model":
        h.command("model", "merge", "local::other")
    else:
        if change == "revoke":
            h.command("revoke", "merge")
            h.now += 601
            h.run(manual=True)
            assert part_numbers(h) == [1, 2] and h.writer.pause == "consent_needed"
        choice = h.prefs.selection(h.prefs.settings(), "merge")
        h.command("allow", "merge", choice.destination.identifier)
    assert h.rows("SELECT staged FROM wiki_session_work")[0]["staged"] == original
    h.now += 601
    h.writer = h.new_writer()
    h.handler = h.answer
    h.run(manual=True)
    assert part_numbers(h) == [1, 2, 2] and len(h.writer.storage.history()) == 1


def test_merge_revoked_in_flight_preserves_paid_digest_until_both_stages_ready(wiki_home):
    h = wiki_home
    two_parts(h)
    h.on()

    def revoke(request, packet):
        if len(h.sent) == 2:
            h.command("revoke", "merge")
        return h.answer(request, packet)

    h.handler = revoke
    h.run()
    assert not h.rows("SELECT id FROM wiki_digests")
    stage = json.loads(h.rows("SELECT staged FROM wiki_session_work")[0]["staged"])
    assert set(stage["parts"]) == {"0", "1"} and part_numbers(h) == [1, 2]
    choice = h.prefs.selection(h.prefs.settings(), "merge")
    h.command("allow", "merge", choice.destination.identifier)
    h.handler = h.answer
    h.run(manual=True)
    assert part_numbers(h) == [1, 2] and len(h.writer.storage.pages()) == 1


def test_append_during_commit_verification_keeps_paid_work_for_next_scan(wiki_home, monkeypatch):
    h = wiki_home
    two_parts(h)
    h.on()

    def append_once(request, packet):
        if len(h.sent) == 1:
            append_owner(h)
        return h.answer(request, packet)

    h.handler = append_once
    match = source._matches_segments

    def append_again(handle, segments, end):
        matches = match(handle, segments, end)
        h.session(messages=[msg("user", "another append during verification", h.now - 50)], append=True)
        return matches

    with monkeypatch.context() as watch:
        watch.setattr(source, "_matches_segments", append_again)
        h.run()
    assert part_numbers(h) == [1, 2] and not h.rows("SELECT id FROM wiki_digests")
    h.now += 3601
    h.handler = h.answer
    h.run(manual=True)
    assert part_numbers(h) == [1, 2] and len(h.rows("SELECT id FROM wiki_digests")) == 2


def test_round_two_staging_with_matching_authorization_survives_the_upgrade(wiki_home):
    h = wiki_home
    two_parts(h)
    h.on()
    fail_part_two(h, "network")
    h.run()
    access = h.prefs.routes()["digest"]
    with h.memory.record_store.core_transaction() as db:
        stage = json.loads(db.execute("SELECT staged FROM wiki_session_work").fetchone()[0])
        del stage["stamp"]
        stage.update(authorization=access.previous_authorization, controls=access.previous_controls)
        db.execute("UPDATE wiki_session_work SET staged=?", (json.dumps(stage),))
    append_owner(h)
    h.writer = h.new_writer()
    h.now += 3601
    h.handler = h.answer
    h.run(manual=True)
    assert part_numbers(h) == [1, 2, 2] and len(h.rows("SELECT id FROM wiki_digests")) == 2
