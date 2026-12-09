"""Read the actual toolchain's Git metadata and configured hook boundaries."""

import os
from pathlib import Path
import subprocess
import sys


_ISOLATED_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/var/empty",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
}


def git_executable():
    if os.name == "nt":
        for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            folder = os.environ.get(variable)
            if folder:
                git = Path(folder) / "Git" / "cmd" / "git.exe"
                if git.is_file():
                    return str(git)
        raise FileNotFoundError("No system Git installation is available.")
    installed = Path("/Library/Developer/CommandLineTools/usr/bin/git")
    return str(installed) if sys.platform == "darwin" and installed.is_file() else "/usr/bin/git"


def delegate_command(directory: Path):
    """Do not run project filters, credential helpers, hooks or ambient user Git configuration in the host."""
    git = git_executable()
    command = [
        git,
        "-C",
        str(directory),
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "submodule.recurse=false",
    ]
    env = {
        **_ISOLATED_GIT_ENV,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0",
    }
    config = subprocess.run(
        [*command, "config", "--name-only", "--get-regexp", r"^filter\..*\.(smudge|clean|process|required)$"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
    )
    if config.returncode != 1:
        raise ValueError("Native Delegate cannot verify Git checkout filters")
    return command, env


def git_paths(work: Path):
    dotgit = next((p / ".git" for p in (work, *work.parents) if (p / ".git").exists()), None)
    if dotgit is None:
        return (), ()
    # rev-parse only reads repository metadata. Ignore user configuration and aliases.
    git = git_executable()
    result = subprocess.run(
        [
            git,
            "-C",
            str(work),
            "rev-parse",
            "--path-format=absolute",
            "--absolute-git-dir",
            "--git-common-dir",
            "--git-path",
            "hooks",
        ],
        capture_output=True,
        text=True,
        env=_ISOLATED_GIT_ENV,
        timeout=5,
        check=True,
    )
    lines = result.stdout.splitlines()
    if len(lines) != 3 or any(not Path(p).is_absolute() for p in lines):
        raise ValueError("Cannot identify Native Git metadata and hooks")
    gitdir, common, hooks = (
        Path(lines[0]).resolve(strict=True),
        Path(lines[1]).resolve(strict=True),
        Path(lines[2]).resolve(),
    )
    if gitdir != dotgit.resolve() and (
        not dotgit.is_file()
        or gitdir.parent != common / "worktrees"
        or (gitdir / (gitdir / "gitdir").read_text().rstrip()).resolve(strict=True) != dotgit.resolve(strict=True)
    ):
        raise ValueError("Cannot verify this external Native Git directory")
    # A repository-selected hooks path is a write exclusion, never an extra read root.
    # Keep host-global config discovery separate from the child's isolated Git environment.
    hook_env = {k: os.environ[k] for k in ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL") if k in os.environ}
    extra = subprocess.run(
        [git, "-C", str(work), "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
        capture_output=True,
        text=True,
        env={**hook_env, "PATH": "/usr/bin:/bin"},
        timeout=5,
        check=True,
    ).stdout.rstrip("\n")
    if not Path(extra).is_absolute():
        raise ValueError("Cannot identify the effective Git hooks directory")
    members = (
        "HEAD",
        "config",
        "config.worktree",
        "index",
        "commondir",
        "gitdir",
        "packed-refs",
        "objects",
        "refs",
        "shallow",
        "info",
        "logs",
        "sharedindex",
        "reftable",
        "worktrees",
    )
    reads = {str(folder / member) for folder in (common, gitdir) for member in members}
    return reads, (dotgit, gitdir, common, hooks, Path(extra))


def git_worktrees(work: Path) -> tuple[Path, ...]:
    """Read registered checkout paths from the repository's Git registry."""
    result = subprocess.run(
        [git_executable(), "-C", str(work), "worktree", "list", "--porcelain", "-z"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=_ISOLATED_GIT_ENV,
        timeout=5,
        check=True,
    )
    paths = []
    for record in result.stdout.rstrip(b"\0").split(b"\0\0"):
        first, *fields = record.split(b"\0")
        if not first.startswith(b"worktree "):
            raise ValueError("Cannot read the Native Git worktree registry")
        if b"bare" not in fields:
            path = Path(os.fsdecode(first.removeprefix(b"worktree ")))
            if not path.is_absolute():
                raise ValueError("Native Git worktree registry contains a relative directory")
            paths.append(path)
    return tuple(paths)
