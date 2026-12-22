"""Real idle scheduler, ledger, inventory and undo with a controlled HTTP peer."""

import asyncio
from datetime import datetime
from dataclasses import replace
import json
from math import ceil
from pathlib import Path

import httpx
import pytest

from agent.cli import model_catalog
from agent.cli.skill_commands import execute_skill_command
from agent.runtime.skill_health import mark_problem, resolve_problem
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skill_provenance import read_visibility, visibility_path
from agent.runtime.skill_review_idle import choose
from agent.runtime.skill_upkeep import QUIET_SECONDS
from agent.runtime.token_estimator import estimate_value_tokens
from test_skill_curation import skill
from test_skill_review import NAME, NOTE, case as case, command, enable, source
from test_skill_visibility import change, confirm
from wiki_p2_support import wiki_home as wiki_home

DAY = QUIET_SECONDS + 1


def add(h, *names, body="Read the report locally. Check totals."):
    for name in names:
        h.learned.manage("create", name, content=skill(name, body), source={"excerpt": "PRIVATE_HISTORY_" + name})


def decide(action, *names, **fields):
    return {"action": action, "names": list(names), "reason": "test", **fields}


def keep(_, body):
    packet = json.loads(body["messages"][-1]["content"])
    return {"actions": [decide("keep", n) for n in packet["items"]]}


def allow(h):
    command(h, "allow", choose(h.book.state()).status.destination_id)


@pytest.fixture
def auto(case):
    h = case
    entry = h.entries[0]
    h.entries[0] = replace(entry, profile=replace(entry.profile, max_tokens=32000))
    enable(h)
    command(h, "auto")
    allow(h)
    h.handler = keep
    h.job.notify = h.notices.append
    h.visible = lambda: read_visibility(h.skills.root, h.book.scope)
    h.log = lambda: h.book.state().get("curation", {})
    h.paused = lambda: h.learned._state().get("curation_paused", {}).get(h.book.scope, {})
    return h


def test_old_grant_p4_first_then_separate_scope_and_budget(auto):
    h = auto
    h.book.update(lambda s: s["egress"].pop("bodies"))
    add(h, "new-guide")
    h.now += DAY
    h.exit_code = 2
    source(h)
    h.handler = lambda *_: {"issues": []}
    h.tick()
    assert len(h.sent) == 1 and "calls" in json.loads(h.sent[0][1])
    assert h.sent[0][2]["max_tokens"] == 4096
    h.tick()
    assert len(h.sent) == 1 and h.job.pause == "egress_scope"
    assert "egress_scope" in command(h)
    allow(h)
    command(h, "budget", "1")
    h.tick()
    assert h.job.pause == "daily_limit"
    command(h, "budget", "4")
    h.handler = keep
    h.tick()
    assert len(h.sent) == 2, (h.job.pause, h.log())
    assert h.book.state()["usage"]["requests"] == 2
    assert h.book.state()["usage"]["curation"]
    assert not h.notices
    h.now += DAY
    h.tick()
    assert len(h.sent) == 2


def test_quiet_period_full_body_budget_no_private_fields_or_network_lock(auto):
    h = auto
    add(h, "new-guide", body="测" * 6500)
    add(h, "sensitive", body="PRIVATE_TOKEN=fixture-key-value")
    h.tick()
    assert not h.sent and "recent_edit" in command(h)
    h.now += DAY
    async def delayed(request, body):
        with h.learned.locked():
            pass
        other = h.new()
        await other.run_idle()
        assert other.pause == "owned"
        h.job.busy = True
        packet = json.loads(body["messages"][-1]["content"])
        limit = 8192 + sum(estimate_value_tokens(row["content"]) for row in packet["items"].values())
        assert body["max_tokens"] == limit
        assert request.extensions["timeout"] == dict(connect=300, write=300, pool=300, read=60 + ceil(limit / 20))
        return {"actions": [decide("rewrite", NAME, content=skill(NAME, "Read locally. Do not upload.")),
                            decide("keep", "new-guide")]}
    h.handler = delayed
    h.tick()
    assert len(h.sent) == 1 and len(h.notices) == 1, (h.job.pause, h.log())
    text = h.sent[0][1]
    assert all(word not in text for word in ("PRIVATE_HISTORY", "ATTACHMENT", "astra_learning_scope", "sensitive", "issues"))
    assert set(json.loads(text)["items"][NAME]["health"]) == {"reads", "writes", "problems"}
    assert h.log()["skipped"]["sensitive"] == "unsafe_content"
    assert h.learned._snapshot(NAME)["references/a.md"] == "ATTACHMENT"


def test_mixed_merge_archive_keep_and_complete_undo(auto):
    h = auto
    add(h, "ledger-a", "ledger-b", "week-log")
    index = h.learned._state()
    index.update(cursor="first", review_coverage={"test": {}}, last_review="manual")
    h.learned._json(h.learned.home / "index.json", index)
    before = {n: h.learned._snapshot(n) for n in index["skills"]}
    h.handler = lambda *_: {"actions": [
        decide("merge", "ledger-a", "ledger-b", content=skill("ledger-a", "Check totals and exceptions.")),
        decide("archive", "week-log"), decide("keep", NAME)]}
    h.now += DAY
    h.tick()
    assert set(h.visible()) == {"ledger-b", "week-log"}, (h.job.pause, h.log())
    assert all(row["background"] for row in h.visible().values())
    for n in h.visible():
        assert h.learned._snapshot(n) == before[n]
        with pytest.raises((FileNotFoundError, ValueError, PermissionError)):
            h.skills.view(n)
    current = h.learned._state()
    assert len(current["skills"]["ledger-a"]["sources"]) == 2
    assert all(current[k] == index[k] for k in ("cursor", "review_coverage", "last_review"))
    rid = h.log()["last"]
    notice, = h.notices
    assert notice["type"] == "learning_review" and "/learn undo " + rid in notice["message"]
    assert "已保存，未做行为验证" in notice["message"]
    h.now += DAY
    h.tick()
    assert len(h.sent) == 1
    with pytest.raises(ValueError, match="independent"):
        h.learned.undo(rid, "ledger-a")
    h.learned.undo(rid)
    assert not h.visible() and set(h.paused()) == set(before) - {NAME}
    assert h.learned._state()["skills"] == index["skills"]
    assert before == {n: h.learned._snapshot(n) for n in before}
    h.learned.manage("patch", "ledger-a", old_string="totals", new_string="totals twice")
    h.now += DAY
    h.tick()
    assert len(h.sent) == 1
    command(h, "resume", "ledger-a")
    h.handler = keep
    h.tick()
    assert len(h.sent) == 2
    assert "ledger-b" not in h.sent[-1][1]


@pytest.mark.parametrize("mode", ["archive", "merge", "description", "reference"])
def test_attachment_is_protected(auto, mode):
    h = auto
    add(h, "other")
    actions = [decide("keep", "other")]
    if mode == "merge":
        actions = [decide("merge", "other", NAME, content=skill("other"))]
    elif mode == "archive":
        actions.append(decide("archive", NAME))
    else:
        text = (skill(NAME).replace("Debug", "Print") if mode == "description"
                else skill(NAME, "[Use](references/a.md)"))
        actions.append(decide("rewrite", NAME, content=text))
    h.handler = lambda *_: {"actions": actions}
    h.now += DAY
    before = h.learned._state()
    h.tick()
    assert h.log()["versions"][NAME]["status"] == "failed"
    assert not h.notices and not h.visible() and h.learned._state() == before


@pytest.mark.parametrize("change_during", ["mode", "revoke", "edit", "dormant", "workspace"])
def test_old_decision_discarded(auto, change_during):
    h = auto
    def concurrent(_, body):
        if change_during == "mode":
            h.book.command(["suggest"])
            h.book.command(["auto"])
        elif change_during == "revoke":
            h.book.command(["revoke"])
        elif change_during == "edit":
            h.learned.manage("patch", NAME, old_string="Run checker", new_string="Run local checker")
        elif change_during == "dormant":
            change(h.skills, "dormant", NAME)
        else:
            h.agent._source_tracking_workdir = lambda: h.root.parent
        return {"actions": [decide("rewrite", NAME, content=skill(NAME, "Stale decision."))]}
    h.handler = concurrent
    h.now += DAY
    h.tick()
    assert h.sent and "sending" not in h.book.state()
    assert h.book.state()["pause"] and not h.log().get("versions"), (h.job.pause, h.log())
    assert "Stale" not in h.learned._path(NAME).read_text() and not h.notices


@pytest.mark.parametrize("source_kind", ["user", "model", "review"])
@pytest.mark.parametrize("during", [False, True])
def test_all_flag_sources_protect_the_whole_skill(auto, source_kind, during):
    from agent.runtime.skill_review_evidence import evidence
    from agent.runtime.tools.registry import ToolRegistry
    from agent.runtime.tools.skills import register_skill_tools

    h = auto
    add(h, "other")
    h.now += DAY
    if source_kind == "review":
        h.exit_code = 2
        source(h)
        h.handler = lambda *_: {"issues": []}
        h.tick()
        anchor = h.book.state()["watches"][0]["anchor"]
        proof, packet, *_ = evidence(h.book, anchor)

    def flag():
        if source_kind == "review":
            h.book.publish(anchor, proof, [{"step": packet["calls"][0]["id"], "hypothesis": NOTE}])
            assert h.flags()
        elif source_kind == "model":
            registry = ToolRegistry()
            register_skill_tools(registry, h.skills)
            result = asyncio.run(registry.execute("skill_manage", {"action": "flag", "name": NAME,
                                                                  "note": NOTE, "file_path": "references/a.md"}))
            assert not result["error"]
        else:
            assert not execute_skill_command(h.skills, ["flag", NAME, NOTE])[1]
        assert h.book.rows()[NAME]["flags"]

    if not during:
        flag()

    async def respond(_, body):
        if during:
            await asyncio.to_thread(flag)
        return {"actions": [decide("archive", "other")] + ([decide("keep", NAME)] if during else [])}

    h.handler = respond
    h.tick()
    assert "sending" not in h.book.state() and "items" in json.loads(h.sent[-1][1]), h.job.pause
    text = h.sent[-1][1]
    assert NOTE not in text and h.book.rows()[NAME]["flags"][0]["id"] not in text and (NAME in text) == during
    if during:
        assert h.book.state()["pause"] == "flagged"
        assert not h.visible() and not h.log().get("versions")
    else:
        assert h.log()["skipped"][NAME] == "flagged" and NAME not in h.log()["versions"]
        assert set(h.visible()) == {"other"}


def test_closed_attachment_flag_restores_eligibility(auto):
    h = auto
    identity = mark_problem(h.skills, NAME, NOTE, file_path="references/a.md")
    h.now += DAY
    h.tick()
    assert not h.sent and "flagged" in command(h)
    resolve_problem(h.skills, NAME, identity)
    h.tick()
    assert h.sent and NOTE not in h.sent[-1][1]


def test_bad_patch_aborts_four_but_only_freezes_the_invalid_version(auto):
    h = auto
    add(h, "first", "second", "third")
    h.now += DAY
    h.handler = lambda *_: {"actions": [decide("archive", "first"), decide("keep", NAME), decide("keep", "third"),
                                       decide("rewrite", "second", patches=[{"old_string": "wrong", "new_string": "x"}])]}
    h.tick()
    assert set(h.log()["versions"]) == {"second"}
    assert h.log()["versions"]["second"]["status"] == "failed" and not h.visible()
    h.tick()
    assert len(h.sent) == 1
    h.now += DAY
    h.handler = keep
    h.tick()
    assert set(json.loads(h.sent[-1][1])["items"]) == {NAME, "first", "third"}
    assert "second" not in h.sent[-1][1]
    h.learned.manage("patch", "second", old_string="totals", new_string="subtotals")
    h.now += DAY
    h.tick()
    assert "second" in json.loads(h.sent[-1][1])["items"]


@pytest.mark.parametrize("failure", ["truncated", "timeout", "omitted", "malformed"])
def test_split_once_solo_priority_then_no_loop(auto, failure):
    h = auto
    add(h, "another")
    h.now += DAY
    def fail(*_):
        if failure == "timeout":
            raise httpx.ReadTimeout("idle")
        if failure == "omitted":
            return {"actions": []}
        finish = "length" if failure == "truncated" else "stop"
        return httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": {"content": "{"}}]})
    h.handler = fail
    h.tick()
    assert {r["status"] for r in h.log()["versions"].values()} == {"solo"}
    if failure == "timeout":
        assert h.book.state()["usage"]["unknown"]
    h.tick()
    assert len(h.sent) == 1
    h.job = h.new()
    add(h, "long-guide", body="本地" * 3300)
    h.now += DAY
    h.tick()
    first, = json.loads(h.sent[1][1])["items"]
    assert first != "long-guide" and h.log()["versions"][first]["status"] == "failed"
    h.handler = keep
    h.now += DAY
    h.tick()
    other, = json.loads(h.sent[2][1])["items"]
    assert other != first and other != "long-guide"
    h.now += DAY
    h.tick()
    assert "long-guide" in json.loads(h.sent[3][1])["items"] and first not in h.sent[3][1]
    h.now += DAY
    h.tick()
    assert len(h.sent) == 4


@pytest.mark.parametrize("refusal", [429, 503, "connect"])
def test_retryable_refusal_does_not_freeze_or_split(auto, refusal):
    h = auto
    add(h, "guide")
    # Start at noon: the check an hour later must stay on the same local day.
    h.now = datetime.fromtimestamp(h.now + 2 * DAY).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
    def refuse(*_):
        if refusal == "connect":
            raise httpx.ConnectError("offline")
        return httpx.Response(refusal, json={})
    h.handler = refuse
    h.tick()
    assert h.book.state()["pause"] == "retry" and not h.log().get("versions")
    h.now += 3600
    h.tick()
    assert len(h.sent) == 1
    h.now += DAY
    h.handler = keep
    h.tick()
    assert len(h.sent) == 2 and h.sent[0][1] == h.sent[1][1]


@pytest.mark.parametrize("external", ["user", "dormant", "new"])
def test_dependency_from_outside_batch_blocks_archive(auto, external):
    h = auto
    add(h, "old-guide")
    dep = "[refer](skill://old-guide)"
    if external == "user":
        h.skills.create("depends", skill("depends", dep), category="user")
    elif external == "dormant":
        add(h, "depends", body=dep)
        change(h.skills, "dormant", "depends")
    def reply(*_):
        if external == "new":
            add(h, "depends", body=dep)
        return {"actions": [decide("keep", NAME), decide("archive", "old-guide")]}
    h.handler = reply
    h.now += DAY
    h.tick()
    assert "depends" not in h.sent[-1][1]
    assert "old-guide" not in h.visible() and not h.notices
    assert h.skills.view("old-guide")


def test_restore_pauses_first_merge_undo_detects_visibility_change(auto, monkeypatch):
    h = auto
    add(h, "ledger-a", "ledger-b")
    h.handler = lambda *_: {"actions": [decide("keep", NAME),
                                       decide("merge", "ledger-a", "ledger-b", content=skill("ledger-a"))]}
    h.now += DAY
    h.tick()
    rid = h.log()["last"]
    preview = confirm(h.skills, "restore", "ledger-b")
    original = LearnedSkills._json

    def interrupted(self, path, value):
        if path == visibility_path(h.skills.root, h.book.scope):
            raise OSError("fixture power loss")
        original(self, path, value)

    with monkeypatch.context() as patch:
        patch.setattr(LearnedSkills, "_json", interrupted)
        assert execute_skill_command(h.skills, preview)[1]
    assert "ledger-b" in h.paused() and "ledger-b" in h.visible()
    output = change(h.skills, "restore", "ledger-b")
    assert "/learn background resume ledger-b" in output and not h.visible()
    with pytest.raises(ValueError) as conflict:
        h.learned.undo(rid)
    assert all(s in str(conflict.value) for s in (
        "ledger-b (visibility)", "/learn history " + rid, "/skills show ledger-b", "/skills show ledger-a"))
    command(h, "resume", "ledger-b")
    assert not h.paused() and not h.visible()


def test_only_background_undo_pauses_and_named_revision_is_independent(auto):
    h = auto
    add(h, "second")
    h.now += DAY
    h.handler = lambda *_: {"actions": [decide("rewrite", n, content=skill(n, "Current version.")) for n in (NAME, "second")]}
    h.tick()
    rid = h.log()["last"]
    record = h.learned.manage("patch", "second", old_string="Current", new_string="Edited")
    with pytest.raises(ValueError, match="second .*files"):
        h.learned.undo(rid)
    h.learned.undo(record["run_id"])
    assert not h.paused()
    h.learned.undo(rid, NAME)
    assert set(h.paused()) == {NAME} and "Current" in h.skills.view("second")


@pytest.mark.parametrize("stage", ["before_index", "after_commit"])
def test_recover_interrupted_merge_as_one_unit_without_resend(auto, monkeypatch, stage):
    h = auto
    add(h, "target", "old")
    before = h.learned._state()
    content = h.learned._path("target").read_text()
    h.handler = lambda *_: {"actions": [decide("keep", NAME),
                                       decide("merge", "target", "old", content=skill("target", "Merged."))]}
    h.now += DAY
    real = LearnedSkills._json

    def crash(self, path, data):
        if ((stage == "before_index" and path.name == "index.json")
                or (stage == "after_commit" and path.parent.name == "runs")):
            raise OSError("simulated write interruption")
        real(self, path, data)

    with monkeypatch.context() as patch:
        patch.setattr(LearnedSkills, "_json", crash)
        h.tick()
    rid = h.book.state()["sending"]["id"]
    assert (h.learned.home / "journal.json").exists() and len(h.sent) == 1
    h.job = h.new()
    h.job.notify = h.notices.append
    h.tick()
    assert not (h.learned.home / "journal.json").exists() and "sending" not in h.book.state()
    record, = h.learned.history(rid)
    if stage == "after_commit":
        assert record["status"] == "applied" and set(h.visible()) == {"old"}
        assert "Merged" in h.skills.view("target") and len(h.learned._state()["skills"]["target"]["sources"]) == 2
        assert len(h.notices) == 1 and rid in h.notices[0]["message"]
    else:
        assert record["status"] == "interrupted" and not h.visible()
        assert h.learned._state() == before and h.learned._path("target").read_text() == content
        assert not h.notices
    h.now += DAY
    h.tick()
    assert len(h.sent) == 1


def test_crash_before_response_consumes_request_and_splits_on_restart(auto):
    h = auto
    add(h, "pair")
    h.now += DAY
    def crash(*_):
        raise RuntimeError("sender terminated")
    h.handler = crash
    h.tick()
    assert h.book.state()["sending"]["curation"]
    h.job = h.new()
    h.tick()
    assert h.job.pause == "outcome_unknown" and h.book.state()["usage"]["unknown"]
    assert {v["status"] for v in h.log()["versions"].values()} == {"solo"}
    h.handler = keep
    h.now += DAY
    h.tick()
    assert len(h.sent) == 2 and len(json.loads(h.sent[-1][1])["items"]) == 1


def test_before_send_new_flag_releases_reservation(auto, monkeypatch):
    from agent.runtime import skill_review_idle
    h = auto
    h.now += DAY
    real = skill_review_idle.send_bounded
    async def flag_before_headers(*args, **kwargs):
        mark_problem(h.skills, NAME, NOTE)
        await kwargs["trace"]("http11.send_request_headers.started", {})
        return await real(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(skill_review_idle, "send_bounded", flag_before_headers)
        h.tick()
    usage = h.book.state()["usage"]
    assert not h.sent and not usage["requests"] and not usage.get("curation") and "sending" not in h.book.state()
    assert h.job.pause == "flagged"


@pytest.mark.parametrize("constrained", ["output", "context", "characters"])
def test_oversized_item_cannot_be_truncated_or_hide_fitting_items(auto, constrained):
    h = auto
    entry = h.entries[0]
    profile = {"max_tokens": 9000} if constrained == "output" else {"context_limit": 11000}
    if constrained != "characters":
        h.entries[0] = replace(entry, profile=replace(entry.profile, **profile))
    add(h, "oversized", body="本" * (25000 if constrained == "characters" else 7000))
    h.now += DAY
    h.tick()
    assert "size_limit" in command(h) and len(h.sent) == 1
    assert set(json.loads(h.sent[0][1])["items"]) == {NAME} and "oversized" not in h.sent[0][1]


@pytest.mark.parametrize("fields", [
    {"name": "sprint-note"},
    {"name": "sprint-note", "action": "keep"},
    {"name": "sprint-note", "action": "rewrite", "content": skill("sprint-note", "Changed")},
    {"name": "sprint-note", "names": [NAME]},
    {"name": "elsewhere"},
    {"name": ["sprint-note"]},
    {"name": "sprint-note", "content": "do not use"},
    {"name": "sprint-note", "reason": ""},
    {"names": "sprint-note"},
    {},
])
def test_invalid_singleton_from_model_does_not_archive_or_repeat(auto, fields):
    h = auto
    change(h.skills, "dormant", NAME)
    add(h, "sprint-note")
    h.now += DAY
    h.handler = lambda *_: {"actions": [{"action": "archive", "reason": "one-off", **fields}]}
    h.tick()
    assert set(h.visible()) == {NAME} and h.skills.view("sprint-note")
    assert "sprint-note · failed · invalid_batch" in command(h)
    h.now += DAY
    h.tick()
    assert len(h.sent) == 1 and not h.notices


@pytest.mark.parametrize("limit", ["manual", None, 4096, 9000, 16384])
def test_inferred_connection_respects_explicit_output_limit(auto, monkeypatch, limit):
    h = auto
    entry = h.entries[1]
    profile = replace(entry.profile, context_limit=32768)
    endpoint = model_catalog.ProviderEndpoint(entry.provider_id, "GPT", profile, inferred=True)
    if limit == "manual":
        h.entries.remove(entry)
        monkeypatch.setattr(model_catalog, "provider_endpoints", lambda: [endpoint])
    else:
        item = {"id": entry.model_id, "supported_parameters": ["tools"]}
        if limit:
            item["max_completion_tokens"] = limit
        h.entries[1], = model_catalog.entries_from_items(endpoint, [item], source="cache", profiles={})
    command(h, "model", entry.key)
    allow(h)
    fixture = Path(__file__).parent / "fixtures/skill-curation/exhibit-transfer-check/SKILL.md"
    text = fixture.read_text(encoding="utf-8")
    name = "exhibit-transfer-check"
    h.learned.manage("create", name, content=text)
    h.now += DAY
    h.tick()
    if limit == 4096:
        assert not h.sent and h.log()["skipped"][name] == "size_limit"
        return
    model, raw, body = h.sent[0]
    assert model == entry.model_id
    items = json.loads(raw)["items"]
    if limit == 9000:
        assert set(items) == {NAME} and h.log()["skipped"][name] == "size_limit"
    else:
        assert items[name]["content"] == text
    assert body["max_completion_tokens"] == 8192 + sum(estimate_value_tokens(v["content"]) for v in items.values())
    assert body["max_completion_tokens"] <= (9000 if limit == 9000 else 16384)


def test_safe_assignments_reach_the_wire_and_the_file_unchanged(auto):
    from agent.channels.approvals import hide_credentials

    h = auto
    body = ("steps_per_epoch=(len(X_train) + 127) // 128   # round up\n"
            "cat report | LC_ALL=C sort | LC_ALL=C uniq -c\nPYTHONPATH=. pytest\nexport LANG=C.UTF-8")
    assert hide_credentials(body) != body
    add(h, "epoch-count", body=body)
    add(h, "with-secret", body=body + "\nCACHE_DIR=private-value python report.py")
    h.handler = lambda *_: {"actions": [
        decide("keep", NAME), decide("rewrite", "epoch-count", content=skill("epoch-count", "Check\n" + body))
    ]}
    h.now += DAY
    h.tick()
    packet = h.sent[0][1]
    assert "private-value" not in packet and "with-secret" not in packet
    assert json.loads(packet)["items"]["epoch-count"]["content"] == skill("epoch-count", body)
    assert h.log()["skipped"] == {"with-secret": "unsafe_content"}
    assert "Check\n" + body in h.skills.view("epoch-count")


@pytest.mark.parametrize("line", [
    "DB_PASS=private-value run", "export SERVICE_KEY=private-value", "PROXY=private-value",
    "LC_ALL=C PYTHONPATH=. DB_PASS=private-value run", "export LANG=C SERVICE_KEY=private-value",
    "OTHER=LC_ALL=C run", "PYTHONPATH=. | SERVICE_KEY=private-value run",
    "LC_ALL=C-private-value sort", "PYTHONPATH=./private-value pytest", "export LANG=C.UTF-8-private",
    "value=(read(private) + 127) // 128", "API_TOKEN=(len(rows) + 1) // 2",
    "pages=(len(rows) + 1) // 2\nBearer secret12345678", "LC_ALL=C sort | curl -u u:private-value https://x",
    "PYTHONPATH=. pytest fixture-key-value",
])
def test_unsafe_inputs_and_rewrites_still_blocked(auto, line):
    h = auto
    add(h, "sensitive", body=line)
    h.now += DAY
    h.handler = lambda *_: {"actions": [decide("rewrite", NAME, content=skill(NAME, line))]}
    before = h.skills.view(NAME)
    h.tick()
    assert "sensitive" not in h.sent[0][1]
    assert h.log()["skipped"] == {"sensitive": "unsafe_content"}
    assert h.log()["last"] == "unsafe_output"
    assert h.skills.view(NAME) == before and not h.notices


def test_only_changed_versions_trigger_review_and_catalog_is_read_only(auto, monkeypatch):
    from agent.runtime import skill_curation

    h = auto
    h.now += DAY
    h.tick()
    assert len(h.sent) == 1
    h.now += DAY
    with monkeypatch.context() as patch:
        patch.setattr(skill_curation, "health_report", lambda *_a, **_kw: pytest.fail("Unchanged library rescanned"))
        h.tick()
        assert not h.job.pause
    add(h, "new-report", "earlier", "later", "adjacent")
    h.now += DAY

    def extra(_, body):
        result = keep(_, body)
        packet = json.loads(body["messages"][-1]["content"])
        result["actions"].append(decide("archive", packet["catalog"][0]["name"]))
        return result

    h.handler = extra
    h.tick()
    packet = json.loads(h.sent[-1][1])
    assert len(packet["items"]) == 4 and len(packet["catalog"]) == 1
    assert not h.visible() and not h.notices and h.log()["last"] == "invalid_batch"


def test_restore_cannot_unarchive_if_pause_cannot_be_written(auto, monkeypatch):
    h = auto
    add(h, "old-note")
    h.handler = lambda *_: {"actions": [decide("archive", "old-note"), decide("keep", NAME)]}
    h.now += DAY
    h.tick()
    change(h.skills, "broken", "old-note")
    preview = confirm(h.skills, "restore", "old-note")
    original = LearnedSkills._json
    def fail_index(self, path, value):
        if path == self.home / "index.json":
            raise OSError("fixture index unavailable")
        original(self, path, value)
    with monkeypatch.context() as patch:
        patch.setattr(LearnedSkills, "_json", fail_index)
        assert execute_skill_command(h.skills, preview)[1]
    assert h.visible()["old-note"]["background"] and not h.paused()
    assert "/learn background resume old-note" in change(h.skills, "restore", "old-note")
    assert "old-note" in h.paused()
