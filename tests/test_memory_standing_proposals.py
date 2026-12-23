import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from agent.cli.memory_commands import execute_memory_command
from agent.runtime import memory_proposals as mp
from agent.runtime.memory import STANDING_SECTION_CHARS, MemoryStore
from agent.runtime.time_utils import user_zone
from test_memory_proposals import ScriptedModel, _world


NOW = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)


def test_review_selects_exactly_the_relevant_and_oldest_standing_records(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    msg = mp.ArchiveMessage(1, "s", "user", "walnut latch orange", NOW.timestamp(), "project-a")

    def add(i, group, text, **metadata):
        return store.add_record(
            kind="user_fact",
            content=text,
            metadata={"standing": group, **metadata},
            last_confirmed_at=(NOW - timedelta(days=85 - i)).isoformat(),
        )

    critical = [add(i, "critical", f"critical fixture {i}") for i in range(76)]
    about = add(76, "about_user", "Profile fixture")
    oldest = add(77, "notes", "Old note")
    omitted = add(78, "notes", "New note")
    partial = add(79, "notes", "walnut latch silver")
    exact = add(80, "notes", "walnut latch orange")
    store.remember(kind="preference", summary="orange")
    add(81, "critical", "walnut latch", scope="project", workspace_key="project-b")
    selected = mp.reviewed_memories(store, [msg])
    assert [r.record_id for r in selected.values()] == [r.record_id for r in [exact, partial, *critical, about, oldest]]
    assert len(selected) == 80 and sum(len(store.memory_summary(r)) for r in selected.values()) <= 12800
    assert store.forget_record(omitted.record_id)
    assert {r.record_id for r in mp.reviewed_memories(store, [msg]).values()} == {
        r.record_id for r in [*critical, about, oldest, partial, exact]
    }


def test_request_standing_fields_prompt_and_full_content_overflow(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    msg = mp.ArchiveMessage(1, "s", "user", "unrelated", NOW.timestamp(), "p")
    marked = [
        store.add_record(kind="user_fact", content=word * (STANDING_SECTION_CHARS // 2 + 100),
                         metadata={"standing": "notes"}) for word in ("a", "b")
    ]
    store.add_record(
        kind="user_fact",
        content="x" * 1000,
        metadata={"standing": "critical", "scope": "project", "workspace_key": "other"},
    )
    ordinary, _ = store.remember(kind="user_fact", summary="Ordinary")
    request = mp.build_request(mp.reviewed_memories(store, [msg]), [msg], store)
    assert "at most 3 per review; it needs no evidence" in request[0]["content"]
    assert "An episode is never standing." in request[0]["content"]
    body = json.loads(request[1]["content"])
    assert body["standing_overflow_chars"] == 200
    saved = {r["id"]: r for r in body["saved_memories"]}
    for r in marked:
        assert (saved[r.record_id[:8]]["standing"], saved[r.record_id[:8]]["confirmed"]) == (
            "notes",
            datetime.fromisoformat(r.last_confirmed_at).astimezone(user_zone()).date().isoformat(),
        )
    assert set(saved[ordinary.record_id[:8]]).isdisjoint({"standing", "confirmed"})
    store.forget_record(marked[0].record_id)
    assert "standing_overflow_chars" not in json.loads(
        mp.build_request(mp.reviewed_memories(store, [msg]), [msg], store)[1]["content"]
    )


def test_standing_proposals_have_separate_quota_cooldown_and_target_priority(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    msg = mp.ArchiveMessage(1, "s", "user", "fixture evidence", NOW.timestamp(), "")

    def record(i, kind="user_fact", **metadata):
        return store.add_record(kind=kind, content=f"Existing fixture number {i}", metadata=metadata)

    def changed(days):
        return [{"at": (NOW - timedelta(days=days)).isoformat(), "event": "standing"}]

    recent, eligible = record(0, lifecycle_events=changed(13)), record(1, lifecycle_events=changed(14))
    episode, revised, forgotten, same = record(2, "episode"), record(3), record(4), record(5, standing="notes")
    others = [record(i) for i in range(6, 9)]
    memories = {r.record_id[:8]: r for r in [recent, eligible, episode, revised, forgotten, same, *others]}

    def move(r, value="notes"):
        return {"action": "standing", "memory_id": r.record_id[:8], "standing": value, "reason": "Lasting"}

    items = [
        move(recent),
        move(episode),
        move(same),
        move(revised),
        move(forgotten),
        move(eligible, "bad"),
        {"action": "standing", "memory_id": "not-here", "standing": "notes"},
        move(eligible),
        *map(move, others),
    ]
    items += [
        {"action": "revise", "memory_id": revised.record_id, "content": "changed", "standing": "none", "evidence": [1]},
        {"action": "forget", "memory_id": forgotten.record_id, "evidence": [1]},
    ]
    items += [
        {"action": "remember", "kind": kind, "summary": f"Brand new statement {i}", "standing": group, "evidence": [1]}
        for i, (kind, group) in enumerate(
            [("episode", "notes"), ("preference", "invalid"), ("preference", "about_user")]
        )
    ]
    parsed = mp.parse_proposals(json.dumps({"proposals": items}), memories, [msg], store, now=NOW)
    moves = [(p, e) for p, e in parsed if p["action"] == "standing"]
    assert [p["memory_id"] for p, _ in moves] == [r.record_id for r in [eligible, *others[:2]]]
    assert all(e == [] and p["previous"] and p["reason"] == "Lasting" for p, e in moves)
    assert len(parsed) == 8
    assert [p.get("standing") for p, _ in parsed if p["action"] == "remember"] == [None, None, "about_user"]
    assert next(p for p, _ in parsed if p["action"] == "revise")["standing"] == "none"
    for target, value in [(episode, "critical"), (revised, "bad")]:
        bad = {"action": "revise", "memory_id": target.record_id, "content": "new", "standing": value, "evidence": [1]}
        [(p, _)] = mp.parse_proposals(json.dumps({"proposals": [bad]}), memories, [msg], store, now=NOW)
        assert p["action"] == "revise" and "standing" not in p


def test_accept_standing_changes_only_the_group_and_dismisses_inactive(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    record, _ = store.remember(kind="user_fact", summary="A lasting fact")

    def propose():
        [pid] = store.record_store.add_proposals(
            [
                (
                    {
                        "action": "standing",
                        "memory_id": record.record_id,
                        "standing": "critical",
                        "previous": record.content,
                        "previous_standing": "",
                        "reason": "Review",
                    },
                    [],
                )
            ],
            model="fake",
        )
        return pid

    pid = propose()
    listing, error = execute_memory_command(store, ["proposals"], session_id="s")
    label = f'standing #{record.record_id[:8]} "{record.content}" → 必须知道'
    assert not error
    scheduler = mp.ConsolidationScheduler(store, tmp_path / "archive", lambda: (None, ""), notify=lambda e: None)
    brief = scheduler.status_event()["proposals"][0]["summary"]
    output, error = execute_memory_command(store, ["accept", str(pid)], session_id="s")
    assert not error and record.record_id[:8] in output
    saved = store.record_store.get(record.record_id)
    assert saved.status == "active" and saved.content == record.content and saved.metadata["standing"] == "critical"
    assert label in listing and label in brief
    assert saved.metadata["lifecycle_events"][-1]["source"] == "consolidation"
    pid = propose()
    store.forget_record(record.record_id)
    assert "dismissed" in execute_memory_command(store, ["accept", str(pid)], session_id="s")[0]
    assert store.record_store.proposals(status="dismissed")[0]["id"] == pid


@pytest.mark.parametrize("remove", [False, True])
def test_auto_revises_a_standing_address(tmp_path, remove):
    store, archive, _, _ = _world(tmp_path, [("u", "user", "我搬到上海了")])
    old = store.add_record(
        kind="user_fact", content="住在新加坡", metadata={"standing": "about_user"}, last_confirmed_at="2026-01-01"
    )

    def reply(body):
        [target] = body["saved_memories"]
        assert target["standing"] == "about_user"
        return {
            "proposals": [
                {
                    "action": "revise",
                    "memory_id": target["id"],
                    "content": "住在上海",
                    **({"standing": "none"} if remove else {}),
                    "evidence": [body["messages"][0]["id"]],
                }
            ]
        }

    scheduler = mp.ConsolidationScheduler(
        store, archive, lambda: (ScriptedModel(reply), "scripted"), mode="auto", notify=lambda e: None
    )

    async def cycle():
        scheduler.request()
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(cycle())
    assert store.record_store.get(old.record_id).status == "superseded"
    [new] = store.record_store.list_records(status="active")
    assert new.content == "住在上海" and (new.metadata.get("standing") == (None if remove else "about_user"))
    block = store.standing_block()[0]
    assert "住在新加坡" not in block and ("住在上海" in block) == (not remove)


@pytest.mark.parametrize("mode", ["review", "auto"])
def test_manual_standing_review_uses_only_scoped_records_and_never_advances_cursor(tmp_path, mode):
    store = MemoryStore(tmp_path / "memory.db")
    records = [
        store.add_record(
            kind="preference",
            content=f"Lasting convention {i}",
            metadata={"lifecycle_events": [{"at": NOW.isoformat(), "event": "standing"}]},
        )
        for i in range(5)
    ]
    store.add_record(kind="episode", content="a single event")
    store.add_record(kind="observation", content="pending", metadata={"conflict_state": "pending"})
    store.add_record(
        kind="observation", content="out of scope", metadata={"scope": "project", "workspace_key": "other"}
    )

    def reply(body):
        assert set(body) == {"saved_memories"}
        assert {m["id"] for m in body["saved_memories"]} == {r.record_id[:8] for r in records}
        return {
            "proposals": [
                *({"action": "standing", "memory_id": r.record_id, "standing": "notes"} for r in records),
                {"action": "remember", "kind": "preference", "summary": "Injected", "evidence": [1]},
            ]
        }

    model = ScriptedModel(reply)
    scheduler = mp.ConsolidationScheduler(
        store,
        tmp_path / "no-archive",
        lambda: (model, "scripted", lambda: ""),
        mode=mode,
        load_reasoning=lambda: "high",
        notify=lambda e: None,
    )
    store.record_store.set_meta("consolidation_through", "123")

    async def cycle():
        scheduler.tick(busy=False)
        assert scheduler.task is None
        msg, error = execute_memory_command(
            store, ["consolidation", "standing-review"], session_id="s", consolidation=scheduler
        )
        assert msg == "A standing review starts at the next idle moment." and not error
        scheduler.tick(busy=True)
        assert scheduler.task is None
        scheduler.tick(busy=False)
        await scheduler.task
        scheduler.tick(busy=False)

    asyncio.run(cycle())
    assert not scheduler.last_result.skipped and len(model.requests) == 1
    assert model.options == [
        {
            "disable_thinking": False,
            "reasoning_effort": "high",
            "request_timeout": 300,
            "max_retries": 0,
            "temperature": 0.1,
            "max_tokens": 1500,
        }
    ]
    assert len(store.record_store.proposals()) == (5 if mode == "review" else 0)
    assert all(
        (store.record_store.get(r.record_id).metadata.get("standing") == "notes") == (mode == "auto") for r in records
    )
    assert store.record_store.meta("consolidation_through") == "123"
    assert store.record_store.meta("consolidation_last_run") == ""


def test_backfill_checks_route_and_consent_before_dispatch(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    store.remember(kind="user_fact", summary="A fixture")
    model = ScriptedModel({"proposals": []})
    for route, reason in [((None, "no_model"), "no_model"), ((model, "scripted", lambda: "revoked"), "revoked")]:
        assert asyncio.run(mp.review_standing(store, lambda route=route: route)).skipped == reason
    assert model.requests == []
