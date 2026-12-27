"""Read the actual toolchain's Git metadata and configured hook boundaries."""

from collections.abc import Callable
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


_ISOLATED_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/var/empty",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
}


_IDENTITY = r"^(user\.(name|email|useconfigonly)|(author|committer)\.(name|email))$"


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


def identity_environment(work: Path, scratch: Path) -> dict[str, str]:
    """Provide only global identity settings. A target repository keeps its own precedence."""
    where = ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SystemRoot")
    try:
        git = git_executable()
        if sys.platform == "darwin" and git == "/usr/bin/git" and not any((p / ".git").exists() for p in (work, *work.parents)):
            return {}  # without developer tools this name opens the installer
        listed = subprocess.run(
            [git, "-C", str(work), "config", "--global", "--includes", "--null", "--get-regexp", _IDENTITY],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env={**{k: os.environ[k] for k in where if k in os.environ}, "PATH": "/usr/bin:/bin"},
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if listed.returncode or not listed.stdout.endswith(b"\0"):
        return {}
    values: dict[str, str | None] = {}
    for item in os.fsdecode(listed.stdout).split("\0")[:-1]:
        name, given, value = item.partition("\n")
        if not re.fullmatch(_IDENTITY, name):
            return {}
        values[name] = value if given else None  # the last one wins, as in Git
    if not values:
        return {}
    lines = []
    for name, value in values.items():
        section, key = name.split(".")
        quoted = ""  # preserve a bare user.useConfigOnly
        if value is not None:
            escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
            quoted = f' = "{escaped}"'
        lines.append(f"[{section}]\n\t{key}{quoted}\n")
    path = scratch / "git-identity"
    try:
        with path.open("xb") as config:
            config.write(os.fsencode("".join(lines)))
    except OSError:
        return {}
    return {"GIT_CONFIG_GLOBAL": str(path)}


def local_git_command(directory: Path):
    """Use the system Git with local objects, no hooks and no ambient user configuration."""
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
    return command, env


def delegate_command(directory: Path):
    """A worktree checkout must also exclude project filters."""
    command, env = local_git_command(directory)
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
        stdin=subprocess.DEVNULL,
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
        stdin=subprocess.DEVNULL,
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


def path_stamp(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def git_input_stamps(paths: tuple[Path, ...]) -> dict[Path, tuple[int, int, int, int] | None]:
    dotgit, gitdir, common, *_ = paths
    inputs = {
        *(p / name for p in {gitdir, common} for name in ("config", "config.worktree", "commondir", "gitdir")),
        common / "worktrees",
    }
    if dotgit.is_file() or dotgit.is_symlink():
        inputs.add(dotgit)
    return {path: path_stamp(path) for path in inputs}


def verify_hidden_checkout(work: Path, common: Path, watched) -> bool:
    """Validate a standard linked checkout already listed by Git.

    Hidden checkouts contribute no read roots or hook paths. Check the two
    pointers and common directory directly. Let Git handle alternate layouts.
    """
    marker = work / ".git"
    registry = common / "worktrees"
    observed = {}

    def pointer(path):
        if sys.platform != "darwin":
            return b""
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_size > 4096:
            return b""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            value = os.read(fd, 4097)
            current = os.fstat(fd)
        finally:
            os.close(fd)
        stamp = (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns)
        if not os.path.samestat(before, current) or path_stamp(path) != stamp or len(value) != current.st_size:
            return b""
        observed[path] = stamp
        return value

    try:
        line = pointer(marker)
        if not line.startswith(b"gitdir: ") or not line.endswith(b"\n"):
            return False
        directory = Path(os.fsdecode(line[8:-1]))
        if (directory.parent != registry or directory.name in {".", ".."}
                or line != b"gitdir: " + os.fsencode(directory) + b"\n"
                or not stat.S_ISDIR(registry.lstat().st_mode)
                or not stat.S_ISDIR(directory.lstat().st_mode)
                or pointer(directory / "commondir") != b"../..\n"
                or pointer(directory / "gitdir") != os.fsencode(marker) + b"\n"
                or not stat.S_ISREG((directory / "HEAD").lstat().st_mode)):
            return False
    except (OSError, ValueError):
        return False
    if watched is not None:
        for path, stamp in {**git_input_stamps((marker, directory, common)), **observed}.items():
            watched.setdefault(path, stamp)
    return True


def git_worktrees(work: Path, path_from_git: Callable[[str], Path] = Path) -> tuple[Path, ...]:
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
            path = path_from_git(os.fsdecode(first.removeprefix(b"worktree ")))
            if not path.is_absolute():
                raise ValueError("Native Git worktree registry contains a relative directory")
            paths.append(path)
    return tuple(paths)
