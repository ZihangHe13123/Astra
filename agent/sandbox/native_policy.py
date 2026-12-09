"""Immutable host path inventory shared by the native execution backends."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from agent.runtime.paths import sessions_dir, state_dir
from agent.runtime.protected_files import INSTRUCTION_NAMES, PROJECT_CONFIG_FILES, PROJECT_RULE_DIRS, installation_paths

from .native_ports import configured_ports

PRIVATE_HOME = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/gh",
    ".kube",
    ".docker",
    ".netrc",
    ".pypirc",
    ".npmrc",
    ".git-credentials",
    ".config/git/credentials",
    ".config/pip",
    ".config/gcloud",
    ".azure",
    ".config/uv/credentials",
    ".cargo/credentials.toml",
    ".codex/auth.json",
    ".claude/.credentials.json",
)


def _paths(names):
    return tuple(sorted({str(p) for name in names for p in (Path(name).absolute(), Path(name).resolve())}))


def _project_boundaries(roots, omitted, git_paths):
    """Account for links, protected parents and nested repositories in every writable root."""
    protected, private_aliases = set(), set()
    config_paths = PROJECT_CONFIG_FILES | PROJECT_RULE_DIRS
    pending = list(roots)
    visited = set()
    inspected = 0
    while pending:
        folder = pending.pop()
        if folder in visited or folder in omitted:
            continue
        visited.add(folder)
        with os.scandir(folder) as entries:
            for entry in entries:
                inspected += 1
                if inspected > 500_000:
                    raise ValueError("Native workspace exceeds the protected-path inventory budget")
                path = Path(entry.path)
                name = entry.name.casefold()
                if name == ".git":
                    _, metadata = git_paths(folder)
                    protected.update((path, *metadata))
                    continue
                if entry.is_symlink():
                    # Also bind protected descendants when the configuration directory is itself a link.
                    for owner, leaf in config_paths:
                        if owner == name:
                            protected.add((path / leaf).resolve())
                    if any(p in protected for p in path.parents):
                        protected.add(path.resolve())
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif not entry.is_file(follow_symlinks=False) or entry.stat(follow_symlinks=False).st_nlink > 1:
                    # The other name can be a private file outside every permitted read root.
                    private_aliases.add(path)
                if name in INSTRUCTION_NAMES or (folder.name.casefold(), name) in config_paths:
                    protected.update((path, path.resolve()))
    return protected, private_aliases


@dataclass(frozen=True)
class NativeSandboxPolicy:
    version: int
    system: str
    workspace: str
    root_identities: tuple[tuple[str, int, int], ...]
    writable: tuple[str, ...]
    readable: tuple[str, ...]
    private: tuple[str, ...]
    readonly: tuple[str, ...]
    fixed_entries: tuple[str, ...]
    control: str
    ports: tuple[int, ...]
    network_reason: str = ""
    backend: str = "seatbelt"
    distro: str = ""
    guest_workspace: str = ""
    guest_roots: tuple[tuple[str, str], ...] = ()
    launch_identity: str = ""

    @property
    def digest(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()

    @classmethod
    def build(cls, workdir, control: Path, *, workspace_only=False, backend="seatbelt", distro=""):
        from agent.cli.model_preferences import model_settings_path
        from agent.runtime.tools.files import FilesystemPolicy

        if backend == "seatbelt":
            from .native_seatbelt import LAUNCHER, SYSTEM_READ

            if sys.platform != "darwin" or not os.access(LAUNCHER, os.X_OK):
                raise ValueError("Native requires macOS and /usr/bin/sandbox-exec")
            system_dirs = SYSTEM_READ
        elif backend == "bwrap" and sys.platform == "linux":
            system_dirs = ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/dev", "/etc", "/sys", "/proc", "/run")
        elif backend == "wsl2-bwrap" and sys.platform == "win32":
            from .native_linux import _windows_directory, validate_windows_root

            validate_windows_root(workdir, distro)
            system_dirs = (str(_windows_directory()),)
        else:
            raise ValueError("Unsupported Native execution platform")
        root = Path(workdir).resolve(strict=True)
        settings = model_settings_path()
        config = json.loads(settings.read_text(encoding="utf-8-sig")) if settings.exists() else {}
        extras = config.get("native_sandbox", {}).get("extra_writable_paths", [])
        if not isinstance(extras, list) or any(
            not isinstance(p, str) or not Path(p).expanduser().is_absolute() for p in extras
        ):
            raise ValueError("Native extra_writable_paths must contain absolute directories")
        if workspace_only:
            extras = []
        roots = {root, *(Path(p).expanduser().resolve(strict=True) for p in extras)}
        control = control.resolve(strict=True)
        if any(
            not p.is_dir()
            or control.is_relative_to(p)
            or p.is_relative_to(control)
            or Path.home().resolve().is_relative_to(p)
            or any(Path(s).is_relative_to(p) or p.is_relative_to(s) for s in system_dirs)
            for p in roots
        ):
            raise ValueError("Native write roots overlap a host control, system or home directory")
        fs = FilesystemPolicy.load(str(root))
        private = {
            control,
            state_dir(),
            sessions_dir(),
            *(Path.home() / p for p in PRIVATE_HOME),
            *installation_paths(fs.config_path),
            root / ".astra" / "processes",
            root / ".astra" / "process-output",
            root / ".astra" / "mcp.json",
        }
        for name in ("AGENT_MCP_CONFIG", "ASTRA_ENV_FILE", "AGENT_SETTINGS_PATH", "ASTRA_APPROVAL_DB"):
            if value := os.getenv(name):
                private.add(root / Path(value).expanduser())
        for name in (
            "AWS_SHARED_CREDENTIALS_FILE",
            "AWS_CONFIG_FILE",
            "GNUPGHOME",
            "DOCKER_CONFIG",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "NPM_CONFIG_USERCONFIG",
            "GIT_CONFIG_GLOBAL",
            "GH_CONFIG_DIR",
        ):
            if value := os.getenv(name):
                private.add(root / Path(value).expanduser())
        private.update(root / Path(p).expanduser() for p in os.getenv("KUBECONFIG", "").split(os.pathsep) if p)
        for p in tuple(private):
            if p.suffix == ".db":
                private.update(Path(str(p) + s) for s in ("-wal", "-shm", "-journal"))
        runtime = {Path(sys.prefix), Path(sys.base_prefix), Path(__file__).resolve().parents[1]}
        if backend == "wsl2-bwrap":
            from .native_linux import wsl_git_paths

            def read_git(work):
                return wsl_git_paths(work, distro)
        else:
            from .native_git import git_paths as read_git
        git_reads, git = set(), set()
        for r in roots:
            reads, exclusions = read_git(r)
            git_reads.update(reads)
            git.update(exclusions)
        private.update(r / name for r in roots for name in (".netrc", ".pypirc", ".npmrc"))
        private_names = _paths(private)
        if any(r.is_relative_to(Path(p)) for r in roots for p in private_names):
            raise ValueError("A Native workspace is inside a private credential or control directory")
        protected, aliases = _project_boundaries(
            roots, {Path(p).resolve() for p in (*runtime, *git, *private)}, read_git
        )
        private_names = _paths((*private, *aliases))
        fixed = set()
        readonly = _paths((*runtime, *git, *protected))
        for p in (*map(Path, readonly), *map(Path, private_names), *roots):
            fixed.update(a for a in (p, *p.parents) if any(a.is_relative_to(r) for r in roots))
        identities = []
        for path in sorted({*roots, control, *runtime, *git}):
            try:
                info = path.stat()
            except FileNotFoundError:
                continue  # hooks can be configured before the directory is created
            identities.append((str(path), info.st_dev, info.st_ino))
        return cls(
            1,
            platform.release(),
            str(root),
            tuple(identities),
            _paths(roots),
            tuple(sorted(set(_paths((*(runtime if backend != "wsl2-bwrap" else ()), *roots))) | git_reads)),
            private_names,
            readonly,
            _paths(fixed),
            str(control),
            configured_ports() if backend == "seatbelt" else (),
            backend=backend,
            distro=distro,
        )
