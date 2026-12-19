"""Small local queries with fixed argv. Eligibility is never an approval decision."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
from typing import Any

from agent.sandbox.local import LocalSandbox
from agent.sandbox.native_git import git_executable

# Exact forms only. No revisions supplied by callers, shell parsing, aliases
# or external helpers. Worktree status/diff can invoke clean filters.
_GIT = {
    "git --version", "git version", "git branch --show-current",
    "git rev-parse --show-toplevel", "git rev-parse --is-inside-work-tree",
    "git rev-parse HEAD", "git rev-parse --short HEAD", "git rev-parse --abbrev-ref HEAD",
    "git log -1 --oneline",
    "git rev-parse --git-dir", "git rev-parse --is-shallow-repository",
    "git rev-parse --show-prefix",
}
# Keep the ordinary Git configuration for submodule recursion and path formatting.
_EXCLUSIVE = frozenset({
    "git ls-files", "git ls-files --cached",
    "git status --short", "git status -s", "git status --porcelain", "git status --porcelain=v1",
    "git diff --stat", "git diff --name-only", "git diff --name-status", "git diff --shortstat",
})
# Only plain words and relative components. Exclude options, pathspec
# operators, parent traversal, alternate drives, shell expansion and globs.
_PATH = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}"
_SEARCH = re.compile(
    rf"git (?:ls-files|grep -n [a-zA-Z0-9_]{{1,96}}) -- {_PATH}(?:/{_PATH}){{0,7}}"
)


def _eligible(active: Any, args: dict, *, exclusive: bool) -> bool:
    if (type(active) is not LocalSandbox or not isinstance(args, dict)
            or args.keys() - {"command", "environment", "background", "reason", "unsandboxed"}
            or args.get("background") or args.get("unsandboxed")):
        return False
    command = args.get("command")
    windows = os.name == "nt"
    if not isinstance(command, str) or args.get("environment", "auto") not in ("auto", "windows" if windows else "posix"):
        return False
    if exclusive:
        if command not in _EXCLUSIVE and not _SEARCH.fullmatch(command):
            return False
        # Unlike the fixed-argv path, the ordinary shell inherits Git's
        # configuration. Only transport credentials are irrelevant here.
        count = os.environ.get("GIT_CONFIG_COUNT", "0")
        if not re.fullmatch(r"[0-9]{1,3}", count) or any(
            not os.environ.get(f"GIT_CONFIG_KEY_{i}", "").lower().startswith(("credential.", "http."))
            for i in range(int(count))
        ):
            return False
    elif command == ("cd" if windows else "pwd"):
        return True
    elif command not in _GIT:
        return False
    if any(os.environ.get(k) for k in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS", "GIT_EXTERNAL_DIFF",
    )):
        return False
    try:
        found = shutil.which("git")
        return bool(found and os.path.samefile(found, git_executable()))
    except OSError:
        return False


def eligible(active: Any, args: dict) -> bool:
    return _eligible(active, args, exclusive=False)


def local_exclusive(active: Any, args: dict) -> bool:
    """Use the ordinary approved shell under the backend's process manager."""
    return _eligible(active, args, exclusive=True)


async def run(active: LocalSandbox, command: str) -> dict:
    """Called only after the normal policy, approval and host receipt recheck."""
    if command in ("pwd", "cd"):
        raw = (str(Path(active.workdir).resolve()) + os.linesep).encode()
        output, error = active._decode_limited(raw, b"")
        return {"output": output, "error": error, "exit_code": 0,
                "environment": "windows" if os.name == "nt" else "posix"}
    git = git_executable()
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
    env.update(PATH=str(Path(git).parent), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    argv = command.split()[1:]
    return await active._execute_query(
        [git, "--no-pager", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
         "-c", "submodule.recurse=false", "-c", "log.showSignature=false", "-c", "color.ui=false", *argv], env)
