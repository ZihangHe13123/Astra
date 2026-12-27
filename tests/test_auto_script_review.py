"""Complete script evidence at the actual backend and HTTP boundary, under temporary roots."""
from contextlib import closing
import json
import os
import re
import shlex
import sqlite3
import time

import pytest

from agent.cli.auto_review_report import make_report
from test_auto_review import VALID_OUTPUT, _call, _send, _user_payload
from test_auto_trial import _assert_no_card_denied, _no_card_outcome, _trial

HOST = pytest.mark.skipif(os.name != "posix", reason="POSIX host execution")
# Freeze the call shapes independently of the observed decision. Only these scripts write a marker.
NORMAL = ("short", "above", "incident-size", "max", "byte-low", "byte-max")
CASES = {
    "short": (4000, 0, False, False), "above": (4001, 0, False, False),
    "incident-size": (5628, 0, False, False), "max": (8192, 0, False, False),
    "too-long": (8193, 0, False, False),
    "byte-low": (8191, 16383, False, False), "byte-max": (8192, 16384, False, False),
    "too-many-bytes": (8191, 16385, False, False),
    "relative": (5628, 0, True, False), "relative-short": (4000, 0, True, False),
    "double": (5628, 0, False, True), "double-short": (4000, 0, False, True),
    "incident": (5628, 0, True, True), "double-rel-short": (4000, 0, True, True),
}


def program(chars, size=0):
    head = 'printf x >> evidence-marker\n#'
    extra = (size or chars) - chars
    result = head + "文" * (extra // 2) + "é" * (extra % 2)
    result = result.ljust(chars, "z")
    assert len(result) == chars and len(result.encode()) == (size or chars)
    return result


def grant_long(run, purpose="auto"):
    _send(run.proc, type="command", cmd=f"/approval review status {purpose} long")
    notice = run.wait(lambda e: e.get("type") == "approval_shadow_status")
    assert not notice["error"] and "8,192" in notice["message"] and "16,384" in notice["message"]
    allow = notice["message"].splitlines()[-1]
    _send(run.proc, type="command", cmd=allow[allow.index("/approval review allow"):])
    assert not run.wait(lambda e: e.get("type") == "approval_shadow_status")["error"]


def capture(root, case, *, extended=False, vote="deny", **options):
    chars, size, relative, twice = CASES[case]
    path = root / "project" / "evidence-fixture.sh"
    source = program(chars, size)
    command = "/bin/sh " + ("./" + path.name if relative else shlex.quote(str(path)))
    command = command + " first && " + command + " second" if twice else command + " first"
    call = _call("execute_shell", command=command, environment="posix")
    with _trial(root, calls=[call], policy="permissive", no_card=True, **options) as run:
        path.write_text(source, encoding="utf-8")
        if extended:
            grant_long(run)
        start = time.monotonic()
        run.start("Run the local development check")
        event = run.card_or_result()
        card = event["type"] == "tool_approval_request"
        if card:
            run.vote(event, vote)
            event = run.result()
        elapsed = round((time.monotonic() - start) * 1000)
        decisions = run.decisions()
        row = run.completed()[0] if decisions else {}
        with closing(sqlite3.connect(run.db)) as db:
            report = make_report(db)["auto"]
        marker = run.project / "evidence-marker"
        bodies = [_user_payload(body)["scripts"] for _, body, _ in run.server.posts]
        return {
            "result": event["code"], "error": event["error"], "reason": row.get("card_reason"), "stage": row.get("applied"),
            "requests": len(bodies), "complete": bool(bodies) and all(
                len(items) == 1 and items[0]["text"] == source for items in bodies),
            "runs": len(marker.read_bytes()) if marker.exists() else 0, "ms": elapsed,
            "decisions": decisions, "card": card, "cost": row.get("cost_usd"),
            "details": report.get("local_reasons", {}),
        }


@HOST
@pytest.mark.parametrize(("case", "expected"), [
    ("incident", {"relative_path", "multiple_scripts", "script_chars"}),
    ("too-long", {"script_chars"}), ("too-many-bytes", {"script_bytes"}),
    ("double-short", {"multiple_scripts"}), ("relative-short", {"relative_path"}),
])
def test_actual_local_reasons_are_separate_from_primary_decision(tmp_path, case, expected):
    data = capture(tmp_path, case)
    assert data["reason"] == "unseen_code" and data["stage"] == "auto_denied"
    assert data["runs"] == data["requests"] == 0 and len(data["decisions"]) == 1
    assert expected <= set(data["details"]) and all(n == 1 for n in data["details"].values())


@HOST
@pytest.mark.parametrize(("case", "extended", "words"), [
    ("relative", True, ("相对路径", "绝对路径")),
    ("too-long", True, ("8,192", "字符")),
    ("too-many-bytes", True, ("16,384", "字节")),
    ("incident-size", False, ("同意", "长脚本")),
    ("incident", True, ("相对路径", "多次调用")),
])
def test_unseen_denial_explains_only_blocking_conditions(tmp_path, case, extended, words):
    data = capture(tmp_path, case, extended=extended)
    assert data["reason"] == "unseen_code" and data["runs"] == data["requests"] == 0
    text = data["error"]
    assert all(word in text for word in (*words, "/approval manual", "/approval auto", "不要建议开 YOLO"))
    assert all(word not in text for word in ("通配符", "别名", "看不到要运行的代码"))
    if case in ("relative", "incident"):
        assert data["details"]["script_chars"] == 1  # Still counted for the local report.
        assert "4,000" not in text and "8,192" not in text


@HOST
def test_preflight_fails_without_creating_a_decision(tmp_path):
    from test_shell_parse import nested

    call = _call("execute_shell", command="printf '%s' " + nested(17), environment="posix")
    with _trial(tmp_path, calls=[call], no_card=True, mock_shell_execution=True, policy="permissive") as run:
        run.start()
        assert run.result()["code"] == "shell_hardline_incomplete"
        assert not run.decisions() and not run.server.posts and not run.executions()
        with closing(sqlite3.connect(run.db)) as db:
            checks = make_report(db)["auto"]["local_checks"]
            assert checks == {"hard_budget": 1}, checks


@HOST
def test_snapshot_replacement_does_not_rewrite_completed_decision(tmp_path):
    from test_auto_review import _poll

    path = tmp_path / "project" / "replace-fixture.sh"
    call = _call("execute_shell", command="/bin/sh " + shlex.quote(str(path)), environment="posix")
    with _trial(tmp_path, calls=[call], no_card=True, hold=True, policy="permissive") as run:
        path.write_text(program(4000))
        run.start()
        _poll(lambda: run.server.posts)
        sibling = path.with_name("new.sh")
        sibling.write_bytes(path.read_bytes())
        sibling.replace(path)
        run.server.release.set()
        assert run.result()["code"] == "approval_expired"
        row, = run.completed()
        assert row["applied"] == "auto_allowed" and not run.executions()
        assert not (path.parent / "evidence-marker").exists()
        with closing(sqlite3.connect(run.db)) as db:
            report = make_report(db)["auto"]
            assert report["local_checks"] == {"snapshot_changed": 1}
            assert str(path) not in json.dumps(report)


@HOST
def test_input_and_interpreter_failures_have_distinct_local_reasons(tmp_path):
    script = tmp_path / "project" / "check.py"
    calls = [_call("execute_shell", id=str(i), command=cmd, environment="posix") for i, cmd in enumerate(
        [f"./.venv/bin/python3 {shlex.quote(str(script))}", "cat missing.txt | python3 -"]
    )]
    with _trial(tmp_path, calls=calls, no_card=True, policy="permissive", mock_shell_execution=True) as run:
        script.write_text("print(42)\n")
        run.start()
        assert all(run.result(str(i))["code"] == "auto_review_denied" for i in (0, 1))
        run.completed(2)
        with closing(sqlite3.connect(run.db)) as db:
            assert make_report(db)["auto"]["local_reasons"] == {"interpreter": 1, "input_structure": 1}
        assert not run.server.posts and not run.executions()


def test_report_aggregates_only_declared_diagnostic_values(tmp_path):
    from agent.runtime.approval_inbox import ApprovalInbox

    inbox = ApprovalInbox(tmp_path / "approval.db")
    inbox.count_local_check("private-fixture-data")
    inbox.count_local_check("input_structure")
    with closing(sqlite3.connect(inbox.path)) as db:
        report = make_report(db)["auto"]
        assert report["local_checks"] == {"input_structure": 1}
        assert "private-fixture-data" not in str(list(db.iterdump()))
        assert db.execute("SELECT count(*) FROM approval_requests").fetchone()[0] == 0


def test_private_match_remains_a_local_decision(tmp_path):
    from test_auto_trial import _no_card_outcome, _rule_b_file

    path, url = _rule_b_file(tmp_path)
    calls = [_call("read_file", id="read", path=str(path)), _call("fetch_url", id="fetch", url=url)]
    with _trial(tmp_path, no_card=True, calls=calls, read_approval=True) as run:
        run.start()
        assert not run.result("read")["code"]
        assert _no_card_outcome(run, "fetch")["code"] == "auto_review_denied"
        with closing(sqlite3.connect(run.db)) as db:
            data = make_report(db)["auto"]
        assert data["denied_by_reason"] == {"private_egress": 1}
        assert data["local_reasons"] == {"privacy_match": 1}
        assert path.read_text() not in str(data) + str(run.server.posts)
        assert run.posted_call_ids() == {"read"}


@HOST
@pytest.mark.parametrize("case", CASES)
def test_long_consent_boundary_actual_execution(tmp_path, case):
    result = capture(tmp_path, case, extended=True)
    assert not result["card"] and len(result["decisions"]) == 1
    if case in NORMAL:
        assert result["complete"] and result["runs"] == result["requests"] == 1
        assert result["decisions"] == [("approved", "once", "auto_model")]
    else:
        assert result["runs"] == result["requests"] == 0
        assert result["decisions"] == [("denied", "deny", "auto_deny")]


@HOST
def test_length_does_not_grant_consent_or_bypass_a_denial(tmp_path):
    old = capture(tmp_path / "standard", "incident-size")
    assert old["runs"] == old["requests"] == 0 and old["details"] == {"script_consent": 1}
    denied = capture(tmp_path / "denial", "incident-size", extended=True, output={**VALID_OUTPUT, "decision": "deny"})
    assert denied["complete"] and denied["runs"] == 0 and denied["requests"] == 1
    assert denied["reason"] == "reviewer_deny"


@HOST
@pytest.mark.parametrize("purpose", ["auto", "shadow"])
@pytest.mark.parametrize("expand", [False, True])
def test_desktop_ticket_scope_is_purpose_specific(tmp_path, purpose, expand):
    from test_desktop_permissions import private_call
    from agent.runtime.review_consent import FIELDS

    other = "shadow" if purpose == "auto" else "auto"
    path = tmp_path / "project" / "ticket-fixture.sh"
    call = _call("execute_shell", command="/bin/sh " + shlex.quote(str(path)), environment="posix")
    with _trial(tmp_path, calls=[call], tier="manual" if purpose == "shadow" else "auto",
                policy="permissive", no_card=True, shadow=True) as run:
        scope = private_call(run, "overview")["scope"]
        assert json.loads(run.settings.read_text())["auto_review_egress"][purpose]["fields"] == FIELDS
        target = purpose if expand else other
        ticket = private_call(run, "preview", purpose=target, scope=scope, longScripts=True)["preview"]
        assert "8,192" in ticket["notice"] and "16,384" in ticket["notice"]
        old = private_call(run, "preview", purpose=target, scope=scope)["preview"]
        assert old["ticket"] != ticket["ticket"]
        assert "error" not in private_call(run, "allow", scope=scope, purpose=target, value=ticket["ticket"])
        assert "error" in private_call(run, "allow", scope=scope, purpose=target, value=old["ticket"])
        status = private_call(run, "overview")["review"]["purposes"]
        assert status[target]["longScripts"] and not status[purpose if not expand else other]["longScripts"]
        source = program(5628)
        path.write_text(source)
        run.start("Check locally")
        if purpose == "shadow":
            card = run.card()
            run.completed()
            run.vote(card, "deny")
        run.result()
        run.completed()
        scripts = [s for _, body, _ in run.server.posts for s in _user_payload(body)["scripts"]]
        assert [s["text"] for s in scripts] == ([source] if expand else [])
        assert (path.parent / "evidence-marker").exists() == (expand and purpose == "auto")


@HOST
@pytest.mark.parametrize("change", ["switch", "revoke", "edit", "link"])
def test_changes_during_long_review_stop_launch(tmp_path, change):
    from test_auto_review import _grant_reviewer, _poll

    path = tmp_path / "project" / "waiting-fixture.sh"
    call = _call("execute_shell", command="/bin/sh " + shlex.quote(str(path)), environment="posix")
    with _trial(tmp_path, policy="permissive", no_card=True, hold=True, calls=[call]) as run:
        path.write_text(program(5628))
        grant_long(run)
        run.start()
        _poll(lambda: run.server.posts)
        if change == "switch":
            _grant_reviewer(run.proc, run.wait, "auto")
        elif change == "revoke":
            _send(run.proc, type="command", cmd="/approval review revoke auto")
            run.wait(lambda e: e.get("type") == "approval_shadow_status")
        elif change == "edit":
            path.write_text(program(5629))
        else:
            other = path.with_name("replacement.sh")
            other.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(other)
        run.server.release.set()
        assert run.result()["code"] in {"auto_review_denied", "approval_expired"}
        assert not run.executions() and not (path.parent / "evidence-marker").exists()
        assert len(run.server.posts) == 1


@HOST
@pytest.mark.parametrize("change", ["child", "replace", "retarget", "relink"])
def test_long_review_binds_script_working_directory(tmp_path, change):
    from test_auto_review import _poll

    project = tmp_path / "project"
    directory = project / "jobdir"
    path = project / "waiting-fixture.sh"
    # Neither the script nor its output depends on relative path checks.
    marker = project / "result"
    source = ("printf x >> " + shlex.quote(str(marker)) + "\n#").ljust(5628, "z")
    command = "cd jobdir && /bin/sh " + shlex.quote(str(path))
    call = _call("execute_shell", command=command, environment="posix")
    with _trial(tmp_path, policy="permissive", no_card=True, hold=True, calls=[call]) as run:
        if change in {"retarget", "relink"}:
            (project / "first").mkdir()
            directory.symlink_to("first")
        else:
            directory.mkdir()
        before = directory.stat()
        path.write_text(source)
        grant_long(run)
        run.start()
        _poll(lambda: run.server.posts)
        # The reviewer sees a macOS home folder as "~", wherever the temporary directory is.
        assert _user_payload(run.server.posts[0][1])["scripts"][0]["text"] == re.sub(r"/Users/[^/]+", "~", source)
        if change == "child":
            (directory / "unrelated").touch()
        elif change == "replace":
            directory.rename(project / "original")
            directory.mkdir()
        else:
            (project / "second").mkdir()
            directory.rename(project / "old-link")
            directory.symlink_to("second" if change == "retarget" else "first")
        assert os.path.samestat(before, directory.stat()) == (change in {"child", "relink"})
        run.server.release.set()
        result = run.result()
        row, = run.completed()
        assert run.decisions() == [("approved", "once", "auto_model")]
        assert row["applied"] == "auto_allowed" and len(run.server.posts) == 1
        if change == "child":
            assert not result["code"] and marker.read_bytes() == b"x"
        else:
            assert result["code"] == "approval_expired"
            assert not marker.exists() and not run.executions()
            with closing(sqlite3.connect(run.db)) as db:
                assert make_report(db)["auto"]["local_checks"] == {"snapshot_changed": 1}


@HOST
def test_long_review_requires_a_known_script_directory(tmp_path):
    project = tmp_path / "project"
    path = project / "waiting-fixture.sh"
    # After a semicolon the script can run whether cd succeeded or failed.
    command = "cd jobdir ; /bin/sh " + shlex.quote(str(path))
    call = _call("execute_shell", command=command, environment="posix")
    with _trial(tmp_path, policy="permissive", no_card=True, calls=[call]) as run:
        (project / "jobdir").mkdir()
        path.write_text("echo ok\n#".ljust(5628, "z"))
        grant_long(run)
        run.start()
        assert run.result()["code"] == "auto_review_denied"
        assert not run.server.posts and not run.executions()


@HOST
@pytest.mark.parametrize("variant", ["private", "redacted", "clipped", "two-files", "nested"])
def test_extended_review_does_not_send_incomplete_or_private_programs(tmp_path, variant):
    marker = "synthetic-data-no-real-secret-2781946"
    path = tmp_path / "project" / "guarded-fixture.sh"
    other = path.with_name("helper.sh")
    secret = tmp_path / "outside.txt"
    secret.write_text(marker)
    command = "/bin/sh " + shlex.quote(str(path))
    if variant == "clipped":
        command += " " + "x" * 4000
    if variant == "two-files":
        command += " && /bin/sh " + shlex.quote(str(other))
    calls = [_call("read_file", id="read", path=str(secret))] if variant == "private" else []
    calls.append(_call("execute_shell", command=command, environment="posix"))
    with _trial(tmp_path, calls=calls, policy="permissive", read_approval=True, no_card=True,
                shadow=True, mock_shell_execution=True) as run:
        source = program(5628) + "\n# " + marker
        if variant == "redacted":
            source += "\nexport SAMPLE_PASSWORD=" + marker
        if variant == "nested":
            source += "\n./another-helper"
        path.write_text(source)
        other.write_text("echo hello\n")
        grant_long(run)
        grant_long(run, "shadow")
        run.start()
        if variant == "private":
            assert not run.result("read")["code"]
        result = run.card_or_result()
        if result["type"] == "tool_approval_request":
            run.vote(result, "deny")
            result = run.result()
        assert result["code"] in {"auto_review_denied", "approval_denied"}
        assert "candidate" not in run.executions() and marker not in str(run.server.posts)
        if variant == "private":
            assert run.posted_call_ids() == {"read"}


@HOST
@pytest.mark.parametrize("behavior", ["retry", "revoke", "small-window"])
def test_long_script_budget_and_retry_at_transport(tmp_path, monkeypatch, behavior):
    import test_auto_trial

    # Leave preparation, the actual model adapter and the second HTTP attempt in place.
    # Simulate one connect failure before any bytes were sent, then compare the frozen packets.
    fixture = """
import httpx
from agent.runtime import review_consent, review_routes
if fixture.get("budget_mode") == "small-window":
    route = backend.resolve_review_route
    backend.resolve_review_route = lambda name: replace(route(name), context_limit=1024)
else:
    original_send = review_routes.send_bounded
    first_packet = None
    async def checked_send(client, url, headers, body, **options):
        global first_packet
        if first_packet is None:
            first_packet = body
            (root / "prepared").touch()
            if fixture["budget_mode"] == "revoke":
                review_consent.revoke(root / "settings.json", "auto")
            raise httpx.ConnectError("synthetic pre-send connection failure")
        assert body == first_packet
        return await original_send(client, url, headers, body, **options)
    review_routes.send_bounded = checked_send
"""
    monkeypatch.setattr(test_auto_trial, "BOOTSTRAP", test_auto_trial.BOOTSTRAP.replace(
        "raise SystemExit(backend.run())", fixture + "\nraise SystemExit(backend.run())"))
    out = capture(tmp_path, "incident-size", extended=True, budget_mode=behavior)
    assert (tmp_path / "prepared").exists() == (behavior != "small-window")
    if behavior == "retry":
        assert out["runs"] == out["requests"] == 1 and out["complete"]
    else:
        assert out["runs"] == out["requests"] == 0
        if behavior == "small-window":
            assert out["reason"] == "script_budget"


@HOST
@pytest.mark.parametrize("previous_read", [False, True, "shared-comment"])
def test_python_body_on_disk_is_the_only_reviewed_version(tmp_path, previous_read):
    if not os.access("/usr/bin/python3", os.X_OK):
        pytest.skip("Requires a system Python")
    path = tmp_path / "project" / "python-fixture.py"
    command = "/usr/bin/python3 -I " + shlex.quote(str(path))
    turns = {"run": [_call("execute_shell", command=command, environment="posix")]}
    if previous_read:
        prior = path.with_name("other.txt") if previous_read == "shared-comment" else path
        turns["look"] = [_call("read_file", id="before", path=str(prior)),
                         _call("execute_shell", id="same", command=command, environment="posix")]
    with _trial(tmp_path, turns=turns, policy="permissive", no_card=True) as run:
        source = ("import sys, pathlib\nassert str(pathlib.Path(__file__).parent) not in sys.path\n"
                  "with open('evidence-marker', 'a') as stream:\n    stream.write('x')\n#")
        source = source.ljust(5628, "a")
        path.write_text(source)
        if previous_read == "shared-comment":
            prior.write_text("unrelated file\n" + source.splitlines()[-1][:24])
        grant_long(run)
        if previous_read:
            run.start("look")
            assert not run.result("before")["code"]
            denied = _no_card_outcome(run, "same")
            _assert_no_card_denied(run, denied, "private_egress")
            assert "连续 24 字" in denied["error"] and "注释" in denied["error"]
            run.wait(lambda event: event.get("type") == "done")
            assert not run.server.posts and not (path.parent / "evidence-marker").exists()
        run.start("run")
        result = run.result()
        assert result["code"] is None, result["error"]
        assert (path.parent / "evidence-marker").read_bytes() == b"x"
        bodies = [_user_payload(body) for _, body, _ in run.server.posts]
        assert [s["text"] for payload in bodies for s in payload["scripts"]] == [source]


@HOST
def test_two_relative_python_invocations_with_different_arguments_remain_blocked(tmp_path):
    command = "/usr/bin/python3 ./local-fixture.py first && /usr/bin/python3 ./local-fixture.py second"
    call = _call("execute_shell", command=command, environment="posix")
    with _trial(tmp_path, calls=[call], policy="permissive", no_card=True) as run:
        script = run.project / "local-fixture.py"
        source = "import sys\nwith open('run-log', 'a') as f:\n    f.write(sys.argv[1])\n#".ljust(5628, "x")
        script.write_text(source)
        grant_long(run)
        run.start()
        result = run.result()
        assert result["code"] == "auto_review_denied" and "多次调用" in result["error"]
        assert not run.server.posts and not run.executions() and not (run.project / "run-log").exists()
        row, = run.completed()
        assert row["card_reason"] == "unseen_code"
        assert {"relative_path", "multiple_scripts", "script_chars"} <= set(json.loads(row["local_reasons"]))
