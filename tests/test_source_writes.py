"""A shell or Python write is refused only when it lands on a source file inside the workspace."""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from agent.runtime.react import ReActAgent
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.local import LocalSandbox

LLM = SimpleNamespace(config=SimpleNamespace(model="fake", capabilities=frozenset()))


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / "workspace"
    (folder / "agent").mkdir(parents=True)
    (folder / "tests").mkdir()
    (tmp_path / "outside").mkdir()
    return folder


def call(workspace, name, source, **options):
    """Send one call through the agent; returns its result and whether the tool ran."""
    ran = []
    registry = ToolRegistry()
    field = "code" if name == "execute_python" else "command"

    async def execute(**arguments):
        ran.append(arguments[field])
        return "done"

    registry.register(ToolDef(name, "test execution", {"type": "object"}, execute, risk="execute", group="code"))
    agent = ReActAgent("agent", LLM, registry, system_prompt="base")  # type: ignore[arg-type]
    agent._sandbox = SimpleNamespace(workdir=str(workspace))
    result = asyncio.run(agent._execute_tool_call({
        "id": "call", "name": name, "arguments": json.dumps({field: source, **options}),
    }))
    return result, ran == [source]


@pytest.mark.parametrize("command", [
    "cat > {outside}/probe.py <<'EOF'\nprint(1)\nEOF\npython3 {outside}/probe.py",
    "cd {outside} && cat > probe.py <<'EOF'\nprint(1)\nEOF",
    "cd {outside}; echo 1 > probe.py",
    "bash -lc 'cd {outside} && echo 1 > probe.py'",
    "echo 1 > ../outside/probe.ts",
    "S=$(mktemp -d)\ncat > \"$S/probe.py\" <<'EOF'\nprint(1)\nEOF",
    "sed -i.bak 's/a/b/' {outside}/probe.py",
    "git -C {outside} apply fix.patch",
    "cd {outside} && git apply fix.patch",
    "python3 -c \"open('{outside}/probe.py', 'w').write('1')\"",
    "Set-Content -LiteralPath {outside}/probe.py -Value 1",
    # A script whose text would write into the workspace is only text here.
    "cat > {outside}/probe.py <<'EOF'\nopen('agent/x.py', 'w')\nEOF",
])
def test_a_shell_write_outside_the_workspace_runs(workspace, command):
    result, ran = call(workspace, "execute_shell", command.format(outside=(workspace.parent / "outside").as_posix()))
    assert ran and not result["error"]


@pytest.mark.parametrize("command", [
    "pytest -q > tests/report.txt",
    "pytest tests/test_probe.py 2>&1 | tail -5",
    "node -e 'load(args => ({path: resolve(root, args.path + \".ts\")}))'",
    "echo 'run > agent/probe.py'",
    "sed -i.bak 's#agent/a.py#b#' notes.md",
    "sed -n 1,20p agent/probe.py",
    "git apply --check fix.patch",
    "git apply --cached fix.patch",
    "git apply --stat fix.patch",
])
def test_a_command_that_writes_no_source_file_runs(workspace, command):
    result, ran = call(workspace, "execute_shell", command)
    assert ran and not result["error"]


@pytest.mark.parametrize(("command", "target"), [
    ("echo 1 > agent/probe.py", "agent/probe.py"),
    ("cat >> {workspace}/tests/test_probe.py <<'EOF'\n1\nEOF", "tests/test_probe.py"),
    ("cd {outside} && echo 1 > {workspace}/probe.tsx", "probe.tsx"),
    ("cd agent && echo 1 > probe.py", "agent/probe.py"),
    ("bash -lc 'echo 1 > agent/probe.py'", "agent/probe.py"),
    ("sed -i.bak 's/a/b/' agent/probe.py", "agent/probe.py"),
    ("python3 - <<'EOF'\nopen('agent/probe.py', 'w').write('1')\nEOF", "agent/probe.py"),
    ("git apply fix.patch", "<paths selected by git apply>"),
])
def test_a_shell_write_to_workspace_source_is_refused_by_name(workspace, command, target):
    result, ran = call(workspace, "execute_shell", command.format(
        workspace=workspace.as_posix(), outside=(workspace.parent / "outside").as_posix()))
    assert not ran
    assert result["error_type"] == "source_mutation_requires_file_tool"
    assert result["details"]["targets"] == [target]


def test_a_path_in_the_platform_s_own_spelling_keeps_its_hidden_folder(workspace):
    result, ran = call(workspace, "execute_shell", f"echo 1 > {workspace / '.tmp' / 'probe.py'}")
    assert not ran and result["details"]["targets"] == [".tmp/probe.py"]


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a privilege on Windows")
def test_a_link_outside_that_leads_into_the_workspace_counts_as_inside(workspace):
    link = workspace.parent / "outside" / "link"
    link.symlink_to(workspace / "agent", target_is_directory=True)
    result, ran = call(workspace, "execute_shell", f"echo 1 > {link}/probe.py")
    assert not ran and result["details"]["targets"] == ["agent/probe.py"]


@pytest.mark.parametrize("code", [
    "open('{outside}/probe.py', 'w').write('1')",
    "import os\nOUT = '{outside}'\nopen(os.path.join(OUT, 'probe.py'), 'w').write('1')",
    "from pathlib import Path\nout = Path('{outside}')\n(out / 'probe.py').write_text('1')",
    "import os\nos.chdir('{outside}')\nopen('probe.py', 'w').write('1')",
    "import os\nfor name in names:\n    open(os.path.join(base, name, 'probe.py'), 'w').write('1')",
    "text = open('agent/probe.py').read()\nopen('report.txt', 'w').write(text)",
])
def test_a_python_write_that_is_not_workspace_source_runs(workspace, code):
    result, ran = call(workspace, "execute_python", code.format(outside=(workspace.parent / "outside").as_posix()))
    assert ran and not result["error"]


@pytest.mark.parametrize("code", [
    "open('agent/probe.py', mode='a').write('1')",
    "from pathlib import Path\nROOT = Path('agent')\n(ROOT / 'probe.py').write_text('1')",
    "import os\nopen(os.path.join('{workspace}', 'agent', 'probe.py'), 'w').write('1')",
])
def test_a_python_write_to_workspace_source_is_refused_by_name(workspace, code):
    result, ran = call(workspace, "execute_python", code.format(workspace=workspace.as_posix()))
    assert not ran
    assert result["details"]["targets"] == ["agent/probe.py"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell command")
def test_the_real_shell_tool_writes_a_scratch_script_outside_and_none_inside(workspace):
    registry = ToolRegistry()
    sandbox = LocalSandbox(workdir=str(workspace))
    register_code_tools(registry, sandbox)
    registry.set_approval_handler(lambda _request: asyncio.sleep(0, result="once"))
    agent = ReActAgent("agent", LLM, registry, system_prompt="base")  # type: ignore[arg-type]
    agent._sandbox = sandbox
    outside = workspace.parent / "outside" / "probe.py"

    def shell(command):
        return asyncio.run(agent._execute_tool_call({
            "id": command, "name": "execute_shell", "arguments": json.dumps({"command": command}),
        }))

    written = shell(f"cat > {outside} <<'EOF'\nprint('scratch ran')\nEOF\npython3 {outside}")
    assert "scratch ran" in written["output"], written
    assert outside.read_text() == "print('scratch ran')\n"

    refused = shell("echo 1 > agent/probe.py")
    assert "[SourceMutationBlocked]" in refused["error"]
    assert not (workspace / "agent" / "probe.py").exists()
