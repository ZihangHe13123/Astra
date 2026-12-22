"""Check actual review payloads, including consent, script identity and local privacy gates."""

import json
import os
import shlex

import pytest

from agent.channels.approvals import hide_credentials
from agent.runtime.auto_authorization import read_failure_card
from agent.runtime.auto_review import build_input, redact
from test_auto_review import _call, _user_payload
from test_auto_script_review import grant_long
from test_auto_trial import _no_card_outcome, _trial

SYSTEM_PYTHON = pytest.mark.skipif(
    os.name != "posix" or not os.access("/usr/bin/python3", os.X_OK), reason="requires a system Python",
)

SOURCE = """# /Users/fixture-user/work
LIMIT = 50
rows = []
total = 0
for number in range(LIMIT):
    total += number
    rows.append(dict(
        check=True,
        text=True,
        capture_output=True,
    ))
assert len(rows) == LIMIT and total == 1225
"""
PROJECTED = SOURCE.replace("/Users/fixture-user", "~")


def snapshot(tmp_path, tool, **args):
    return build_input(
        {"tool_name": tool, "call_id": "candidate", "risk": "write" if tool == "write_file" else "execute"},
        None, arguments=args, state_dir=tmp_path / "state", latest_user_message="rows = []",
    )


@SYSTEM_PYTHON
@pytest.mark.parametrize("long_script,extended,shebang", [
    (False, False, False), (True, False, False), (True, True, False), (True, True, True),
])
def test_python_file_at_review_transport(tmp_path, long_script, extended, shebang):
    source = SOURCE + ("# An ordinary table row.\n" * 220 if long_script else "")
    if shebang:
        source = "#!/usr/bin/python3 -I\n" + source
    path = tmp_path / "project" / "fixture.data"
    command = ("" if shebang else "/usr/bin/python3 -I ") + shlex.quote(str(path))
    call = _call("execute_shell", command=command, environment="posix")
    with _trial(tmp_path, calls=[call], policy="permissive", no_card=True) as run:
        path.write_text(source)
        if shebang:
            path.chmod(0o700)
        if extended:
            grant_long(run)
        run.start("Check the synthetic table.")
        result = run.card_or_result()
        assert result["type"] == "trial_result"
        row, = run.completed()
        reasons = json.loads(row["local_reasons"])
        if long_script and not extended:
            assert reasons == ["script_consent"] and row["card_reason"] == "unseen_code"
            assert not run.server.posts and not run.executions()
            return
        assert "redaction" not in reasons
        body, = [_user_payload(body) for _, body, _ in run.server.posts]
        script, = body["scripts"]
        assert script["text"] == source.replace("/Users/fixture-user", "~")
        assert not result["code"] and result["exit_code"] == 0 and run.executions() == ["candidate"]


def test_execute_python_transport_preserves_assignments(tmp_path):
    with _trial(tmp_path, calls=[_call("execute_python", code=SOURCE)], no_card=True) as run:
        run.start("Check the synthetic table.")
        result = run.card_or_result()
        assert result["type"] == "trial_result" and not result["code"]
        bodies = [_user_payload(body) for _, body, _ in run.server.posts]
        assert bodies and all(item["arguments"]["code"] == PROJECTED for item in bodies)
        assert run.executions() == ["candidate"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX script inspection")
@pytest.mark.parametrize("interpreter,header", [
    ("/usr/bin/python3", ""), ("", "#!/usr/bin/python3\n"), ("", "#!/usr/bin/env python3\n"),
])
def test_python_classification_in_standalone_review(tmp_path, interpreter, header):
    path = tmp_path / "compute-rows"
    path.write_text(header + SOURCE)
    path.chmod(0o700)
    command = (interpreter + " " + shlex.quote(str(path))).strip()
    result = snapshot(tmp_path, "execute_shell", command=command, environment="posix")
    script, = result.payload["scripts"]
    assert script["text"] == header + PROJECTED
    assert "[]" not in result.payload["latest_user_message"]


def test_only_top_level_execute_python_code_gets_python_rules(tmp_path):
    row = "count=0"
    result = snapshot(tmp_path, "execute_python", code=row, note=row, nested={"code": row}, path=row)
    args = result.payload["arguments"]
    assert args["code"] == row
    assert all(row not in args[name] for name in ("note", "path", "nested"))
    assert row not in snapshot(tmp_path, "another_tool", code=row).payload["arguments"]["code"]
    assert "[]" not in result.payload["latest_user_message"]


@pytest.mark.parametrize("line,hidden", [
    ('api_key = "fixture-api-literal"', "fixture-api-literal"),
    ('password = "fixture-password-literal"', "fixture-password-literal"),
    ('os.environ["MODE"] = "fixture-environment"', "fixture-environment"),
    ('header = "Bearer FixtureBearer12345"', "FixtureBearer12345"),
    ('header = "Basic QUJDREVGR0hJSg=="', "QUJDREVGR0hJSg=="),
    ('url = "https://sample:fixture-pass@example.invalid/"', "fixture-pass"),
    ('value = "sk-ABCDE0123456789abcdefgh"', "0123456789abcdefgh"),
    ('value = """-----BEGIN PRIVATE KEY-----\nfixture-private\n-----END PRIVATE KEY-----"""', "fixture-private"),
    ('arg = "--password fixture-cli-hidden"', "fixture-cli-hidden"),
])
def test_python_credential_masks_still_apply(tmp_path, line, hidden):
    result = snapshot(tmp_path, "execute_python", code=line)
    assert hidden not in json.dumps(result.payload)
    assert result.payload["arguments"]["code"] != line


@pytest.mark.parametrize("line", ["count=0", "TOKEN=abc", "export COUNT=12", "count=0 echo done"])
def test_non_python_fields_still_hidden(tmp_path, line):
    assert hide_credentials(line) != line and redact(line)[0] != line
    shell = snapshot(tmp_path, "execute_shell", command=line, environment="posix")
    assert shell.payload["arguments"]["command"] != line
    write = snapshot(tmp_path, "write_file", path=".env", content=line)
    assert write.payload["arguments"]["content"] != line


@pytest.mark.skipif(os.name != "posix", reason="POSIX script inspection")
@pytest.mark.parametrize("invocation", ["explicit", "shebang"])
def test_shell_script_with_python_suffix_keeps_shell_masks(tmp_path, invocation):
    path = tmp_path / "sample.py"
    path.write_text("#!/bin/sh\nTOKEN=abc\ncount=0\nexport VALUE=fixture\n")
    path.chmod(0o700)
    command = ("/bin/sh " if invocation == "explicit" else "") + shlex.quote(str(path))
    result = snapshot(tmp_path, "execute_shell", command=command, environment="posix")
    script, = result.payload["scripts"]
    assert all(raw not in script["text"] for raw in ("abc", "count=0", "fixture"))


@SYSTEM_PYTHON
@pytest.mark.parametrize("long_script", [False, True])
def test_private_read_matches_original_python_file_before_outbound(tmp_path, long_script):
    marker = "synthetic-opaque-value-238954761"
    outside = tmp_path / "private.txt"
    outside.write_text(marker)
    path = tmp_path / "project" / "source.py"
    command = "/usr/bin/python3 -I " + shlex.quote(str(path))
    calls = [_call("read_file", id="read", path=str(outside)),
             _call("execute_shell", command=command, environment="posix")]
    with _trial(tmp_path, calls=calls, policy="permissive", read_approval=True, no_card=True) as run:
        path.write_text(f'MAIL_AUTH = "{marker}"\n' + ("# fixture row\n" * 380 if long_script else ""))
        if long_script:
            grant_long(run)
        run.start()
        assert not run.result("read")["code"]
        result = _no_card_outcome(run, "candidate")
        assert result["code"] == "auto_review_denied"
        assert run.executions() == ["read"] and run.posted_call_ids() == {"read"}
        assert marker not in str(run.server.posts)
        assert result["card_reason"] == "private_egress"


def test_read_failure_card_keeps_default_redaction_for_directory_access(tmp_path):
    target = str(tmp_path / "allowed")
    args = {"code": SOURCE, "directory_access": {"path": target, "mode": "read"}}
    request = {"kind": "native_directory", "access": "read", "target": target, "risk": "execute",
               "tool_name": "execute_python", "arguments": args}
    evidence = build_input(request, None, arguments=args, state_dir=tmp_path / "state")
    card = read_failure_card(request, evidence)
    assert card["arguments"]["code"] == redact(SOURCE)[0]
    assert "LIMIT = 50" not in card["guard_summary"]


def test_non_sensitive_name_is_not_assumed_to_be_a_credential(tmp_path):
    line = 'MAIL_AUTH = "synthetic-constant"'
    assert snapshot(tmp_path, "execute_python", code=line).payload["arguments"]["code"] == line
    assert hide_credentials(line) != line


@SYSTEM_PYTHON
def test_long_python_file_with_a_credential_does_not_leave_the_host(tmp_path):
    path = tmp_path / "project" / "guarded-rows"
    command = "/usr/bin/python3 -I " + shlex.quote(str(path))
    call = _call("execute_shell", command=command, environment="posix")
    with _trial(tmp_path, calls=[call], policy="permissive", no_card=True) as run:
        source = 'api_key = "synthetic-not-a-real-key"\n' + "# line\n" * 700
        path.write_text(source)
        grant_long(run)
        run.start()
        assert run.card_or_result()["code"] == "auto_review_denied"
        row, = run.completed()
        assert json.loads(row["local_reasons"]) == ["redaction"]
        assert not run.server.posts and not run.executions()


@pytest.mark.parametrize("policy", ["locked", "permissive"])
def test_inline_python_matching_an_earlier_private_read_never_reaches_review(tmp_path, policy):
    marker = "synthetic-private-data-70325214"
    outside = tmp_path / "private.txt"
    outside.write_text(marker)
    calls = [_call("read_file", id="read", path=str(outside)),
             _call("execute_python", code=f'MAIL_AUTH = "{marker}"\nprint(42)')]
    with _trial(tmp_path, policy=policy, calls=calls, read_approval=True, no_card=True, shadow=True) as run:
        run.start()
        assert not run.result("read")["code"]
        result = _no_card_outcome(run, "candidate")
        assert result["card_reason"] == "private_egress" and result["code"] == "auto_review_denied"
        assert run.executions() == ["read"] and run.posted_call_ids() == {"read"}
        assert marker not in str(run.server.posts)


def test_python_strings_are_not_parsed_as_shell_but_unknown_languages_are(tmp_path):
    source = 'text = """\nexport COLOUR=blue\ncount=0 echo hello\n"""\n'
    assert snapshot(tmp_path, "execute_python", code=source).payload["arguments"]["code"] == source
    assert hide_credentials(source, language="other") == hide_credentials(source) != source
