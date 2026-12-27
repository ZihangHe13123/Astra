"""Verify runnable backend resources in the actual desktop payload."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tomllib

import pytest


@pytest.fixture
def copied_backend(tmp_path):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("desktop_packager", root / "scripts/package_desktop.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = tmp_path / "backend"
    module.copy_backend(root, target)
    home = tmp_path / "home"
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR"}}
    env.update(PYTHONPATH=str(target), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               ASTRA_HOME=str(home), ASTRA_ENV_FILE=str(home / ".env"),
               HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home), APPDATA=str(home),
               AGENT_SESSION_DIR=str(home / "sessions"), AGENT_LOG_DIR=str(home / "logs"))
    return module, target, env


def test_copied_backend_imports_without_source_checkout(copied_backend):
    module, target, env = copied_backend
    module.verify_quickjs(Path(sys.executable), target, Path(sysconfig.get_path("platlib")))
    result = subprocess.run(
        [sys.executable, "-c",
         "from pathlib import Path; import agent.cli.backend, agent.ui.queries; "
         "from agent.runtime.card_skill import card_skill_content; "
         "assert Path(agent.cli.backend.__file__).is_relative_to(Path.cwd()); "
         "assert 'interactive-cards' in card_skill_content()"],
        cwd=target, env=env, text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_copied_backend_checks_emoji_before_shell_approval(copied_backend):
    _, target, env = copied_backend
    script = r"""
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.unicode_guard import emoji_sequences, find_hidden_unicode
from agent.sandbox.local import LocalSandbox

async def scenario():
    emoji = ("\u2764\ufe0f", "\u2714\ufe0f", "\u26a0\ufe0f")
    assert all(value in emoji_sequences() for value in emoji)
    assert not find_hidden_unicode("".join(emoji))
    assert find_hidden_unicode("x\ufe0f")
    cards = []
    async def deny(card):
        cards.append(card)
        return "deny"
    registry = ToolRegistry()
    registry.set_approval_handler(deny)
    work = Path.cwd().parent / "project"
    work.mkdir()
    sandbox = LocalSandbox(workdir=str(work))
    register_code_tools(registry, sandbox)
    try:
        command = "echo happy" + emoji[0] + " > card.txt"
        result = await registry.execute("execute_shell", {"command": command})
        assert result.get("code") == "approval_denied", result
        assert [card["kind"] for card in cards] == ["host_execution"]
        assert not (work / "card.txt").exists()
    finally:
        await sandbox.close()

asyncio.run(scenario())
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script], cwd=target,
                            env=env, text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    root = Path(__file__).resolve().parents[1]
    wheel = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["tool"]["hatch"]["build"]["targets"]["wheel"]
    data = Path("ui-core/src/data")
    for resource in ("approval-emoji-16.json", "UNICODE-LICENSE.txt"):
        assert (data / resource).as_posix() in wheel["force-include"]
        assert (target / data / resource).read_bytes() == (root / data / resource).read_bytes()
