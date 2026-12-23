"""Exercise real file tools and the approval inbox against a local reviewer."""

import json

import pytest

from agent.runtime import review_consent
from test_auto_review import VALID_OUTPUT, _call, _grant_reviewer, _poll, _send
from test_auto_trial import _trial


def test_read_grants_are_exact_and_expire_with_the_task(tmp_path):
    folder = tmp_path / "outside"
    child = folder / "child"
    child.mkdir(parents=True)
    path = str(folder / "notes.txt")
    (folder / "notes.txt").write_text("first\nsecond\n")
    (child / "more.txt").write_text("first")
    calls = [
        _call("read_file", id="first", path=path, limit=1),
        _call("read_file", id="page", path=path, offset=1, limit=2),
        _call("stat_file", id="stat", path=path),
        _call("stat_file", id="preview", path=path, preview_lines=1),
        _call("search_files", id="files", path=str(folder), pattern="*.txt"),
        _call("search_files", id="list", path=str(folder), pattern="*.txt"),
        _call("search_files", id="more", path=str(folder), pattern="*"),
        _call("search_text", id="text", path=str(folder), pattern="first", glob="*.txt"),
        _call("search_text", id="another", path=str(folder), pattern="second", max_results=1, glob="*.txt"),
        _call("search_text", id="wider", path=str(folder), pattern="first"),
        _call("search_text", id="child", path=str(child), pattern="first", glob="*.txt"),
        _call("read_file", id="other", path=str(child / "more.txt")),
    ]
    turns = {"inspect": calls, "continue": [_call("read_file", id="new", path=path)]}
    with _trial(tmp_path, turns=turns, no_card=True) as run:
        run.start("inspect")
        results = {call["id"]: run.result(call["id"]) for call in calls}
        assert all(not result["error"] for result in results.values())
        run.wait(lambda e: e.get("type") == "done")
        run.start("continue")
        assert not run.result("new")["error"]
        assert run.posted_call_ids() == {"first", "stat", "files", "more", "text", "wider", "child", "other", "new"}
        assert len(run.decisions()) == len(run.server.posts)
        assert not run.card_ids()
        for name, result in results.items():
            assert result["approval_sources"] == (["auto_model"] if name in run.posted_call_ids() else ["task_grant"])


def test_sensitive_and_risk_tagged_reads_do_not_seed_grants(tmp_path):
    (tmp_path / ".astra").mkdir()
    paths = [tmp_path / ".env", tmp_path / ".astra" / "notes", tmp_path / "AGENTS.md"]
    calls = []
    for i, path in enumerate(paths):
        path.write_text("fixture")
        calls.extend(_call("read_file", id=f"{i}-{j}", path=str(path)) for j in range(2))
    calls.extend(_call("search_text", id=f"ignored-{j}", pattern="example", path=str(paths[0].parent),
                       include_ignored=True, glob="*.txt") for j in range(2))
    with _trial(tmp_path, calls=calls, no_card=True) as run:
        run.start()
        for call in calls:
            assert not run.result(call["id"])["error"]
        assert run.posted_call_ids() == set(run.executions())

    ordinary = tmp_path / "other.txt"
    ordinary.write_text("ordinary")
    calls = [_call("read_file", id=str(i), path=str(ordinary)) for i in range(2)]
    output = {**VALID_OUTPUT, "quote": "read this", "risk_tags": ["remote"]}
    with _trial(tmp_path / "tagged", calls=calls, output=output, no_card=True) as run:
        run.start("read this")
        assert not run.result("0")["error"] and not run.result("1")["error"]
        assert run.posted_call_ids() == {"0", "1"}


def test_task_reads_do_not_cross_delegate_workspaces(tmp_path):
    (tmp_path / "delegate-work").mkdir()
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "example.txt").write_text("fixture")
    calls = [{**_call("search_text", id=key, path=str(folder), pattern="fixture"), "delegated": delegated}
             for key, delegated in (("parent", False), ("worker", True), ("worker2", True), ("parent2", False))]
    with _trial(tmp_path, calls=calls) as run:
        run.start()
        for call in calls:
            assert not run.result(call["id"])["error"]
        assert run.posted_call_ids() == {"parent", "worker"}
        assert [e["approval_sources"] for e in run.seen if e.get("type") == "trial_result"] == [
            ["auto_model"], ["auto_model"], ["task_grant"], ["task_grant"],
        ]


def test_read_grant_never_covers_write(tmp_path):
    path = tmp_path / "outside.txt"
    path.write_text("fixture")
    calls = [_call("read_file", id="read", path=str(path)),
             _call(id="pause", draft={"text": "fixture", "to": "test@example.test"}),
             _call("write_file", id="write", path=str(path), content="change", overwrite=True)]
    with _trial(tmp_path, calls=calls, no_card=True) as run:
        run.start()
        assert not run.result("read")["error"]
        card = run.card("pause")
        run.server.review_output = {**VALID_OUTPUT, "decision": "deny"}
        run.vote(card, "deny")
        assert run.result("pause")["error"]
        assert run.result("write")["code"] == "auto_review_denied"
        assert run.posted_call_ids() == {"read", "write"} and path.read_text() == "fixture"


@pytest.mark.parametrize("tool", ["read_file", "search_text"])
def test_read_target_replaced_while_waiting_for_model(tmp_path, tool):
    path = tmp_path / "input"
    if tool == "read_file":
        path.write_text("first")
        call = _call(tool, path=str(path))
    else:
        path.mkdir()
        call = _call(tool, path=str(path), pattern="fixture")
    with _trial(tmp_path, calls=[call], hold=True, no_card=True) as run:
        run.start()
        _poll(lambda: run.server.posts)
        path.rename(tmp_path / "previous")
        if tool == "read_file":
            path.write_text("second")
        else:
            path.mkdir()
        run.server.release.set()
        assert run.result()["code"] == "approval_expired"
        assert not run.executions()


@pytest.mark.parametrize("change", ["content", "replacement", "consent", "policy", "tier", "deny", "steering"])
def test_task_read_rechecks_authority_and_protects_new_output(tmp_path, change):
    marker = "updated-text-fixture-417b75dc403ed986"
    path = tmp_path / "input.txt"
    path.write_text("initial content\n")
    calls = [_call("read_file", id="read", path=str(path), limit=1),
             _call(id="pause", draft={"text": "fixture", "to": "test@example.test"}),
             _call("read_file", id="again", path=str(path), offset=1)]
    if change == "content":
        calls.append(_call("fetch_url", id="send", url="http://127.0.0.1:9/" + marker))
    with _trial(tmp_path, calls=calls, no_card=True) as run:
        run.start()
        assert not run.result("read")["error"]
        card = run.card("pause")
        if change == "replacement":
            other = tmp_path / "replacement.txt"
            other.write_text("updated\n" + marker)
            other.replace(path)
        else:
            path.write_text("updated\n" + marker)
        if change == "consent":
            review_consent.revoke(run.settings, "auto")
            _grant_reviewer(run.proc, run.wait, "auto")
        if change == "tier":
            assert run.command("/approval manual")["tier"] == "manual"
            assert run.command("/approval auto")["tier"] == "auto"
        if change == "steering":
            run.server.review_output = {**VALID_OUTPUT, "decision": "deny"}
            _send(run.proc, type="message", text="Stop reading this external file")
            run.wait(lambda event: event.get("type") == "steering")
        if change in {"deny", "policy"}:
            settings = json.loads(run.settings.read_text())
            if change == "deny":
                settings["approval_deny_rules"] = [{"id": "block", "kind": "path_prefix", "pattern": str(path)}]
            else:
                settings["auto_no_card"] = False
            run.settings.write_text(json.dumps(settings))
        run.vote(card, "deny")
        assert run.result("pause")["error"]
        result = run.result("again")
        if change in {"deny", "steering"}:
            assert result["error"] and run.executions() == ["read"]
        else:
            assert not result["error"]
        if change == "content":
            assert run.result("send")["code"] == "auto_review_denied"
            assert [row["card_reason"] for row in run.completed(3) if row["tool"] == "fetch_url"] == ["private_egress"]
        expected = {"read"} if change in {"content", "deny"} else {"read", "again"}
        assert run.posted_call_ids() == expected
