import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from agent.runtime import edit_diagnostics as feedback
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.type_checkers import Diagnostic, FileEdit, checker_command
from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply


@pytest.mark.parametrize("language,name,dependency,old,added,rule", [
    ("python", "类型 check.py", ("shape.py", "def count(v: int) -> int:\n    return v\n"),
     'from shape import count\nold: int = "already wrong"\n', 'new = count("new issue")\n', "reportArgumentType"),
    ("typescript", "main.ts", ("shape.ts", "export function count(x: number) { return x; }\n"),
     'import { count } from "./shape";\nconst old: number = "already wrong";\n', 'const x = count("new issue");\n', "2345"),
])
def test_real_checkers_report_only_new_errors_to_the_next_model_request(
    language, name, dependency, old, added, rule, tmp_path, monkeypatch,
):
    root = tmp_path.resolve()
    if not checker_command(language, root, root):
        pytest.skip(f"{language} checker is not installed")
    monkeypatch.chdir(root)
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "1")
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(root))
    (root / name).write_text(old, encoding="utf-8")
    (root / dependency[0]).write_text(dependency[1], encoding="utf-8")
    if language == "typescript":
        (root / "tsconfig.json").write_text('{"compilerOptions":{"strict":true}}')
    changed = "\n" + old + added
    model = ScriptedLLM([calls(("edit", "edit_file", {"path": name, "old": old, "new": changed}))])
    agent = agent_with(registry, model)
    reply(agent)
    observed = next(m for m in model.calls[1][0] if m.get("tool_call_id") == "edit")["content"]
    issues = json.loads(observed.split("[New type errors in this edit]\n")[1])
    assert [(i["code"], i["line"], i["path"]) for i in issues] == [(rule, 4, name)]
    assert (root / name).read_text() == changed
    assert not any("[New type errors in this edit]" in str(m) for m in agent.context.messages)


def test_comparison_counts_identical_errors_after_inserting_lines():
    edit = FileEdit(Path("a.ts"), "a\nbad\nz\n", "new\na\nbad\nbad\nz\n", "sha")
    def issue(line):
        return Diagnostic(line, 3, "2345", "argument incompatible")
    assert feedback.new_errors(edit, [issue(2)], [issue(3), issue(4)]) == [issue(4)]


@pytest.mark.parametrize("language,filename,config,options,before,after", [
    ("python", "main.py", "pyrightconfig.json", {"reportAssignmentType": "none"}, "x: int = 1", 'x: int = "text"'),
    ("typescript", "main.ts", "tsconfig.json", {"compilerOptions": {"strictNullChecks": False}},
     'const x: string = "ok"', "const x: string = null"),
])
def test_nested_project_configuration_suppresses_disabled_rules(tmp_path, monkeypatch, language,
                                                              filename, config, options, before, after):
    root = tmp_path.resolve()
    package = root / "package"
    package.mkdir()
    if not checker_command(language, package, root):
        pytest.skip(f"{language} is not installed")
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "true")
    (root / config).write_text(json.dumps({"typeCheckingMode": "strict"} if language == "python" else
                                          {"compilerOptions": {"strictNullChecks": True}}))
    (package / config).write_text(json.dumps(options))
    (package / filename).write_text(before)
    native_check = feedback.check_versions
    observed = []

    async def record_native(language, project, workspace, edits):
        answer = await native_check(language, project, workspace, edits)
        observed.append((project, answer))
        return answer

    monkeypatch.setattr(feedback, "check_versions", record_native)

    async def scenario():
        checks = feedback.EditDiagnostics()
        registry = ToolRegistry()
        register_file_tools(registry, workdir=str(root))
        with feedback.edit_scope(checks, "nested"):
            result = await registry.execute("edit_file", {"path": "package/" + filename, "old": before, "new": after})
        assert not result["error"] and checks.pending
        assert await checks.feedback() == []
        assert observed == [(package, ({package / filename: []}, {package / filename: []}))]
        await checks.close()

    asyncio.run(scenario())


def test_multifile_patch_checks_the_whole_pre_edit_overlay_and_ignores_dry_runs(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    if not checker_command("typescript", root, root):
        pytest.skip("TypeScript is not installed")
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "1")
    (root / "tsconfig.json").write_text('{"compilerOptions":{"strict":true}}')
    (root / "lib.ts").write_text("export const data = 1;\n")
    (root / "main.ts").write_text('import {data} from "./lib";\nconst count: number = data;\n')
    patch = """*** Begin Patch
*** Update File: lib.ts
@@
-export const data = 1;
+export const data = "one";
*** Update File: main.ts
@@
 import {data} from "./lib";
+// measured
 const count: number = data;
*** End Patch"""

    async def scenario():
        registry = ToolRegistry()
        register_file_tools(registry, workdir=str(root))
        turn = feedback.EditDiagnostics()
        with feedback.edit_scope(turn, "preview"):
            preview = await registry.execute("apply_patch", {"patch": patch, "dry_run": True})
        assert not preview["error"] and not turn.pending
        with feedback.edit_scope(turn, "patch"):
            applied = await registry.execute("apply_patch", {"patch": patch})
        assert not applied["error"] and json.loads(applied["output"])["status"] == "applied"
        [notice] = await turn.feedback()
        assert notice["tool_call_id"] == "patch"
        issues = json.loads(notice["content"].split("\n", 1)[1])
        assert [(i["path"], i["code"], i["line"]) for i in issues] == [("main.ts", "2322", 3)]
        assert feedback.current_notes([notice]) == {"patch": notice["content"]}
        (root / "lib.ts").write_text("export const data = 1;\n")
        assert not feedback.current_notes([notice])
        await turn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["second_edit", "external_edit", "cancel", "untrusted", "missing"])
def test_late_or_unavailable_checks_do_not_change_write_receipts_or_leak_into_another_turn(mode, tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "0" if mode == "untrusted" else "1")
    monkeypatch.delenv("ASTRA_TRUSTED_PROJECTS", raising=False)

    async def scenario():
        registry = ToolRegistry()
        register_file_tools(registry, workdir=str(root))
        entered, release = asyncio.Event(), asyncio.Event()
        checked = []

        async def checker(language, project, workspace, edits):
            path = edits[0].path
            checked.append(path)
            entered.set()
            await release.wait()
            if mode == "missing":
                return None
            issues = [Diagnostic(1, 1, "E1", "bad")] if "bad" in edits[0].after else []
            return {path: []}, {path: issues}

        monkeypatch.setattr(feedback, "check_versions", checker)
        turn = feedback.EditDiagnostics()
        path = root / "m.py"
        with feedback.edit_scope(turn, "first"):
            write = await registry.execute("write_file", {"path": "m.py", "content": "# bad"})
        assert not write["error"] and json.loads(write["output"])["sha256"] == hashlib.sha256(b"# bad").hexdigest()
        if mode != "untrusted":
            await asyncio.wait_for(entered.wait(), 2)
        if mode == "second_edit":
            with feedback.edit_scope(turn, "second"):
                edited = await registry.execute("edit_file", {"path": "m.py", "old": "bad", "new": "fixed"})
                assert not edited["error"]
        elif mode == "external_edit":
            path.write_text("external")
        elif mode == "cancel":
            await turn.close()
        release.set()
        assert await turn.feedback() == []
        assert await feedback.EditDiagnostics().feedback() == []
        assert bool(checked) == (mode != "untrusted")
        await turn.close()

    asyncio.run(scenario())
