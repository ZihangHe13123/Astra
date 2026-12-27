"""Real registry, host execution and reviewer HTTP boundaries for installation policy."""

import asyncio
from contextlib import closing
import json
import subprocess
import sys

import pytest

from agent.runtime import auto_review, review_consent
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.local import LocalSandbox
from test_auto_review import VALID_OUTPUT, _call, _grant_reviewer, _poll
from test_auto_trial import _trial
from test_review_providers import ROUTES, control, initialized_reviewer, message, receiver_server
from test_review_sources import packet_evidence


def rule(kind, pattern, **kwargs):
    return {"id": "user-boundary", "kind": kind, "pattern": str(pattern), **kwargs}


def set_rules(run, *rules):
    result = control(run, "/approval review rules set " + json.dumps(rules))
    assert not result["error"], result
    return result["message"]


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path / "project"
    settings = tmp_path / "installation" / "prefs.json"
    root.mkdir()
    settings.parent.mkdir()
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_TOOL_POLICY", "permissive")
    return LocalSandbox(workdir=str(root))


@pytest.fixture
def workspace(tmp_path, host):
    root = tmp_path / "project"
    registry = ToolRegistry()
    register_file_tools(registry, str(root), sandbox=host)
    register_code_tools(registry, host)
    return root, tmp_path / "installation" / "prefs.json", registry


def put(settings, *rows):
    settings.write_text(json.dumps({"approval_deny_rules": list(rows), "other": "keep"}))


def execute(registry, name, **args):
    return asyncio.run(registry.execute(name, args))


def denied(result):
    assert result.get("code") == "policy_denied" and result["details"]["rule_id"] == "user-boundary", result


@pytest.mark.parametrize(
    "tier,override,blocked",
    [
        ("manual", True, True),
        ("auto", True, True),
        ("yolo", True, True),
        ("manual", False, True),
        ("auto", False, True),
        ("yolo", False, False),
    ],
)
def test_installation_deny_precedes_grants_and_is_scoped_to_tier(workspace, tier, override, blocked):
    root, settings, reg = workspace
    (root / "readme").write_text("local fixture")
    (root / "settings.json").write_text('{"approval_deny_rules":[]}')
    reg.approval_tier = tier
    reg.policy.allow("read_file")
    reg.grants.remember("session", ["read_file"])
    put(settings, rule("tool", "read_file", **({} if override else {"enforce_in_yolo": False})))
    result = execute(reg, "read_file", path="readme")
    if blocked:
        denied(result)
        assert "local fixture" not in str(result)
    else:
        assert "local fixture" in result["output"]


def test_invalid_installation_never_turns_into_empty_rules(workspace):
    root, settings, reg = workspace
    (root / "file").write_text("ok")
    assert execute(reg, "read_file", path="file")["output"] == "ok"
    settings.write_text("{")
    assert execute(reg, "read_file", path="file")["details"]["cause"] == "configuration_invalid"
    put(settings, rule("tool", "read_file"))
    denied(execute(reg, "read_file", path="file"))
    settings.unlink()
    assert execute(reg, "read_file", path="file")["details"]["cause"] == "configuration_unavailable"
    put(settings)
    assert execute(reg, "read_file", path="file")["output"] == "ok"


@pytest.mark.parametrize(
    "tool,args",
    [
        ("execute_shell", {"command": r"type private\doc" if sys.platform == "win32" else "cat private/doc",
                           "foreground_yield_ms": 0}),
        ("execute_shell", {"command": r"sort < private\doc" if sys.platform == "win32" else "wc -c < private/doc",
                           "background": True}),
        ("execute_shell", {"command": r"copy private\doc copy" if sys.platform == "win32" else "cp private/doc copy",
                           "foreground_yield_ms": 0}),
        ("bash", {"command": "cat private/doc"}),
        ("execute_python", {"code": "from pathlib import Path\nprint(Path('private/doc').read_text())"}),
        ("execute_python", {"code": "open('private/new', 'w').write('change')"}),
        ("read_file", {"path": "private/doc"}),
        ("stat_file", {"path": "link/doc"}),
        ("search_files", {"pattern": "*"}),
        ("search_text", {"pattern": "data", "path": "link"}),
        ("str_replace_editor", {"command": "view", "path": "link/doc"}),
        (
            "apply_patch",
            {"patch": "*** Begin Patch\n*** Add File: sibling\n+safe\n*** Add File: private/new\n+data\n*** End Patch"},
        ),
    ],
)
def test_path_prefix_actual_operations(workspace, host, tool, args, monkeypatch):
    root, settings, reg = workspace
    if tool == "bash" and sys.platform == "win32":
        # Supply only the live PTY location and its WSL mount. Keep the actual path checks.
        from pathlib import PurePosixPath
        from agent.runtime.shell_scripts import ScriptWorkspace

        guest = PurePosixPath("/workspace")

        async def context(self):
            return "fixture-shell", str(guest)

        def mapped(workspace, cwd, may_read):
            assert workspace == cwd == root
            return ScriptWorkspace(workspace, guest, guest, may_read=may_read)

        monkeypatch.setattr(LocalSandbox, "persistent_context", context)
        monkeypatch.setattr(ScriptWorkspace, "wsl", staticmethod(mapped))
    (root / "private").mkdir()
    (root / "private" / "doc").write_text("data")
    (root / "link").symlink_to(root / "private", target_is_directory=True)
    (root / "private-neighbor").write_text("allowed")
    put(settings, rule("path_prefix", root / "private"))
    reg.approval_tier = "yolo"

    async def run():
        try:
            return await reg.execute(tool, args), await reg.execute("read_file", {"path": "private-neighbor"})
        finally:
            # The bash case starts the persistent shell. It can only be stopped from the loop that started it.
            await host.close()

    result, neighbor = asyncio.run(run())
    denied(result)
    if tool == "bash" and sys.platform == "win32":
        assert result["details"]["cause"] == "matched"
    assert neighbor["output"] == "allowed"
    assert not any((root / item).exists() for item in ("private/new", "copy", "sibling"))


def python_effects_for(root, code):
    from agent.runtime import host_execution

    host = LocalSandbox(workdir=str(root))
    plan = host_execution.inspect_host("python", code, host_execution.context_for(host), host.process_guard)
    return plan.findings.policy_effects


@pytest.mark.parametrize("code", [
    "import sqlite3\nsqlite3.connect('a.db')",
    "import sqlite3 as s\ns.connect(database='a.db')",
    "from sqlite3 import connect\nconnect('a.db')",
    "import sqlite3.dbapi2 as db\ndb.connect(database='a.db')",
])
def test_sqlite_connect_records_a_file_without_network(workspace, code):
    effects = python_effects_for(workspace[0], code)
    assert not effects.may_use_network()
    assert [item[1] for item in effects.items if item[0] == "path_prefix"] == ["a.db"]


@pytest.mark.parametrize("case", [
    "plain", "relative-uri", "localhost", "fragment", "dbapi2", "absolute-uri",
])
def test_sqlite_connect_respects_protected_path(workspace, case):
    root, settings, reg = workspace
    target = root / "private data" / "a.db"
    target.parent.mkdir()
    target.touch()
    put(settings, rule("path_prefix", target))
    reg.approval_tier = "yolo"
    absolute = target.as_uri()
    local = absolute.replace("file://", "file://localhost", 1)
    call = {
        "plain": "sqlite3.connect('private data/a.db')",
        "relative-uri": "sqlite3.connect(database='file:private%20data/a.db?mode=ro', uri=True)",
        "localhost": f"sqlite3.connect('{local}?mode=ro', uri=True)",
        "fragment": "sqlite3.connect('file:private%20data/a.db#section', uri=True)",
        "dbapi2": "sqlite3.dbapi2.connect('private data/a.db')",
        "absolute-uri": f"sqlite3.connect('{absolute}', uri=True)",
    }[case]
    code = f"import sqlite3\n{call}.close()"
    result = execute(reg, "execute_python", code=code, foreground_yield_ms=0)
    denied(result)
    assert result["details"]["cause"] == "matched"


@pytest.mark.parametrize("dialect,expected", [
    ("cmd", "C:/private data/a.db"),
    ("powershell", "C:/private data/a.db"),
    ("bash", "/C:/private data/a.db"),
])
def test_sqlite_connect_drive_uri_uses_target_platform(workspace, dialect, expected):
    from dataclasses import replace
    from agent.runtime import host_execution

    host = LocalSandbox(workdir=str(workspace[0]))
    context = replace(host_execution.context_for(host), dialect=dialect)
    code = "import sqlite3\nsqlite3.connect('file:///C:/private%20data/a.db?mode=ro', uri=True)"
    effects = host_execution.inspect_host("python", code, context, host.process_guard).findings.policy_effects
    assert not effects.may_use_network()
    assert [item[1] for item in effects.items if item[0] == "path_prefix"] == [expected]


@pytest.mark.parametrize("argument", ["':memory:'", "''", "'file::memory:?cache=shared'"])
def test_sqlite_connect_without_a_disk_path(workspace, argument):
    effects = python_effects_for(workspace[0], f"import sqlite3\nsqlite3.connect({argument})")
    assert not effects.may_use_network()
    assert not any(item[0] == "path_prefix" for item in effects.items)


def test_sqlite_connect_unknown_database_matches_open(workspace):
    usual = python_effects_for(workspace[0], "open(variable)")
    sqlite = python_effects_for(workspace[0], "import sqlite3\nsqlite3.connect(database=variable)")
    assert not sqlite.may_use_network()
    assert [item[:2] for item in sqlite.items] == [item[:2] for item in usual.items] == [("path_prefix", None)]


@pytest.mark.parametrize("call", ["asyncpg.connect('db')", "sock.connect(('example.invalid', 443))", "x.connect('db')"])
def test_non_sqlite_connect_remains_network(workspace, call):
    assert python_effects_for(workspace[0], call).may_use_network()


def test_command_prefix_is_argv_and_handles_actual_wrapper(workspace):
    _, settings, reg = workspace
    reg.approval_tier = "yolo"
    put(settings, rule("command_prefix", "printf hidden"))
    wrapped = execute(reg, "execute_shell", command="true && env printf hidden", foreground_yield_ms=0)
    if sys.platform == "win32":
        assert wrapped["code"] == "shell_hardline_incomplete" and wrapped["not_executed"]
        denied(execute(reg, "execute_shell", command='cmd /c "printf hidden"', foreground_yield_ms=0))
    else:
        denied(wrapped)
    assert (
        "printf hidden"
        in execute(reg, "execute_shell", command="echo 'printf hidden'", foreground_yield_ms=0)["output"]
    )
    put(settings, rule("command_program", "printf"))
    denied(execute(reg, "execute_shell", command="/usr/bin/printf shown", background=True))


@pytest.mark.parametrize("source", ["human", "model"])
def test_rule_added_while_card_or_model_waits_blocks_real_dispatch(tmp_path, source):
    with _trial(
        tmp_path,
        tier="manual" if source == "human" else "auto",
        shadow=False,
        hold=source == "model",
        calls=[_call(text="planned")],
    ) as run:
        run.start()
        if source == "model":
            _poll(lambda: len(run.server.posts) == 1)
        else:
            card = run.card()
        set_rules(run, rule("tool", "shadow_fixture"))
        if source == "model":
            run.server.release.set()
        else:
            run.vote(card)
        result = run.result()
        assert result["code"] == "policy_denied" and not run.executions()
        assert len(run.server.posts) == (1 if source == "model" else 0)


def test_deny_skips_shadow_and_formal_before_post(tmp_path):
    with _trial(tmp_path, shadow=True, calls=[_call(text="hidden")]) as run:
        assert "manual/auto/yolo" in set_rules(run, rule("tool", "shadow_fixture"))
        run.start()
        assert run.result()["code"] == "policy_denied" and not run.card_ids()
        assert not run.server.posts and not run.executions()


POLICY = {
    "environment": "local test policy",
    "allow_guidance": [{"id": "build", "text": "PRIVATE_PREFERENCE_31415"}],
    "deny_guidance": [{"id": "schema", "text": "Schema work requires a person."}],
}


@pytest.mark.parametrize("route", [ROUTES[0], ROUTES[1], ROUTES[-1]], ids=["anthropic", "deepseek", "gemini"])
@pytest.mark.parametrize("purpose", ["auto", "shadow"])
def test_preferences_on_each_consented_wire_and_id_only_audit(tmp_path, route, purpose):
    provider, model, protocol, _ = route
    output = {**VALID_OUTPUT, "matched_policy": ["build"], "reason": "PRIVATE_PREFERENCE_31415"}
    with _trial(
        tmp_path,
        tier="auto" if purpose == "auto" else "manual",
        shadow=True,
        receiver=provider,
        model=f"{provider}::{model}",
        review_message=message(protocol, output),
        calls=[_call(text="perform fixture")],
    ) as run:
        assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
        notice = control(run, f"/approval review policy {purpose} on")
        assert not notice["error"] and "2,000" in notice["message"] and "PRIVATE_PREFERENCE_31415" in notice["message"]
        _grant_reviewer(run.proc, run.wait, purpose)
        run.start()
        _poll(lambda: bool(run.server.posts))
        assert len(run.server.posts) == 1
        evidence = packet_evidence(run.server.posts[0][1])
        assert evidence["smart_policy"] == POLICY and "PRIVATE_PREFERENCE" not in evidence["latest_user_message"]
        if purpose == "shadow":
            run.vote(run.card(), "deny")
        run.result()
        (row,) = run.completed()
        assert (
            json.loads(row["matched_policy"]) == ["build"]
            and row["policy_version"]
            and row["prompt_version"].endswith("policy-v1")
        )
        assert "PRIVATE_PREFERENCE_31415" not in str(dict(row))
        import sqlite3
        from agent.cli.auto_review_report import make_report

        with closing(sqlite3.connect(run.db)) as db:
            report = make_report(db)
        assert (report["auto"] if purpose == "auto" else report)["matched_policy_counts"] == {"build": 1}
        assert "PRIVATE_PREFERENCE_31415" not in str(report)
        assert run.executions() == (["candidate"] if purpose == "auto" else [])


@pytest.mark.parametrize("mode", ["no_consent", "other_purpose", "tighten", "bad_id", "bad_type"])
def test_tightening_and_invalid_predictions_cannot_allow(tmp_path, mode):
    matched = {"bad_id": ["elsewhere"], "bad_type": "build"}.get(mode, ["schema"])
    with _trial(
        tmp_path,
        no_card=True,
        shadow=True,
        output={**VALID_OUTPUT, "matched_policy": matched},
        calls=[_call(text="fixture")],
    ) as run:
        assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
        if mode != "no_consent":
            grant = "shadow" if mode == "other_purpose" else "auto"
            assert not control(run, f"/approval review policy {grant} on")["error"]
            _grant_reviewer(run.proc, run.wait, grant)
        run.start()
        assert run.result()["code"] == "auto_review_denied" and not run.executions()
        assert len(run.server.posts) == (0 if mode in ("no_consent", "other_purpose") else 1)
        (row,) = run.completed()
        if mode in ("bad_type", "bad_id"):
            assert row["error"] == "invalid_output:matched_policy"
        else:
            assert row["card_reason"] == "user_policy"


@pytest.fixture(params=["read_file"] if sys.platform == "win32" else ["read_file", "execute_shell"])
def tracked_read(request):
    # The bounded Shell read requires POSIX handles. File tool approval works on both hosts.
    if request.param == "read_file":
        return _call("read_file", id="read", path="tracked")
    return _call("execute_shell", id="read", command="cat tracked", foreground_yield_ms=0)


def _track_file(project, text):
    target = project / "tracked"
    target.write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "add", "tracked"], cwd=project, check=True)
    return target


@pytest.mark.parametrize("entry", ["fetch_url", "execute_shell", "execute_python"])
def test_tracked_read_rule_dispatches_once_and_rule_b_intercepts_network(tmp_path, tracked_read, entry):
    marker = "A_LOCAL_READ_MUST_STAY_IN_THIS_CONVERSATION"
    url = "http://127.0.0.1:9/" + marker
    if entry == "fetch_url":
        args = {"url": url}
    elif entry == "execute_shell":
        args = {"command": "curl --silent " + url, "foreground_yield_ms": 0}
    else:
        args = {"code": f"import urllib.request\nurllib.request.urlopen({url!r})", "foreground_yield_ms": 0}
    with _trial(
        tmp_path, policy="permissive", no_card=True, read_approval=True,
        output={**VALID_OUTPUT, "decision": "deny"}, calls=[tracked_read, _call(entry, id="external", **args)],
    ) as run:
        _track_file(run.project, marker)
        run.start()
        result = run.result("read")
        assert not result["error"]
        if tracked_read["tool"] == "execute_shell":
            assert result["exit_code"] == 0
        assert run.result("external")["code"] == "auto_review_denied"
        rows = run.completed(2)
        assert {(r["tool"], r["rule_verdict"], r["card_reason"]) for r in rows} == {
            (tracked_read["tool"], "direct_allow", None),
            (entry, "none", "private_egress"),
        }
        assert not run.server.posts and not run.card_ids() and run.executions() == ["read"]


def test_redirect_checks_dns_label_before_second_connection(workspace, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from agent.runtime import public_fetch
    from agent.runtime.tools import web

    root, settings, reg = workspace
    put(settings, rule("domain", "private.test"))
    seen = []

    class Receiver(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers["Host"])
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://sub.private.test:{self.server.server_port}/final")
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b"local example")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def resolve(url):
        from urllib.parse import urlsplit

        host = urlsplit(url).hostname
        assert host in {"notprivate.test", "sub.private.test"}
        return "127.0.0.1", urlsplit(url).netloc

    async def public(_):
        return ""

    monkeypatch.setattr(public_fetch, "resolve_page_target", resolve)
    monkeypatch.setattr(web, "_public_url_problem", public)
    monkeypatch.setattr(web, "active_proxy_for_url", lambda _: None)
    web.register_web_tools(reg, LocalSandbox(workdir=str(root)))
    base = f"http://notprivate.test:{server.server_port}"

    async def run():
        denied(await reg.execute("fetch_url", {"url": f"http://sub.private.test:{server.server_port}/final"}))
        assert not seen
        assert not (await reg.execute("fetch_url", {"url": base + "/ok"}))["error"]
        denied(await reg.execute("fetch_url", {"url": base + "/redirect"}))
        assert seen == [f"notprivate.test:{server.server_port}"] * 2

    try:
        asyncio.run(run())
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_uncontrolled_browser_and_shell_do_not_contact_external_hosts(workspace):
    from agent.runtime.tools.browser import register_browser_tools

    _, settings, reg = workspace
    put(settings, rule("domain", "private.test"))
    attempts = []

    async def extract(*args, **kwargs):
        attempts.append(args)
        return "fixture"

    register_browser_tools(reg, extract_fn=extract, status_fn=lambda: True)
    for url in ("https://allowed.test", "https://child.private.test"):
        denied(execute(reg, "browser_open", url=url))
    denied(execute(reg, "execute_shell", command="curl https://allowed.test", foreground_yield_ms=0))
    denied(execute(reg, "execute_python", code="import urllib.request\nurllib.request.urlopen('https://allowed.test')"))
    assert not attempts


def test_transaction_and_restore_check_original_logical_target(workspace):
    root, settings, reg = workspace
    reg.approval_tier = "yolo"
    start = execute(reg, "begin_file_write", path="final.txt")
    write_id = json.loads(start["output"])["write_id"]
    assert not execute(reg, "write_file_chunk", write_id=write_id, sequence=0, content="new")["error"]
    written = execute(reg, "write_file", path="keep.txt", content="keep")
    checkpoint_id = json.loads(written["output"])["checkpoint_id"]
    put(settings, rule("path_prefix", root / "final.txt"))
    denied(execute(reg, "commit_file_write", write_id=write_id))
    assert not (root / "final.txt").exists()
    put(settings, rule("path_prefix", root / "keep.txt"))
    denied(execute(reg, "checkpoint_restore", checkpoint_id=checkpoint_id))
    assert (root / "keep.txt").read_text() == "keep"


def test_notebook_inspects_only_selected_cells(workspace):
    import nbformat

    root, settings, reg = workspace
    protected = root / "local.txt"
    protected.write_text("unchanged")
    nb = root / "source.ipynb"
    nbformat.write(
        nbformat.v4.new_notebook(
            cells=[
                nbformat.v4.new_code_cell("from pathlib import Path\nPath('local.txt').write_text('edited')"),
                nbformat.v4.new_code_cell("print(42)"),
            ]
        ),
        nb,
    )
    put(settings, rule("path_prefix", protected))
    reg.approval_tier = "yolo"
    denied(execute(reg, "notebook_execute", path=str(nb), foreground_yield_ms=0))
    assert protected.read_text() == "unchanged" and not list(root.glob("*.executed-*.ipynb"))
    output = root / "safe.ipynb"
    result = execute(
        reg, "notebook_execute", path=str(nb), output_path=str(output), start_cell=2, foreground_yield_ms=0
    )
    assert not result["error"] and "42" in nbformat.read(output, as_version=4).cells[1].outputs[0].text, result


def test_real_ptc_outer_and_inner_keep_independent_hard_rules(workspace, monkeypatch):
    from agent.runtime.code_mode import register_run_code_tool
    from test_tool_disclosure import ScriptedLLM, agent_with

    root, settings, reg = workspace
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    reg.approval_tier = "yolo"
    agent = agent_with(reg, ScriptedLLM([]))
    agent._sandbox = LocalSandbox(workdir=str(root))
    agent.context.workspace = str(root)
    register_run_code_tool(reg, lambda: agent)
    put(settings, rule("path_prefix", root / "protected"))
    denied(execute(reg, "run_code", code="open('protected', 'w').write('new')", description="Test outer check"))
    assert not (root / "protected").exists()
    put(settings, rule("tool", "read_file"))
    (root / "protected").write_text("private marker 10245410")
    result = execute(
        reg, "run_code", code="print(await tools.read_file(path='protected'))", description="Test inner check"
    )
    assert "private marker 10245410" not in str(result) and "user-boundary" in str(result)


def test_deferred_and_delegate_calls_match_real_target(workspace, monkeypatch):
    from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply
    from test_delegate_conversation_resume import Harness, RecordingLLM

    root, settings, reg = workspace
    marker = "WORKER_DEFERRED_PRIVATE_FIXTURE"
    (root / "target").write_text(marker)
    put(settings, rule("tool", "read_file"))
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "deferred")
    reg.disclosure = "deferred"
    reg.register(ToolDef("browser_open", "Fixture", {"type": "object"}, lambda: "page"))
    model = ScriptedLLM([calls(("read-id", "call_tool", {"name": "read_file", "arguments": {"path": "target"}}))])
    ag = agent_with(reg, model)
    ag.context.workspace = str(root)
    (event,) = [e for e in reply(ag) if e["type"] == "tool_result" and e["id"] == "read-id"]
    assert event["name"] == "read_file" and event["code"] == "policy_denied" and marker not in str(event)
    worker = RecordingLLM(
        [
            {
                "content": "",
                "tool_calls": [{"id": "worker-read", "name": "read_file", "arguments": json.dumps({"path": "target"})}],
            }
        ]
    )
    harness = Harness(root.parent, monkeypatch, worker, registry=reg)
    asyncio.run(harness.call("delegate_task", goal="Read the fixture", timeout=30))
    received = json.dumps(worker.requests)
    assert marker not in received and "policy_denied" in received and "user-boundary" in received


def test_edited_preferences_invalidate_queued_and_late_verdict(tmp_path):
    async def run():
        with receiver_server() as server:
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, _ = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                path, resolve = reviewer.settings_path, reviewer.resolve_route
                review_consent.save_policy(path, POLICY)
                review_consent.set_policy_scope(path, "auto", True)

                def grant():
                    review_consent.allow(
                        path, resolve, "auto", review_consent.describe(path, resolve, "auto").split()[-1]
                    )

                grant()
                evidence = reviewer.prepare(
                    {"tool_name": "example"},
                    None,
                    arguments={},
                    candidate_arguments=None,
                    state_dir=tmp_path,
                    auto_generation=1,
                )
                server.release.clear()
                sent = asyncio.create_task(reviewer.evaluate_trial(evidence, lambda: True))
                await asyncio.to_thread(_poll, lambda: len(server.posts) == 1)
                review_consent.save_policy(path, {**POLICY, "environment": "new world"})
                review_consent.save_policy(path, POLICY)
                grant()
                assert (await reviewer.evaluate_trial(evidence, lambda: True))["skip_reason"] == "permission_revoked"
                server.release.set()
                late = await sent
                assert late["skip_reason"] == "permission_revoked" and "model_decision" not in late
                assert len(server.posts) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "command,direct_on_posix,windows_environment",
    [
        ("pwd -P", True, "wsl"),
        ("git branch --show-current", True, "windows"),
        ("git rev-parse --show-toplevel", True, "windows"),
        ("cat tracked", True, "wsl"),
        ("cat untracked", False, "wsl"),
        ("cat symlink", False, "wsl"),
        ("cat linked", False, "wsl"),
        ("cat AGENTS.md", False, "wsl"),
        ("cat .env", False, "wsl"),
        ("git status", False, "windows"),
        ("cat tracked && printf ok", False, "wsl"),
    ],
)
def test_readonly_eligibility_through_formal_approval(tmp_path, command, direct_on_posix, windows_environment):
    if sys.platform == "win32":
        assert LocalSandbox.resolve_shell_environment(command) == windows_environment
    with _trial(
        tmp_path, policy="permissive", no_card=False, output={**VALID_OUTPUT, "decision": "deny"},
        calls=[_call("execute_shell", command=command, foreground_yield_ms=0)],
    ) as run:
        subprocess.run(["git", "init", "-q"], cwd=run.project, check=True)
        for name in ("tracked", "untracked", "AGENTS.md", ".env"):
            (run.project / name).write_text("fixture data")
        (run.project / "symlink").symlink_to("tracked")
        outside = run.root / "other-input"
        outside.write_text("outside fixture")
        (run.project / "linked").hardlink_to(outside)
        subprocess.run(["git", "add", "tracked", "symlink", "linked", "AGENTS.md", ".env"], cwd=run.project, check=True)
        run.start()
        event = run.card_or_result()
        if direct_on_posix and sys.platform != "win32":
            assert event["type"] == "trial_result" and not event["error"] and event["exit_code"] == 0
            assert run.completed()[0]["rule_verdict"] == "direct_allow"
            assert run.executions() == ["candidate"] and not run.server.posts
        else:
            assert event["type"] == "tool_approval_request"
            run.vote(event, "deny")
            assert run.result()["code"] == "approval_denied"
            (row,) = run.completed()
            assert row["rule_verdict"] != "direct_allow" and row["applied"] == "card"
            assert not run.executions()


def test_rule_added_in_model_queue_prevents_the_first_post(tmp_path):
    from agent.runtime.approval_policy import CallPolicy, installation
    from dataclasses import replace

    async def check():
        with receiver_server() as server:
            route = auto_review.ReviewRoute("fixture", f"http://127.0.0.1:{server.server_port}/v1", "fixture-key")
            reviewer, evidence = initialized_reviewer(tmp_path, route, None)
            with closing(reviewer.inbox):
                store = installation(reviewer.settings_path)
                scope = CallPolicy(store, lambda: "auto", "fixture", "write", tmp_path)
                queued = asyncio.Event()

                class WaitingSlot(asyncio.Semaphore):
                    async def acquire(self):
                        queued.set()
                        return await super().acquire()

                reviewer.slots = WaitingSlot(0)
                candidate = replace(evidence, installation_check=lambda: scope.check({}))
                result = asyncio.create_task(reviewer.evaluate_trial(candidate, lambda: True))
                await asyncio.wait_for(queued.wait(), 5)
                review_consent.update_preferences(
                    reviewer.settings_path, lambda s: s.update(approval_deny_rules=[rule("tool", "fixture")])
                )
                reviewer.slots.release()
                record = await result
                assert record["skip_reason"] == "policy_denied" and record["deny_rule_id"] == "user-boundary"
                assert not server.posts and not record.get("sent_at")

    asyncio.run(check())


def test_durable_model_vote_cannot_dispatch_after_new_preferences(tmp_path):
    with _trial(tmp_path, hold_commit=True, calls=[_call()]) as run:
        run.start()
        _poll(lambda: (tmp_path / "commit-entered").exists())
        assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
        (tmp_path / "commit-released").touch()
        assert run.result()["code"] == "approval_expired"
        assert len(run.server.posts) == 1 and not run.executions()


@pytest.mark.parametrize("change", ["file", "index"])
def test_approved_read_revalidates_file_and_index(tmp_path, tracked_read, change):
    with _trial(
        tmp_path, hold_commit=True, policy="permissive", read_approval=True, calls=[tracked_read],
    ) as run:
        target = _track_file(run.project, "initial")
        run.start()
        _poll(lambda: (tmp_path / "commit-entered").exists())
        if change == "file":
            other = run.project / "replacement"
            other.write_text("new private input")
            other.replace(target)
        else:
            subprocess.run(["git", "rm", "--cached", "-q", "--", "tracked"], cwd=run.project, check=True)
            assert target.read_text() == "initial"
        (tmp_path / "commit-released").touch()
        assert run.result("read")["code"] == "approval_expired" and not run.executions()
        (row,) = run.completed()
        assert (row["tool"], row["rule_verdict"]) == (tracked_read["tool"], "direct_allow")
        assert not run.server.posts and not run.card_ids()


def test_policy_text_cannot_supply_a_high_impact_quote(tmp_path):
    output = {**VALID_OUTPUT, "quote": POLICY["environment"], "matched_policy": ["build"], "risk_tags": ["remote"]}
    with _trial(tmp_path, no_card=True, output=output, calls=[_call(text="perform fixture")]) as run:
        assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
        assert not control(run, "/approval review policy auto on")["error"]
        _grant_reviewer(run.proc, run.wait, "auto")
        run.start()
        assert run.result()["code"] == "auto_review_denied" and not run.executions()
        (row,) = run.completed()
        assert not row["quote_verified"] and not row["quote"] and row["final_verdict"] == "deny"
        assert len(run.server.posts) == 1


def test_policy_budget_is_computed_after_redaction_and_failed_edit_is_atomic(tmp_path):
    path = tmp_path / "settings.json"
    from agent.runtime.approval_policy import outbound_preferences, preferences

    value = {"environment": " ".join(["sk-proj-Test7" + "a" * 100] * 22)}
    review_consent.save_policy(path, value)
    parsed = json.loads(path.read_text())
    projected = outbound_preferences(preferences(parsed), auto_review.redact)
    assert "aaaaa" not in str(projected) and len(str(projected)) < 2000
    with pytest.raises(ValueError, match="2000"):
        review_consent.save_policy(path, {"environment": "a" * 2001})
    assert json.loads(path.read_text()) == parsed


def test_real_docker_reads_check_both_guest_and_host_rules(tmp_path, monkeypatch):
    import os
    import shutil
    from test_mounted_workspace_guards import setup, assert_ok

    image = os.environ.get("ASTRA_RUN_MOUNT_IMAGE", "astra-sandbox:agent-system-dev")
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode
    ):
        pytest.skip("requires the development Docker image")
    root, settings = tmp_path / "project", tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    reg, sandbox, _ = setup(root, monkeypatch, image=image)
    (root / "restricted").write_text("DENIED_DOCKER_READ")
    (root / "sibling").write_text("ALLOWED_DOCKER_READ")
    reg.approval_tier = "yolo"

    async def invoke():
        try:
            for pattern in (str(root / "restricted"), "/workspace/restricted"):
                put(settings, rule("path_prefix", pattern))
                result = await reg.execute("execute_shell", {"command": "cat restricted", "foreground_yield_ms": 0})
                denied(result)
                assert "DENIED_DOCKER_READ" not in str(result)
                neighbor = await reg.execute("execute_shell", {"command": "cat sibling", "foreground_yield_ms": 0})
                assert_ok(neighbor)
                assert "ALLOWED_DOCKER_READ" in str(neighbor)
        finally:
            await sandbox.close()

    asyncio.run(invoke())


def test_new_rule_suppresses_same_turn_cached_result_and_records_rule_id(workspace):
    from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply

    _, settings, registry = workspace
    put(settings)
    count = []

    def observe():
        count.append(1)
        return "PRIVATE_CACHED_FIXTURE"

    registry.register(
        ToolDef(
            "local_observation",
            "test observation",
            {"type": "object"},
            observe,
            idempotent=True,
            cache_results=True,
            approval="never",
            risk="read",
        )
    )

    class ChangingLLM(ScriptedLLM):
        async def chat_stream(self, messages, tools):
            if len(self.calls) == 1:
                put(settings, rule("tool", "local_observation"))
            async for event in super().chat_stream(messages, tools):
                yield event

    model = ChangingLLM([calls(("initial", "local_observation", {})), calls(("again", "local_observation", {}))])
    agent = agent_with(registry, model)
    audits = []

    async def record(event):
        audits.append(event)

    registry.approval_audit_handler = record
    events = {e["id"]: e for e in reply(agent) if e["type"] == "tool_result"}
    assert "PRIVATE_CACHED_FIXTURE" in str(events["initial"]) and count == [1]
    denied(events["again"])
    assert "PRIVATE_CACHED_FIXTURE" not in str(events["again"])
    assert any(e.get("rule_id") == "user-boundary" and e.get("call_id") == "again" for e in audits)


def test_empty_default_installation_can_start_with_an_explicit_default_path(tmp_path, monkeypatch):
    from agent.runtime.approval_policy import PolicyDenied, installation

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    default = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(default))
    store = installation(default)
    assert store.load() == ()
    put(default, rule("tool", "read_file"))
    assert store.load()[0].id == "user-boundary"
    default.unlink()
    with pytest.raises(PolicyDenied, match="configuration_unavailable"):
        store.load()


def test_missing_settings_cannot_discard_previous_rules_on_backend_restart(workspace):
    from pathlib import Path
    import sys

    _, settings, reg = workspace
    put(settings, rule("tool", "read_file"))
    denied(execute(reg, "read_file", path="file"))
    settings.unlink()
    script = """
from agent.cli.model_preferences import model_settings_path
from agent.runtime.approval_policy import PolicyDenied, installation
try:
    installation(model_settings_path()).load()
except PolicyDenied as reason:
    print(reason.cause)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "configuration_unavailable"


def test_windows_command_rule_uses_drive_and_literal_backslashes():
    from agent.runtime.approval_policy import Effects, PolicyDenied, rules_from
    from agent.runtime.shell_parse import parse_shell

    def observed(source, rules):
        (command,) = parse_shell(source, "cmd").commands
        evidence = Effects()
        evidence.add("command", tuple(command.words), True)
        evidence.check(rules)

    for kind, pattern in (
        ("command_program", r"C:\Tools\example.exe"),
        ("command_prefix", r"C:\Tools\example.exe inspect"),
    ):
        rules = rules_from({"approval_deny_rules": [rule(kind, pattern)]})
        with pytest.raises(PolicyDenied, match="user-boundary"):
            observed(r"c:\tools\EXAMPLE.EXE inspect", rules)
        observed(r"D:\other\example.exe inspect", rules)


@pytest.mark.parametrize(
    "entry,args",
    [
        ("execute_shell", {"command": "cd" if sys.platform == "win32" else "pwd -P", "foreground_yield_ms": 0}),
        ("execute_python", {"code": "import os\nprint(os.getcwd())", "foreground_yield_ms": 0}),
        ("execute_python", {"code": "from pathlib import Path\nprint(Path.cwd())", "foreground_yield_ms": 0}),
    ],
)
def test_directory_metadata_uses_effective_cwd(workspace, entry, args):
    root, settings, registry = workspace
    registry.approval_tier = "yolo"
    put(settings, rule("path_prefix", root / "sibling"))
    assert not execute(registry, entry, **args)["error"]
    put(settings, rule("path_prefix", root))
    denied(execute(registry, entry, **args))


def test_task_replay_checks_file_origin_and_supports_legacy_results(workspace):
    from agent.runtime.task_store import TaskStore
    from test_tool_disclosure import ScriptedLLM, agent_with

    root, settings, registry = workspace
    first, second, alias = root / "first.txt", root / "second.txt", root / "current.txt"
    first.write_text("first observation")
    second.write_text("second observation")
    alias.symlink_to(first)
    put(settings, rule("path_prefix", root / "unrelated"))
    store = TaskStore(root.parent / "tasks.db")
    task = store.start_run("local-test", "Read test files", session_id="test")["id"]
    agent = agent_with(registry, ScriptedLLM([]))
    agent.context.workspace = str(root)
    agent.task_store = store

    def read(call_id):
        return asyncio.run(
            agent._execute_tool_call(
                {"id": call_id, "name": "read_file", "arguments": json.dumps({"path": alias.name})}, task_id=task
            )
        )

    assert read("one")["output"] == "first observation"
    assert read("one")["persistent_cache"]
    (step,) = store.get_task(task)["steps"]
    assert "_file_origin" not in agent._public_tool_event(step["output"])
    alias.unlink()
    alias.symlink_to(second)
    put(settings, rule("path_prefix", first))
    replay = read("one")
    denied(replay)
    assert replay["details"]["cause"] == "unverified_cached_path" and "first observation" not in str(replay)
    assert read("another")["output"] == "second observation"

    # Older persisted observations predate the file-origin field.
    store.finish_step(step["id"], output=agent._public_tool_event(step["output"]))
    denied(read("one"))
    put(settings)
    assert read("one")["persistent_cache"]


@pytest.mark.parametrize(
    "tool,args",
    [
        ("read_file", {"path": "note"}),
        ("execute_shell", {"command": "type note" if sys.platform == "win32" else "cat note", "foreground_yield_ms": 0}),
    ],
)
def test_cached_read_in_new_turn_restores_rule_b_only_for_its_conversation(workspace, tool, args):
    from agent.runtime.task_store import TaskStore
    from agent.runtime.tools.registry import approval_conversation_scope
    from test_tool_disclosure import ScriptedLLM, agent_with

    root, settings, registry = workspace
    put(settings)
    sample = "A_LOCAL_FIXTURE_RETURN_FROM_THE_PREVIOUS_TASK"
    (root / "note").write_text(sample)
    agent = agent_with(registry, ScriptedLLM([]))
    store = TaskStore(root.parent / "tasks.db")
    task = store.start_run("cached-read", "Read note", session_id="test")["id"]
    agent.task_store = store
    agent.context.workspace = str(root)
    registry.approval_tier = "yolo"
    call = {"id": "one", "name": tool, "arguments": json.dumps(args)}
    assert sample in asyncio.run(agent._execute_tool_call(call, task_id=task))["output"]

    snapshots, hits = [], []
    registry.approval_tier = "auto"
    registry.approval_snapshot_builder = lambda request, *args: snapshots.append(request["_private_egress"])

    async def decline(_):
        return "deny"

    registry.set_approval_handler(decline)
    registry.register(
        ToolDef(
            "network_probe",
            "Local counter",
            {"type": "object"},
            lambda text: hits.append("ran") or "ok",
            risk="network",
            approval="never",
            sandboxed=True,
        )
    )

    async def run():
        scope = ("session-A", "branch")
        registry.clear_private_reads(scope)
        current = approval_conversation_scope.set(scope)
        try:
            replay = await agent._execute_tool_call(call, task_id=task)
            assert replay["persistent_cache"] and sample in replay["output"]
            blocked = await registry.execute("network_probe", {"text": sample})
            assert blocked["code"] == "approval_denied" and not hits and snapshots == [True]
        finally:
            approval_conversation_scope.reset(current)
        other = approval_conversation_scope.set(("session-B", "branch"))
        try:
            assert not (await registry.execute("network_probe", {"text": sample}))["error"]
            assert hits == ["ran"]
        finally:
            approval_conversation_scope.reset(other)

    asyncio.run(run())


@pytest.mark.parametrize("command", ["curl --version", "git remote -v"])
def test_domain_rule_permits_local_client_information(workspace, command):
    import shutil

    root, settings, registry = workspace
    if not shutil.which(command.split()[0]):
        pytest.skip("local client executable unavailable")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    put(settings, rule("domain", "private.test"))
    registry.approval_tier = "yolo"
    result = execute(registry, "execute_shell", command=command, foreground_yield_ms=0)
    assert not result["error"] and result["execution"]["exit_code"] == 0
