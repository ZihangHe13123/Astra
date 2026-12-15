"""Exercise Auto's backend protocol with a local reviewer and real Native launches."""

import json
import shlex
import sys

import pytest

from test_auto_review import _call, _poll, _send, _user_payload
from test_auto_trial import _trial

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration")


def native(run):
    _send(run.proc, type="command", cmd="/sandbox native")
    _poll(lambda: json.loads(run.settings.read_text()).get("sandbox_mode") == "native")


@pytest.mark.parametrize("mode,named", [("read", False), ("read", True), ("write", True)])
def test_auto_reviews_one_directory_per_call_without_remembering_it(tmp_path, mode, named):
    directory = tmp_path.resolve() / "outside"
    directory.mkdir()
    (directory / "input").write_text("fixture")
    calls = [_call("execute_shell", id=key, command="cat " + shlex.quote(str(directory / "input")),
                   directory_access={"path": str(directory), "mode": mode}, foreground_yield_ms=0)
             for key in ("first", "second")]
    with _trial(tmp_path, policy="permissive", calls=calls, no_card=True) as run:
        native(run)
        run.start(f"检查目录 {directory} 的输入" if named else "对比公开库和开发库的输入")
        for key in ("first", "second"):
            outcome = run.card_or_result(key)
            assert outcome["type"] == "trial_result" and not outcome["error"], outcome
        assert run.posted_call_ids() == {"first", "second"}
        assert [row[1:] for row in run.decisions()] == [("once", "auto_model")] * 2
        for _, body, _ in run.server.posts:
            facts = _user_payload(body)["host_facts"]
            assert facts["native_directory"] == ("read-only tree" if mode == "read" else "read-write tree")


@pytest.mark.parametrize("no_card", [True, False])
def test_auto_still_requires_the_exact_directory_for_write(tmp_path, no_card):
    directory = tmp_path.resolve() / "outside"
    directory.mkdir()
    call = _call("execute_shell", command="pwd", directory_access={"path": str(directory), "mode": "write"})
    with _trial(tmp_path, policy="permissive", calls=[call], no_card=no_card) as run:
        native(run)
        run.start(f"写入目录 {directory / 'nested'}")
        event = run.card_or_result()
        if no_card:
            assert event["code"] == "auto_review_denied" and "读写" in event["error"]
        else:
            assert event["kind"] == "native_directory"
            run.vote(event, "deny")
            assert run.result()["error"]
        row, = run.completed()
        assert row["skip_reason"] == row["card_reason"] == "directory_not_named"
        assert not run.server.posts and not run.executions()


@pytest.mark.parametrize("tool,key", [("execute_shell", "command"), ("execute_python", "code")])
def test_native_read_fallback_discloses_whole_program_and_grants_once(tmp_path, tool, key):
    directory = tmp_path.resolve() / "outside"
    directory.mkdir()
    source = "# " + "x" * 310 + "\n" + ("pwd" if key == "command" else "print(123)")
    calls = [_call(tool, id=name, **{key: source}, foreground_yield_ms=0,
                   directory_access={"path": str(directory), "mode": "read"}) for name in ("first", "again")]
    with _trial(tmp_path, policy="permissive", calls=calls, no_card=True, output={}) as run:
        native(run)
        run.start("检查另一个项目的输入")
        for name, choice in (("first", "once"), ("again", "deny")):
            card = run.card_or_result(name)
            assert card["kind"] == "native_directory" and card["choices"] == ["once", "deny"]
            assert source in card["guard_summary"] and card["arguments"][key] == source
            assert str(directory) in card["guard_summary"]
            run.vote(card, choice)
            assert bool(run.result(name)["error"]) == (choice == "deny")
        assert run.executions() == ["first"]


def test_auto_does_not_take_a_git_host_card(tmp_path):
    with _trial(tmp_path, policy="permissive", no_card=True,
                calls=[_call("git_add", files="tracked.txt")]) as run:
        native(run)
        run.start("将 tracked.txt 暂存到 Git")
        card = run.card_or_result()
        assert card["type"] == "tool_approval_request" and card["kind"] == "native_host_once", card
        assert card["choices"] == ["once", "deny"]
        run.vote(card, "deny")
        assert run.result()["error"]
        assert not run.server.posts and not run.executions()


@pytest.mark.parametrize("via_link", [False, True])
def test_saved_grant_and_revoke_in_the_desktop_backend(tmp_path, via_link):
    directory = tmp_path.resolve() / "external data"
    directory.mkdir()
    target = directory
    if via_link:
        target = directory.with_name("data link")
        target.symlink_to(directory, target_is_directory=True)
    (directory / "input").write_text("local input")
    args = {"command": "cat " + shlex.quote(str(directory / "input")),
            "directory_access": {"path": str(directory), "mode": "read"}, "foreground_yield_ms": 0}
    turns = {key: [_call("execute_shell", id=key, **args)] for key in ("allowed", "revoked")}
    with _trial(tmp_path, tier="manual", policy="permissive", turns=turns, consent=False) as run:
        def command(text):
            _send(run.proc, type="command", cmd=text)
            result = run.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            assert not result.get("error"), result
            run.wait(lambda e: e.get("type") == "done")
            return result["output"]

        command("/sandbox native")
        command(f'/sandbox allow read "{directory}"')
        assert str(directory) in command("/sandbox grants")
        run.start("allowed")
        outcome = run.card_or_result("allowed")
        assert outcome["type"] == "trial_result" and not outcome["error"], outcome
        run.wait(lambda e: e.get("type") == "done")
        assert str(directory) in command(f'/sandbox revoke "{target}"')
        assert str(directory) not in command("/sandbox grants")
        run.start("revoked")
        card = run.card_or_result("revoked")
        assert card["kind"] == "native_directory" and card["target"] == str(directory)
        assert "session" in card["choices"] and "always" not in card["choices"]
        run.vote(card, "deny")
        assert run.result("revoked")["error"]
        assert run.executions() == ["allowed"]
