"""Pure parser and registered approval paths use harmless commands and local fixtures."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import threading
from dataclasses import replace
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from agent.runtime import shell_parse as parser
from agent.runtime.auto_review import build_input
from agent.runtime.shell_parse import (
    ParserBudgetExceeded,
    inspect_shell,
    parse_shell,
    parser_budget,
    substitution_depth,
)
from agent.runtime.shell_preflight import IncompleteShellScan, assess_shell
from agent.runtime.shell_scripts import ScriptWorkspace, local_script_inputs
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from test_script_ui_approval import RecordingHost


def nested(depth):
    return "$(printf " * depth + "fixture" + ")" * depth


@pytest.mark.parametrize("dialect", ["bash", "sh", "wsl"])
def test_expansion_depth_counts_only_executable_contexts(dialect):
    deep = nested(17)
    for literal in [f"printf '%s' '{deep}'", f"printf done # {deep}", f"cat <<'TXT'\n{deep}\nTXT"]:
        assert substitution_depth(literal, dialect) == 0
    assert substitution_depth("echo " + nested(16), dialect) == 16
    for active in ['echo "' + deep + '"', f"cat <<TXT\n{deep}\nTXT"]:
        with pytest.raises(ParserBudgetExceeded) as exc:
            substitution_depth(active, dialect)
        assert (exc.value.stage, exc.value.reason, exc.value.limit) == ("hard", "nesting", 16)
    assert substitution_depth("cat <<TXT\n$(printf\n  'sample')\nTXT", dialect) == 1
    # A quoted heredoc supplied to a Shell interpreter is literal at the outer
    # shell but its body becomes program input for that interpreter.
    assert substitution_depth("bash <<'TXT'\necho " + nested(2) + "\nTXT", dialect) == 3


def test_scopes_keep_word_spelling_offsets_operators_and_redirections():
    source = "echo first # ignored\nprintf '%s' \"$(printf hi)\" > 'output note' | cat"
    tree = parse_shell(source)
    first, write, tail = tree.commands
    assert first.words == ["echo", "first"]
    assert write.raw_words == ("printf", "'%s'", '"$(printf hi)"')
    assert source[write.start : write.end].strip() == "printf '%s' \"$(printf hi)\" > 'output note'"
    assert [(r.operator, r.target) for r in write.redirections] == [(">", "output note")]
    assert write.next_pipe_stage is tail and tail.piped and write.substitutions == (0,)
    [doc] = parse_shell("cat <<-'END'\n\thello\n\tEND").commands[0].documents
    assert (doc.delimiter, doc.quoted, doc.strip_tabs) == ("END", True, True)


def test_budgets_are_nested_reset_and_independent_of_cache_hits():
    source = "env -C 'dir one' command printf '%s' 'hello'"
    parser.clear_shell_cache()
    costs = []
    for cache in [False, True, True]:
        with parser_budget(source, cache=cache) as parent:
            with parser_budget(source) as child:
                assert child is parent
                tree = inspect_shell(source)
            call = parser.unwrap_command(tree.commands[0].words)
            costs.append(parent.used)
        assert call.words == ["printf", "%s", "hello"] and call.directories == ["dir one"]
        tree.commands[0].words[:] = ["edited-copy"]
    assert len(set(costs)) == 1
    budget = replace(parser.HARD_LIMITS, base_steps=75, steps_per_char=0)
    with pytest.raises(ParserBudgetExceeded) as exc, parser_budget(source, limits=budget):
        inspect_shell(source)
    assert exc.value.stage == "hard" and exc.value.used == 75
    assert parse_shell(source).commands[0].words[0] == "env"


def test_utf8_byte_cap_and_budget_stage_reporting(tmp_path):
    source = "echo 你"
    ns = ScriptWorkspace.host(tmp_path, tmp_path)
    caps = replace(parser.HARD_LIMITS, max_bytes=len(source.encode()) - 1)
    with pytest.raises(ParserBudgetExceeded) as exc:
        assess_shell(source, "bash", ns, hard_limits=caps)
    assert (exc.value.stage, exc.value.reason) == ("hard", "input bytes")
    for limit in [0, 1, 50]:
        soft = replace(parser.REVIEW_LIMITS, max_steps=limit)
        assessment = assess_shell(source, "bash", ns, review_limits=soft)
        assert assessment.hard_steps > 0 and assessment.review_limit.stage == "review"
        assert assessment.review_steps == limit and assessment.facts is None


@pytest.mark.parametrize(
    "dialect,source,words",
    [
        ("bash", "printf '%s' 'a&b' > 'out file'", ["printf", "%s", "a&b"]),
        ("cmd", r'echo "C:\Folder One\file.txt" ^& tail', ["echo", r"C:\Folder One\file.txt", "&", "tail"]),
        ("powershell", "Write-Output 'a''b' \"x y\" # ignored", ["Write-Output", "a'b", "x y"]),
        ("wsl", "printf '%s' '/mnt/c/Folder One/file.txt'", ["printf", "%s", "/mnt/c/Folder One/file.txt"]),
    ],
)
def test_dialect_specific_operands(dialect, source, words):
    for cache in [False, True]:
        with parser_budget(source, cache=cache):
            result = inspect_shell(source, dialect)
        assert result.dialect == dialect and result.commands[0].words == words


def test_explicit_interpreters_use_their_own_quoting_and_depth():
    source = """pwsh -Command 'Write-Output "$(Get-Date)"' """
    child = inspect_shell(source, "bash").commands[0].inline
    assert child.dialect == "powershell" and child.substitutions[0].commands[0].words == ["Get-Date"]
    assert substitution_depth(source, "bash") == 2
    assert substitution_depth("Write-Output @'\n$(Get-Date)\n'@", "powershell") == 0
    assert substitution_depth('Write-Output @"\n$(Get-Date)\n"@', "powershell") == 1
    cmd = inspect_shell("cmd.exe /c 'echo one ^& two'", "bash").commands[0].inline
    assert cmd.dialect == "cmd" and cmd.commands[0].words == ["echo", "one", "&", "two"]
    bash = inspect_shell("bash -c \"printf '%s' ok\"", "cmd").commands[0].inline
    assert bash.dialect == "bash" and bash.commands[0].words == ["printf", "%s", "ok"]


@pytest.mark.parametrize("dialect", ["cmd", "powershell"])
@pytest.mark.parametrize("source", [
    "env command echo sample", "COMMAND.EXE echo sample",
    r'echo first && "C:\Tools Here\Env.exe" FLAG=on echo sample',
    "echo first | env -u FLAG echo sample", 'env -S "echo sample"', "command -p echo sample",
])
def test_windows_wrappers_stop_at_structural_check(dialect, source):
    with pytest.raises(IncompleteShellScan):
        assess_shell(source, dialect, None)


@pytest.mark.parametrize("dialect", ["cmd", "powershell"])
def test_windows_wrapper_queries_and_text_keep_their_meaning(dialect):
    for source in ("env", "env --help", "env --version", "env -u NAME", "env NAME=sample",
                   "command", "command --help", "command -v git", "command -V env",
                   'echo "env command echo sample"', "git status -- env command"):
        assert inspect_shell(source, dialect).commands[0].words == parse_shell(source, dialect).commands[0].words


def test_wrapper_checks_follow_the_nested_interpreter(tmp_path):
    from agent.runtime.auto_authorization import host_decision

    for source in ('cmd /c "@env echo sample"', 'pwsh -Command "command echo sample"'):
        with pytest.raises(IncompleteShellScan):
            assess_shell(source, "bash", None)
    for dialect in ("bash", "sh", "wsl"):
        tree = inspect_shell("env command echo sample", dialect)
        assert parser.command_invocation(tree.commands[0], dialect).words == ["echo", "sample"]
    assert inspect_shell('bash -c "env command echo sample"', "cmd").commands[0].inline.dialect == "bash"

    request = {"tool_name": "execute_shell", "risk": "execute"}
    args = {"command": "env echo sample", "environment": "windows"}
    evidence = build_input(request, None, arguments=args, state_dir=tmp_path)
    assert evidence.payload == {} and evidence.skip_reason == "shell_hardline_incomplete"
    assert host_decision(evidence, request, bypass_forbidden=True, denials=None, scope=None).action == "deny"


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_windows_wrappers_never_reach_an_approval_or_tool(tmp_path, tier):
    registry, host = ToolRegistry(), RecordingHost(tmp_path)
    register_code_tools(registry, host)
    registry.approval_tier = tier

    async def unexpected_card(_card):
        pytest.fail("unverified wrapper reached approval")

    registry.set_approval_handler(unexpected_card)
    args = {"environment": "windows", "command": 'pwsh -Command "env echo sample"'}
    result = asyncio.run(registry.execute("execute_shell", args))
    assert result["code"] == "shell_hardline_incomplete" and result["not_executed"]
    assert host.dispatched == []


def test_guard_reads_relative_scripts_only_in_the_verified_namespace(tmp_path):
    project = tmp_path / "first"
    other = tmp_path / "second"
    for root, value in [(project, "first"), (other, "second")]:
        (root / "dir one").mkdir(parents=True)
        (root / "dir one/check.py").write_text(f"print('{value}')\n", newline="\n")
    source = "cd 'dir one' && python3 check.py"
    seen = []
    for root in [project, other, project]:
        ns = ScriptWorkspace.host(root, root)
        result = assess_shell(source, "bash", ns)
        [script] = result.local_scripts
        assert script.target == root / "dir one/check.py"
        assert script.sha256 == hashlib.sha256(script.target.read_bytes()).hexdigest()
        seen.append(script.text)
        assert not result.facts.scripts and result.facts.objects != ()
        evidence = build_input(
            {"tool_name": "execute_shell", "_shell_review": result.facts},
            None,
            arguments={"command": source},
            state_dir=tmp_path,
        )
        assert evidence.payload["scripts"] == [] and evidence.unseen_code
    assert seen == ["print('first')\n", "print('second')\n", "print('first')\n"]
    visible = project / "dir one/check.py"
    absolute = assess_shell(f'python3 "{visible}"', "bash", ScriptWorkspace.host(project, project))
    assert absolute.facts.scripts[0].text == seen[0]
    visible.write_text("print('changed')\n")
    with pytest.raises(ValueError, match="changed"):
        absolute.verify_scripts()
    assert assess_shell(source, "bash", ScriptWorkspace.host(project, project)).local_scripts[0].text != seen[0]


def test_edited_windows_script_is_bound_to_its_handle(tmp_path):
    import os
    import time

    if os.name != "nt":
        pytest.skip("Windows path and handle timestamps")
    path = tmp_path / "edited.py"
    path.write_bytes(b"print(1)\n")
    time.sleep(0.02)  # Keep NTFS creation and last change in different clock ticks.
    path.write_bytes(b"print(2)\n")
    assessment = assess_shell("python edited.py", "bash", ScriptWorkspace.host(tmp_path, tmp_path))
    [script] = assessment.local_scripts
    assert script.target == path and script.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assessment.verify_scripts()
    replacement = tmp_path / "new.py"
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    with pytest.raises(ValueError, match="changed"):
        assessment.verify_scripts()


def test_relative_read_checks_links_permission_size_and_executable_lookup(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    outside = tmp_path / "private.py"
    outside.write_text("print('outside')")
    (root / "link.py").symlink_to(outside)
    (root / "large.py").write_text("a" * 8193)
    (root / "extended.py").write_text("a" * 4001)
    ordinary = root / "task"
    ordinary.write_text("#!/bin/sh\nprintf ok\n", newline="\n")
    ordinary.chmod(0o755)
    ns = ScriptWorkspace.host(root, root)
    # Local inspection can now bind this version. The reviewer still cannot
    # receive a relative script, even with the expanded disclosure.
    extended = assess_shell("python extended.py", "bash", ns)
    assert [item.text for item in extended.local_scripts] == ["a" * 4001]
    assert extended.facts and extended.facts.objects and not extended.facts.scripts
    extended.verify_scripts()
    for src in ["python link.py", "python large.py", "task"]:
        assert not assess_shell(src, "bash", ns).local_scripts
    assert assess_shell("./task", "bash", ns).local_scripts[0].target == ordinary
    denied = ScriptWorkspace.host(root, root, may_read=lambda _: False)
    assert not local_script_inputs(parse_shell("./task"), denied)
    with pytest.raises(ValueError, match="unavailable"):
        local_script_inputs(parse_shell("python link.py"), ns, required=True)
    assert not assess_shell("python relative.py", "bash", ScriptWorkspace.host(root, None)).local_scripts


def test_mount_mapping_does_not_open_an_unmapped_host_path(tmp_path):
    source = tmp_path / "check.py"
    source.write_text("print('mapped')")
    cases = [
        ("sh", PurePosixPath("/workspace"), "python /workspace/check.py"),
        ("wsl", PurePosixPath("/mnt/c/Project"), "python /mnt/c/Project/check.py"),
        ("cmd", PureWindowsPath("C:/Fixture Project"), 'python "C:\\Fixture Project\\check.py"'),
    ]
    for dialect, mount, command in cases:
        namespace = ScriptWorkspace(tmp_path, mount, mount)
        [snap] = assess_shell(command, dialect, namespace).local_scripts
        assert snap.target == source
        assert not assess_shell("python /not-mounted/check.py", dialect, namespace).local_scripts
    assert not assess_shell("python check.py", "wsl", None).local_scripts


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_budget_outcomes_use_real_registry_before_dispatch(tmp_path, monkeypatch, tier):
    registry, host = ToolRegistry(), RecordingHost(tmp_path)
    register_code_tools(registry, host)
    registry.approval_tier = tier
    requests = []
    decisions = iter(["deny", "once", "session"])

    async def answer(card):
        requests.append(card)
        return next(decisions)

    registry.set_approval_handler(answer)
    args = {"command": "printf '%s' fixture"}

    def call():
        return asyncio.run(registry.execute("execute_shell", args, call_id="same"))

    with monkeypatch.context() as m:
        m.setattr(parser, "HARD_LIMITS", replace(parser.HARD_LIMITS, max_steps=4))
        assert call()["code"] == "shell_hardline_incomplete"
        assert not requests and not host.dispatched
    monkeypatch.setattr(parser, "REVIEW_LIMITS", replace(parser.REVIEW_LIMITS, max_steps=4))
    assert call()["code"] == "approval_denied"
    assert not call()["error"]
    assert call()["code"] == "approval_denied"
    assert len(host.dispatched) == 1 and len(requests) == 3
    for card in requests:
        assert card["kind"] == "shell_review_budget" and card["human_only"] and card["choices"] == ["once", "deny"]
        assert "静态审查" in card["guard_summary"] and not card["yolo_bypass_allowed"]
    registry.set_approval_handler(None)
    assert call()["code"] == "approval_required" and len(host.dispatched) == 1


def test_nested_and_soft_limits_merge_on_one_existing_unicode_card(tmp_path, monkeypatch):
    host, registry = RecordingHost(tmp_path), ToolRegistry()
    register_code_tools(registry, host)
    registry.yolo = True
    cards = []

    async def answer(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(answer)
    args = {"command": "echo " + nested(4) + " # \u2060"}
    assert not asyncio.run(registry.execute("bash", args))["error"]
    [card] = cards
    assert card["kind"] == "invisible_unicode_obfuscation"
    assert "U+2060" in card["guard_summary"] and "nesting" in card["guard_summary"]
    assert len(host.dispatched) == 1


def test_changed_link_invalidates_approved_shell_call(tmp_path):
    link = tmp_path / "script.py"
    for name in ["a", "b"]:
        (tmp_path / name).write_text("print('same')\n")
    link.symlink_to(tmp_path / "a")
    host, registry = RecordingHost(tmp_path), ToolRegistry()
    register_code_tools(registry, host)

    async def switch(_card):
        link.unlink()
        link.symlink_to(tmp_path / "b")
        return "once"

    registry.set_approval_handler(switch)
    result = asyncio.run(registry.execute("execute_shell", {"command": "python script.py"}))
    assert result["code"] == "approval_expired" and not host.dispatched


def test_cancelled_worker_never_releases_a_call_and_event_loop_keeps_running(tmp_path, monkeypatch):
    from agent.runtime.tools import code

    started, finished = threading.Event(), threading.Event()

    def slow_scan(_command, _dialect, _namespace, *, stop, **_):
        started.set()
        try:
            stop.wait(3)
            assert stop.is_set()
            raise parser.ScanCancelled()
        finally:
            finished.set()

    monkeypatch.setattr(code, "assess_shell", slow_scan)

    async def scenario():
        host, registry = RecordingHost(tmp_path), ToolRegistry()
        register_code_tools(registry, host)
        registry.yolo = True
        task = asyncio.create_task(registry.execute("execute_shell", {"command": "echo fixture"}))
        assert await asyncio.to_thread(started.wait, 2)
        ticks = []
        for _ in range(4):
            await asyncio.sleep(0.002)
            ticks.append(1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 2) and len(ticks) == 4 and not host.dispatched

    asyncio.run(scenario())


def test_unavailable_dialect_and_unclosed_input_fail_the_hard_scan(tmp_path):
    ns = ScriptWorkspace.host(tmp_path, tmp_path)
    with pytest.raises(IncompleteShellScan):
        assess_shell("echo 'unfinished", "bash", ns)
    with pytest.raises(IncompleteShellScan):
        assess_shell("echo hi", "missing", ns)


def test_soft_budget_cannot_override_an_incomplete_script_body(tmp_path, monkeypatch):
    script = tmp_path / "check.sh"
    script.write_text("printf '%s' " + nested(17) + "\n")
    host, registry = RecordingHost(tmp_path), ToolRegistry()
    register_code_tools(registry, host)
    registry.yolo = True
    cards = []

    async def approve(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(approve)
    monkeypatch.setattr(parser, "REVIEW_LIMITS", replace(parser.REVIEW_LIMITS, max_steps=0))
    result = asyncio.run(registry.execute("execute_shell", {"command": "bash check.sh", "environment": "posix"}))
    assert result["code"] == "shell_hardline_incomplete" and not cards and not host.dispatched


def test_no_card_backend_keeps_hard_refusal_and_requires_one_human_for_soft_limit(tmp_path):
    from test_auto_trial import _call, _trial

    environment = "wsl" if sys.platform == "win32" else "posix"
    calls = [
        _call("execute_shell", id="hard", command="printf '%s' " + nested(17), environment=environment),
        _call("execute_shell", id="soft", command="printf '%s' " + nested(4), environment=environment),
    ]
    with _trial(tmp_path, calls=calls, no_card=True, mock_shell_execution=True, policy="permissive") as run:
        run.start("I approve this fixture.")
        assert run.result("hard")["code"] == "shell_hardline_incomplete"
        card = run.card("soft")
        assert run.card_ids() == ["soft"] and run.executions() == []
        assert card["choices"] == ["once", "deny"] and card["kind"] == "shell_review_budget"
        run.command("/approval yolo")
        run.vote(card)
        assert not run.result("soft")["error"]
        assert run.executions() == ["soft"] and not run.server.posts


def test_budget_context_is_per_task_and_charges_nested_wrapper_text():
    async def task(cap):
        text = 'env -S "command printf" fixture'
        with parser_budget(text, limits=replace(parser.HARD_LIMITS, max_steps=cap)) as budget:
            await asyncio.sleep(0)
            inspect_shell(text)
            return budget.used

    async def both():
        return await asyncio.gather(task(80), task(10_000), return_exceptions=True)

    low, high = asyncio.run(both())
    assert isinstance(low, ParserBudgetExceeded) and low.used == 80
    assert isinstance(high, int) and high > 80


def test_missing_relative_script_appearing_during_approval_requires_a_fresh_call(tmp_path):
    host, registry = RecordingHost(tmp_path), ToolRegistry()
    register_code_tools(registry, host)

    async def create(_card):
        (tmp_path / "later.py").write_text("print('late')")
        return "once"

    registry.set_approval_handler(create)
    result = asyncio.run(registry.execute("execute_shell", {"command": "python later.py"}))
    assert result["code"] == "approval_expired" and not host.dispatched


def test_directory_changes_in_an_uncertain_branch_do_not_choose_a_script(tmp_path):
    for path in [tmp_path, tmp_path / "child"]:
        path.mkdir(exist_ok=True)
        (path / "check.py").write_text("print('sample')")
    ns = ScriptWorkspace.host(tmp_path, tmp_path)
    for cmd in ["true || cd child && python check.py", "printf '' | cd child && python check.py"]:
        assert not local_script_inputs(inspect_shell(cmd), ns)


def test_explicit_powershell_file_and_cmd_file_are_local_only(tmp_path):
    (tmp_path / "one.ps1").write_text("Write-Output 'local-only'\n")
    (tmp_path / "two.cmd").write_text("@echo local-only\r\n")
    here = PureWindowsPath("C:/work")
    ns = ScriptWorkspace(tmp_path, here, here)
    for source, kind in [("pwsh -File one.ps1", "powershell"), (r".\two.cmd", "cmd")]:
        verdict = assess_shell(source, "cmd", ns)
        assert verdict.local_scripts[0].kind == kind
        assert not verdict.facts.scripts and verdict.facts.objects != ()


def test_native_pid_and_posix_pid_operands_keep_the_namespace_spelling():
    cases = [
        ("powershell", "Write-Output '$PID'", "'$PID'", "$PID"),
        ("bash", "printf '%s' '$$'", "'$$'", "$$"),
        ("cmd", "echo %PROCESS_ID%", "%PROCESS_ID%", "%PROCESS_ID%"),
        ("wsl", 'printf "%s" "$$"', '"$$"', "$$"),
    ]
    for dialect, source, spelling, operand in cases:
        command = inspect_shell(source, dialect).commands[0]
        assert command.raw_words[-1] == spelling and command.words[-1] == operand


def test_cache_bounds_and_arithmetic_frame_limit():
    parser.clear_shell_cache()
    for i in range(90):
        parse_shell(f"printf '%s' fixture{i}")
    assert len(parser._LEX_CACHE) <= parser._CACHE_ENTRIES
    before = len(parser._LEX_CACHE)
    parse_shell("printf '%s' '" + "a" * 16_384 + "'")
    assert len(parser._LEX_CACHE) == before
    # A structural nesting limit also applies where arithmetic consumes stack
    # frames but introduces no additional executable substitution.
    value = "$((" * 90 + "1" + "))" * 90
    with pytest.raises(ParserBudgetExceeded):
        inspect_shell("echo " + value)


def test_posix_real_interpreter_matches_literal_words(tmp_path):
    import os
    import subprocess

    if os.name == "nt":
        pytest.skip("requires native POSIX Bash")
    command = """printf '%s\\n' 'space and & sign' > 'out note'"""
    parsed = inspect_shell(command, "bash").commands[0]
    assert subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", command], cwd=tmp_path).returncode == 0
    assert (tmp_path / parsed.redirections[0].target).read_text().splitlines() == [parsed.words[-1]]


@pytest.mark.parametrize("dialect", ["cmd", "powershell", "wsl"])
def test_windows_interpreters_on_the_real_platform(tmp_path, dialect):
    import os
    import shutil
    import subprocess

    if os.name != "nt":
        pytest.skip(f"real {dialect} acceptance requires Windows")
    if dialect == "cmd":
        cmd = "echo hello^&fixture"
        argv = [os.environ["COMSPEC"], "/d", "/c", cmd]
    elif dialect == "powershell":
        executable = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not executable:
            pytest.skip("PowerShell unavailable")
        cmd = "Write-Output 'hello&fixture'"
        argv = [executable, "-NoProfile", "-NonInteractive", "-Command", cmd]
    else:
        executable = shutil.which("wsl.exe")
        if not executable or subprocess.run([executable, "--exec", "true"], capture_output=True, timeout=15).returncode:
            pytest.skip("WSL distribution unavailable")
        cmd = "printf '%s\\n' 'hello&fixture'"
        argv = [executable, "--exec", "bash", "-c", cmd]
    parsed = inspect_shell(cmd, dialect).commands[0]
    out = subprocess.run(argv, cwd=tmp_path, capture_output=True, check=True, timeout=15).stdout.decode().strip()
    assert out == parsed.words[-1] == "hello&fixture"


def test_standalone_review_distinguishes_unavailable_hard_evidence_from_soft_limit(tmp_path):
    from agent.runtime.auto_authorization import host_decision

    request = {"tool_name": "execute_shell", "risk": "execute"}
    for depth, action, kind in [(17, "deny", "shell_hardline_incomplete"), (4, "card", "shell_review_budget")]:
        evidence = build_input(
            request, None, arguments={"command": "echo " + nested(depth), "environment": "posix"}, state_dir=tmp_path
        )
        assert evidence.payload == {} and evidence.hard_floor_kind == kind
        assert host_decision(evidence, request, bypass_forbidden=True, denials=None, scope=None).action == action


def test_native_grammar_and_dynamic_interpreter_input():
    result = inspect_shell("REM note & echo ready", "cmd")
    assert result.commands[-1].words == ["echo", "ready"]
    ps = "Write-Output start <# first <# nested #> $(ignored) #> ; Write-Output end"
    assert substitution_depth(ps, "powershell") == 0
    assert inspect_shell(ps, "powershell").commands[-1].words == ["Write-Output", "end"]
    for line in ["if ($true) { Write-Output sample", "Write-Output --% example"]:
        with pytest.raises(ValueError):
            inspect_shell(line, "powershell")
    child = inspect_shell("bash -o pipefail -lc 'printf ok'").commands[0].inline
    assert child.commands[0].words == ["printf", "ok"]
    with pytest.raises(ValueError, match="dynamically constructed"):
        inspect_shell('bash -c "$COMMAND_TEXT"')
    literal = inspect_shell("""bash -c 'printf "%s" "$PWD"'""").commands[0].inline
    assert literal.commands[0].words == ["printf", "%s", "$PWD"]


def test_quoted_home_and_foreign_absolute_link_do_not_borrow_host_evidence(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "~").mkdir()
    (project / "~" / "check.py").write_text("print('literal')")
    (home / "check.py").write_text("print('expanded')")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    namespace = ScriptWorkspace.host(tmp_path, project)
    quoted = assess_shell("python '~/check.py'", "bash", namespace)
    assert quoted.local_scripts[0].target == project / "~" / "check.py"
    assert not quoted.facts.scripts and quoted.facts.objects != ()
    unquoted = assess_shell("python ~/check.py", "bash", namespace)
    assert unquoted.local_scripts[0].target == home / "check.py"
    link = project / "redirect.py"
    link.symlink_to(project / "~" / "check.py")
    mount = PurePosixPath("/workspace")
    ns = ScriptWorkspace(project, mount, mount)
    assert not assess_shell("python redirect.py", "sh", ns).local_scripts


def test_moved_execution_directory_expires_approval_even_if_file_bytes_match(tmp_path):
    import os

    other = tmp_path / "second"
    other.mkdir()
    (tmp_path / "same.py").write_text("print('same')")
    os.link(tmp_path / "same.py", other / "same.py")
    registry, host = ToolRegistry(), RecordingHost(tmp_path)
    register_code_tools(registry, host)

    async def move(_card):
        host.workdir = str(other)
        return "once"

    registry.set_approval_handler(move)
    result = asyncio.run(registry.execute("execute_shell", {"command": "python same.py"}))
    assert result["code"] == "approval_expired" and host.dispatched == []


def test_real_registered_posix_shell_executes_the_same_relative_fixture(tmp_path):
    import os
    from agent.sandbox.local import LocalSandbox

    if os.name == "nt":
        pytest.skip("requires native POSIX Bash")
    sub = tmp_path / "with space"
    sub.mkdir()
    (sub / "fixture.sh").write_text("printf '%s' ready\n")
    host, registry = LocalSandbox(workdir=str(tmp_path)), ToolRegistry()
    register_code_tools(registry, host)
    registry.yolo = True
    args = {"command": "cd 'with space' && bash fixture.sh", "foreground_yield_ms": 0}
    result = asyncio.run(registry.execute("execute_shell", args))
    assert result["execution"]["exit_code"] == 0 and result["output"] == "ready"


def test_legacy_host_denial_still_precedes_a_soft_limit_card(tmp_path, monkeypatch):
    from agent.sandbox.local import LocalSandbox
    from agent.runtime import host_execution
    from agent.runtime.shell_hardline import HardlineDenied

    host, registry = LocalSandbox(workdir=str(tmp_path)), ToolRegistry()
    register_code_tools(registry, host)
    registry.yolo = True
    cards = []

    async def answer(card):
        cards.append(card)
        return "once"

    def refuse(*_args, **_kwargs):
        raise HardlineDenied("fixture host refusal")

    monkeypatch.setattr(host_execution, "shell_effects", refuse)
    monkeypatch.setattr(parser, "REVIEW_LIMITS", replace(parser.REVIEW_LIMITS, max_steps=1))
    registry.set_approval_handler(answer)
    result = asyncio.run(registry.execute("execute_shell", {"command": "printf ok", "foreground_yield_ms": 0}))
    assert result["code"] == "shell_hardline_denied" and cards == []


def test_relative_script_body_stays_out_of_the_real_shadow_transport(tmp_path):
    _check_private_script_review(tmp_path, "python ./fixture.py", "fixture.py", "print('{}')\n")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows automatic shell selection")
def test_windows_auto_wsl_keeps_host_script_out_of_the_real_shadow_transport(tmp_path):
    from agent.sandbox.local import LocalSandbox

    script = tmp_path / "project" / "local script.sh"
    command = f'bash "{script.as_posix()}"'
    assert LocalSandbox.resolve_shell_environment(command) == "wsl"
    _check_private_script_review(tmp_path, command, script.name, "echo {}\n")


def _check_private_script_review(tmp_path, command, filename, source):
    from test_auto_review import _poll, _user_payload
    from test_auto_trial import _call, _trial

    call = _call("execute_shell", command=command)
    with _trial(
        tmp_path, tier="manual", shadow=True, policy="permissive", calls=[call], mock_shell_execution=True
    ) as run:
        marker = "local_fixture_body_438729"
        (run.project / filename).write_text(source.format(marker), encoding="utf-8", newline="\n")
        run.start()
        card = run.card_or_result()
        assert card["type"] == "tool_approval_request"
        _poll(lambda: len(run.server.posts) == 1)
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        [row] = run.completed()
        [(_, body, _)] = run.server.posts
        payload = _user_payload(body)
        assert row["unseen_code"] and payload["host_facts"]["unseen_code"] and payload["scripts"] == []
        assert marker not in str(body) and marker not in str(card) and not run.executions()


def test_event_loop_advances_while_the_real_parser_exhausts_hard_steps(tmp_path, monkeypatch):
    from agent.runtime.tools import code

    entered = threading.Event()

    def record_start(*args, **kwargs):
        entered.set()
        return assess_shell(*args, **kwargs)

    monkeypatch.setattr(code, "assess_shell", record_start)

    async def scenario():
        host, registry = RecordingHost(tmp_path), ToolRegistry()
        register_code_tools(registry, host)
        registry.yolo = True
        task = asyncio.create_task(
            registry.execute("execute_shell", {"command": "if " * 2600 + "true", "environment": "posix"})
        )
        assert await asyncio.to_thread(entered.wait, 2)
        ticks = 0
        while not task.done():
            ticks += 1
            await asyncio.sleep(0.001)
        assert (await task)["code"] == "shell_hardline_incomplete" and not host.dispatched
        assert ticks >= 1

    asyncio.run(scenario())


@pytest.mark.parametrize("dialect", ["cmd", "powershell", "wsl"])
def test_windows_executor_observes_its_working_directory(tmp_path, dialect):
    import os
    import shutil
    import subprocess
    from agent.sandbox.local import LocalSandbox

    if os.name != "nt":
        pytest.skip(f"real {dialect} execution directory requires Windows")
    work = tmp_path / "project with space"
    work.mkdir()
    (work / "fixture note.txt").write_text("workspace sample\n")
    environment = "windows"
    if dialect == "wsl":
        runner = shutil.which("wsl.exe")
        if not runner or subprocess.run([runner, "--exec", "true"], capture_output=True, timeout=15).returncode:
            pytest.skip("WSL distribution unavailable")
        environment, source = "wsl", "cat 'fixture note.txt'"
    elif dialect == "powershell":
        runner = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if not runner:
            pytest.skip("PowerShell unavailable")
        source = f'''"{runner}" -NoProfile -NonInteractive -Command "Get-Content 'fixture note.txt'"'''
    else:
        source = 'type "fixture note.txt"'
    registry = ToolRegistry()
    register_code_tools(registry, LocalSandbox(workdir=str(work)))
    registry.yolo = True
    args = {"command": source, "environment": environment, "foreground_yield_ms": 0}
    result = asyncio.run(registry.execute("execute_shell", args))
    assert result["execution"]["exit_code"] == 0 and result["output"].strip() == "workspace sample"


def test_posix_shell_choice_and_quoted_case_text_use_the_actual_grammar():
    assert substitution_depth("""printf '%s' "$(printf ' case example ')" """) == 1
    assert substitution_depth("""printf '%s' "$(printf word # case example\n)" """) == 1
    assert inspect_shell("printf '%s' '<(printf word)'", "sh").commands[0].words[-1] == "<(printf word)"
    with pytest.raises(ValueError, match="process substitution"):
        inspect_shell("cat <(printf word)", "sh")
    assert inspect_shell("bash -c 'cat <(printf word)'", "sh").commands[0].inline.dialect == "bash"


@pytest.mark.parametrize(
    ("source", "redirects"),
    [
        ("printf '%s' 'review | notes > draft' >> project.log", [(">>", "project.log")]),
        ("git commit -m 'docs: describe shell > redirection'", []),
        ("printf '%s' fixture > ordinary.img", [(">", "ordinary.img")]),
        ("dd if=sample.bin of=ordinary.img", []),
    ],
)
def test_normal_log_message_and_image_match_the_original_review(tmp_path, source, redirects):
    # Expected targets and review outcomes were recorded with the Phase 1 reviewer.
    for cache in (False, True, True):
        assessment = assess_shell(source, "bash", ScriptWorkspace.host(tmp_path, tmp_path), cache=cache)
        [command] = assessment.tree.commands
        assert [(r.operator, r.target) for r in command.redirections] == redirects
        snapshot = build_input(
            {"tool_name": "execute_shell", "_shell_review": assessment.facts},
            None,
            arguments={"command": source},
            state_dir=tmp_path,
        )
        assert (snapshot.rule_verdict, snapshot.hard_floor_kind, snapshot.unseen_code) == ("none", None, False)


def test_script_body_uses_the_named_interpreter_and_shebang(tmp_path):
    root = PurePosixPath("/workspace")
    namespace = ScriptWorkspace(tmp_path, root, root)
    path = tmp_path / "fixture"
    path.write_text("#!/bin/bash\ncat <(printf sample)\n", newline="\n")
    path.chmod(0o755)
    for source in ["bash fixture", "./fixture"]:
        [body] = assess_shell(source, "sh", namespace).local_scripts
        assert body.dialect == "bash"
    with pytest.raises(IncompleteShellScan, match="process substitution"):
        assess_shell("sh fixture", "bash", namespace)


def test_soft_approval_expires_when_same_named_directory_is_replaced(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    registry, host = ToolRegistry(), RecordingHost(project)
    register_code_tools(registry, host)
    registry.yolo = True
    monkeypatch.setattr(parser, "REVIEW_LIMITS", replace(parser.REVIEW_LIMITS, max_steps=1))

    async def replace_directory(card):
        assert card["kind"] == "shell_review_budget"
        project.rename(tmp_path / "old-project")
        project.mkdir()
        return "once"

    registry.set_approval_handler(replace_directory)
    result = asyncio.run(registry.execute("execute_shell", {"command": "echo fixture"}))
    assert result["code"] == "approval_expired" and not host.dispatched


def test_cd_parent_through_symlink_observes_only_verified_script(tmp_path):
    import os
    import subprocess

    if os.name == "nt":
        pytest.skip("real POSIX logical and physical cd require Bash")
    nested_dir = tmp_path / "real" / "nested"
    nested_dir.mkdir(parents=True)
    (tmp_path / "alias").symlink_to(nested_dir, target_is_directory=True)
    for directory, label in [(tmp_path, "logical"), (nested_dir.parent, "physical")]:
        (directory / "probe.sh").write_text(f"printf {label}")
    workspace = ScriptWorkspace.host(tmp_path, tmp_path)
    for mode in ("", "-L", "-P"):
        source = f"cd alias && cd {mode} .. && bash probe.sh"
        observed = assess_shell(source, "bash", workspace)
        actual = subprocess.check_output(["/bin/bash", "--noprofile", "--norc", "-c", source], cwd=tmp_path, text=True)
        if mode:
            assert observed.local_scripts[0].text == "printf " + actual
        else:
            assert actual == "logical" and observed.local_scripts == ()
        assert not observed.facts.scripts and observed.facts.objects != ()


@pytest.mark.parametrize(
    ("pipe", "connector", "continues"),
    [
        ("|", "&&", True),
        ("|&", "&&", True),
        ("|\n", "&&", True),
        ("|& # continue\n", "&&", True),
        ("|", ";", False),
        ("|", "||", False),
        ("|", "\n", False),
    ],
)
def test_conditional_cd_keeps_pipeline_workdir_in_the_and_list(tmp_path, pipe, connector, continues):
    from agent.runtime.mounted_execution import MountedWorkspace
    from agent.runtime.shell_scripts import commands_in_workspace
    from agent.sandbox.capabilities import NativeWorkspaceMount

    (tmp_path / "dir one").mkdir()
    root = PurePosixPath("/mnt/d/project")
    directory = root / "dir one"
    mount = NativeWorkspaceMount(str(tmp_path), str(root))
    workspace = MountedWorkspace(tmp_path, root, root, mount=mount)
    source = (
        f'cd "{directory}" && git log --oneline -- docs/usage.md {pipe} head -10 '
        f"{connector} git status --short -- .astra/skills | wc -l"
    )
    commands = commands_in_workspace(inspect_shell(source, "bash"), workspace)
    later_directory = directory if continues else None
    assert [(inv.program, cwd) for _, inv, cwd, _ in commands] == [
        ("cd", root),
        ("git", directory),
        ("head", directory),
        ("git", later_directory),
        ("wc", later_directory),
    ]


@pytest.mark.parametrize(
    "command",
    [
        "false && cd sub && true; bash fixture.sh",
        "if false; then cd sub && true; fi; bash fixture.sh",
        "eval 'cd sub' && bash fixture.sh",
    ],
)
def test_local_script_read_does_not_guess_the_current_directory_after_control_flow(tmp_path, command):
    (tmp_path / "sub").mkdir()
    for folder in (tmp_path, tmp_path / "sub"):
        (folder / "fixture.sh").write_text("printf sample")
    workspace = ScriptWorkspace.host(tmp_path, tmp_path)
    assert not assess_shell(command, "bash", workspace).local_scripts
    [verified] = assess_shell("cd sub && true && bash fixture.sh", "bash", workspace).local_scripts
    assert verified.target == tmp_path / "sub/fixture.sh"
