"""Build a Native execution policy from the current workspace and installation."""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import platform
import stat
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from agent.runtime.paths import sessions_dir, state_dir, state_path

from .native_git import git_input_stamps, path_stamp, verify_hidden_checkout
from .native_toolchain import NativeTool, discover

_STATE_FILES = ("settings.json", "approvals.db", "filesystem.json", "grant-ledger.json",
                "grants.json", "tool-policy.env", ".env")
INSTRUCTION_NAMES = {"agents.md", "agents.override.md", "claude.md", "claude.local.md", ".cursorrules",
          ".windsurfrules", "gemini.md"}
PROJECT_CONFIG_FILES = {(".astra", "hooks.json"), (".astra", "mcp.json"), (".claude", "settings.json"),
           (".claude", "settings.local.json"), (".github", "copilot-instructions.md")}


PROJECT_RULE_DIRS = {(".astra", "rules"), (".agents", "rules"), (".cursor", "rules")}


def installation_paths(*extra: Path, home: Path | None = None) -> tuple[Path, ...]:
    from agent.cli.model_preferences import PROJECT_ROOT, model_settings_path
    from agent.runtime.approval_inbox import approval_db_path
    from agent.runtime.paths import env_file

    root = state_dir() if home is None else home
    return (*(root / name for name in _STATE_FILES), model_settings_path(), approval_db_path(),
            env_file(PROJECT_ROOT), Path(os.getenv("AGENT_MCP_CONFIG") or ".astra/mcp.json").expanduser(), *extra)


_INVENTORY_LIMIT = 500_000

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

_PRIVATE_ENV = (
    "AGENT_MEMORY_PATH", "AGENT_EVENT_DB", "ASTRA_EVENT_DB", "AGENT_TASK_DB", "AGENT_LEARNING_PATH",
    "AGENT_LOG_DIR", "AGENT_SKILLS_PATH", "AGENT_MCP_CONFIG", "ASTRA_ENV_FILE", "AGENT_SETTINGS_PATH", "ASTRA_APPROVAL_DB",
    "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "GNUPGHOME", "DOCKER_CONFIG",
    "GOOGLE_APPLICATION_CREDENTIALS", "NPM_CONFIG_USERCONFIG", "GIT_CONFIG_GLOBAL", "GH_CONFIG_DIR",
)


def _settings():
    from agent.cli.model_preferences import model_settings_path

    path = model_settings_path()
    values = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    return path.resolve(), values.get("native_sandbox", {})


def _private_inputs(root: Path, control: Path) -> set[Path]:
    fs_config = Path(os.getenv("AGENT_FILESYSTEM_CONFIG") or state_path("filesystem.json")).expanduser()
    if not fs_config.is_absolute():
        fs_config = root / fs_config
    private = {
        control, state_dir(), sessions_dir(), *(Path.home() / p for p in PRIVATE_HOME),
        *installation_paths(fs_config),
        root / ".astra", root / ".sessions", root / ".env",
    }
    for name in _PRIVATE_ENV:
        if value := os.getenv(name):
            if name == "GIT_CONFIG_GLOBAL" and value == os.devnull:
                # A disabled config is the null device, which Git itself opens.
                continue
            private.add(root / Path(value).expanduser())
    private.update(root / Path(p).expanduser() for p in os.getenv("KUBECONFIG", "").split(os.pathsep) if p)
    for path in tuple(private):
        if path.suffix == ".db":
            private.update(Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))
    return private


def _input_digest(settings: Path, preferences: dict, private: tuple[str, ...]) -> str:
    return hashlib.sha256(json.dumps([str(settings), preferences, private], sort_keys=True).encode()).hexdigest()


def _paths(names):
    return tuple(sorted({str(p) for name in names for p in (Path(name).absolute(), Path(name).resolve())}))


def _display(path: Path, workspace: Path) -> str:
    return repr(str(path.relative_to(workspace) if path.is_relative_to(workspace) else path))


def directory_identity(path: Path) -> tuple[Path, int, int]:
    """Read a directory's real spelling and identity without following links."""
    physical = path.resolve(strict=True)
    info = path.lstat()
    if (
        physical != path
        or not stat.S_ISDIR(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Expected a directory reached without links")
    if sys.platform == "darwin":
        import fcntl

        # realpath can preserve the caller's spelling on case-insensitive APFS.
        fd = os.open(physical, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(fd)
            physical = Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0]))
            if not physical.is_absolute() or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("Native directory changed while opening it")
        finally:
            os.close(fd)
    return physical, info.st_dev, info.st_ino


def _within(path: Path, roots: set[Path]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _git_boundary(work, workspace, read_git, *, marker=None):
    try:
        reads, paths = read_git(work)
        if marker is not None and (not paths or not paths[0].samefile(marker)):
            raise ValueError("Git identified a different repository")
        return reads, paths
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if marker is None:
            marker = next((p / ".git" for p in (work, *work.parents) if os.path.lexists(p / ".git")), work / ".git")
        remedy = "Repair the selected repository's .git metadata"
        if marker.parent != workspace:
            remedy = ("Repair the Git metadata or hide its archive directory with "
                      "native_sandbox.hidden_paths_by_workspace in the installation settings")
        raise ValueError(f"Native cannot verify .git metadata at {_display(marker, workspace)}. {remedy}") from exc


def _configured_hidden(settings, roots: set[Path], workspace: Path) -> dict[Path, tuple[int, int]]:
    configured = settings.get("hidden_paths_by_workspace", {})
    if not isinstance(configured, dict):
        raise ValueError("Native hidden_paths_by_workspace must map absolute workspaces to relative directories")
    hidden = {}
    for key, entries in configured.items():
        base = Path(key).expanduser()
        if not base.is_absolute() or not isinstance(entries, list):
            raise ValueError("Native hidden_paths_by_workspace must map absolute workspaces to relative directories")
        if not _within(base, roots) and not any(root.is_relative_to(base) for root in roots):
            continue
        base = directory_identity(base)[0]
        for entry in entries:
            if not isinstance(entry, str) or "\0" in entry:
                raise ValueError("Native hidden archive paths must be relative directories")
            relative = Path(entry)
            if relative.anchor or not relative.parts or ".." in relative.parts:
                raise ValueError("Native hidden archive paths must be relative directories without '..'")
            path = base / relative
            try:
                directory, dev, ino = directory_identity(path)
            except (OSError, ValueError, RuntimeError) as exc:
                raise ValueError(f"Native hidden archive {_display(path, workspace)} must be an existing directory "
                                 "reached without symbolic links or junctions") from exc
            if any(root.is_relative_to(directory) for root in roots):
                raise ValueError(f"Native hidden archive {_display(directory, workspace)} overlaps a writable root")
            if _within(directory, roots):
                hidden[directory] = (dev, ino)
    return hidden


def _registered_hidden(checkouts, roots: set[Path], workspace: Path, archives: set[Path], read_git, list_worktrees, watched):
    hidden = {}
    for common, checkout in checkouts.items():
        try:
            registered = list_worktrees(checkout)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise ValueError(f"Native cannot read the Git worktree registry for {_display(checkout, workspace)}") from exc
        for path in registered:
            if _within(path, archives):
                continue
            try:
                directory, dev, ino = directory_identity(path)
            except FileNotFoundError:
                continue  # a stale registry entry with no directory exposes no files
            except (OSError, ValueError, RuntimeError) as exc:
                if _within(path, roots):
                    raise ValueError(f"Native cannot verify registered worktree {_display(path, workspace)}") from exc
                continue
            if directory == checkout or not _within(directory, roots) or _within(directory, archives):
                continue
            if any(root.is_relative_to(directory) for root in roots):
                raise ValueError(f"Native registered worktree {_display(directory, workspace)} overlaps a writable root")
            if sys.platform != "darwin" or not verify_hidden_checkout(directory, common, watched):
                _, paths = _git_boundary(directory, workspace, read_git, marker=directory / ".git")
                if not paths[2].samefile(common):
                    raise ValueError(f"Native cannot verify registered worktree {_display(directory, workspace)} "
                                     "against its Git registry")
            hidden[directory] = (dev, ino)
    return hidden


def _git_read_once(query, watched):
    """Share Git metadata within one policy build and retain its first observed stamps."""
    snapshots = {}

    def read(work):
        key = str(work)
        if key in snapshots:
            result, stamps = snapshots[key]
            if any(path_stamp(path) != stamp for path, stamp in stamps.items()):
                raise ValueError("Native Git metadata changed during policy inventory")
            return result
        result = query(work)
        _, paths = result
        if paths:
            stamps = git_input_stamps(paths)
            if watched is not None:
                for path, stamp in stamps.items():
                    watched.setdefault(path, stamp)
            for path in paths[:3]:
                if path not in stamps:
                    stamps[path] = path_stamp(path)
            snapshots[key] = result, stamps
        return result

    return read


_FILE, _DIR, _LINK = 1, 2, 5  # Darwin vtype, also used by the portable reader


def _directories(pending, omitted, visited, watched):
    if sys.platform == "darwin":
        from .native_darwin import directory_batches

        yield from directory_batches(pending, omitted, visited, watched, _INVENTORY_LIMIT)
        return
    while pending:
        item = pending.pop()
        if item[0] not in visited and item[0] not in omitted:
            visited.add(item[0])
            yield item, None, None


def _entries(folder, batch, monitored, windows_files):
    if batch is not None:
        for name, kind in batch:
            yield name, kind, False
        return
    with os.scandir(folder) as entries:
        for entry in entries:
            reparse = monitored and sys.platform == "win32" and bool(
                entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
            if entry.is_symlink():
                kind = _LINK
            elif entry.is_dir(follow_symlinks=False):
                kind = _DIR
            elif entry.is_file(follow_symlinks=False) and not (
                windows_files.multiple_links(entry.path) if windows_files else entry.stat(follow_symlinks=False).st_nlink > 1
            ):
                kind = _FILE
            else:
                kind = 0
            yield entry.name, kind, reparse


def _project_boundaries(roots: set[Path], omitted: set[Path], git_paths, workspace: Path, watched=None, inventory=None):
    """Account for links, protected parents and nested repositories in every writable root."""
    protected, private_aliases = set(), set()
    config_paths = PROJECT_CONFIG_FILES | PROJECT_RULE_DIRS
    pending: list[tuple[Path, Path | None, bool]] = [
        (root, None, inventory is not None) for root in sorted(roots, reverse=True)
    ]
    visited = set()
    inspected = 0
    counts: Counter[Path] = Counter()
    leaves = getattr(watched, "leaves", None)
    windows_files = None
    if os.name == "nt":
        from .native_windows_inventory import FileMetadata

        windows_files = FileMetadata(watched)
    active_branch = active_group = None
    for (folder, group, monitored), stamp, batch in _directories(pending, omitted, visited, watched):
        if inventory is not None and monitored and group is not None and active_group != group:
            active_group = group
            active_branch = inventory.branch(group)
        branch = active_branch if monitored else None
        listing = branch.lookup(folder, windows_files) if branch is not None else None
        if group is not None and listing is not None and inspected + len(listing) <= _INVENTORY_LIMIT:
            inspected += len(listing)
            counts[group] += len(listing)
            pending.extend((child, group, True) for child in listing.children)
            if watched is not None:
                watched[folder] = listing.stamp
            if leaves is not None and not listing.children:
                leaves[folder] = listing
            continue
        if batch is None and (watched is not None or branch is not None):
            stamp = path_stamp(folder)
        if watched is not None:
            watched[folder] = stamp
        record = branch.capture(folder, stamp, windows_files) if branch is not None else None
        root_level = group is None and folder == workspace
        default_bucket = group if group is not None else folder
        owner_name = folder.name.casefold()
        for filename, kind, reparse in _entries(folder, batch, monitored, windows_files):
            is_directory = kind == _DIR
            bucket = folder / filename if root_level and is_directory else default_bucket
            counts[bucket] += 1
            inspected += 1
            if inspected > _INVENTORY_LIMIT:
                largest = heapq.nsmallest(5, counts.items(), key=lambda item: (-item[1], item[0]))
                details = ", ".join(f"{_display(p, workspace)} ({count:,})" for p, count in largest)
                raise ValueError(
                    f"Native protected-path inventory budget exceeded ({inspected:,} inspected, "
                    f"limit {_INVENTORY_LIMIT:,}). Most entries visited before stopping: {details}. "
                    "Choose a smaller workspace or configure native_sandbox.hidden_paths_by_workspace "
                    "in the installation settings"
                )
            name = filename.casefold()
            # A junction's descendants may live outside the monitored tree.
            if reparse:
                record = None
            if name == ".git":
                record = None
                path = folder / filename
                _, metadata = _git_boundary(folder, workspace, git_paths, marker=path)
                protected.update((path, *metadata))
                continue
            if kind == _LINK:
                record = None
                path = folder / filename
                # Also bind protected descendants when the configuration directory is itself a link.
                for owner, leaf in config_paths:
                    if owner == name:
                        protected.add((path / leaf).resolve())
                if any(p in protected for p in path.parents):
                    protected.add(path.resolve())
            elif is_directory:
                child = folder / filename
                pending.append((child, bucket, monitored and not reparse))
                if record is not None:
                    record.children.append(child)
            elif kind != _FILE:
                # The other name can be a private file outside every permitted read root.
                private_aliases.add(folder / filename)
                record = None
            elif record is not None:
                record.files.append(str(folder / filename))
            if name in INSTRUCTION_NAMES or (owner_name, name) in config_paths:
                record = None
                path = folder / filename
                protected.update((path, path.resolve()))
        if branch is not None and record is not None:
            branch.listings[folder] = record
            if leaves is not None and not record.children:
                leaves[folder] = record
    if inventory is not None and not inventory.finish(visited):
        inventory.clear()
        if leaves is not None:
            leaves.clear()
        return _project_boundaries(roots, omitted, git_paths, workspace, watched)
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
    hidden_directories: tuple[tuple[str, int, int], ...] = ()
    input_digest: str = ""
    toolchain: tuple[NativeTool, ...] = ()
    launch_identity: str = ""
    distro: str = ""
    guest_workspace: str = ""

    @property
    def digest(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()

    def verify_hidden_directories(self) -> None:
        for name, dev, ino in self.hidden_directories:
            path = Path(name)
            try:
                actual = directory_identity(path)
                if actual == (path, dev, ino):
                    continue
            except (OSError, ValueError, RuntimeError):
                pass
            raise ValueError(f"Native hidden directory {_display(path, Path(self.workspace))} changed before launch")

    def verify_directory_identities(self) -> None:
        self.verify_hidden_directories()
        owned_directories = {*self.writable, self.control}
        for name, dev, ino in self.root_identities:
            path = Path(name)
            try:
                if name in owned_directories:
                    if directory_identity(path) == (path, dev, ino):
                        continue
                else:
                    info = path.stat()
                    if (info.st_dev, info.st_ino) == (dev, ino):
                        continue
            except (OSError, ValueError, RuntimeError):
                pass
            raise ValueError(f"Native directory or metadata {_display(path, Path(self.workspace))} changed before launch")

    def verify_launch_inputs(self) -> None:
        self.verify_directory_identities()
        for tool in self.toolchain:
            tool.verify()
        settings, preferences = _settings()
        private = _paths(_private_inputs(Path(self.workspace), Path(self.control)))
        if _input_digest(settings, preferences, private) != self.input_digest:
            raise ValueError("Native policy inputs changed before launch")

    @classmethod
    def build(cls, workdir, control: Path, watched, *, distro="", inventory=None, controller=None):
        if sys.platform == "darwin":
            from .native_seatbelt import LAUNCHER, SYSTEM_READ

            if not os.access(LAUNCHER, os.X_OK):
                raise ValueError("Native requires macOS and /usr/bin/sandbox-exec")
            system_dirs = SYSTEM_READ
        elif sys.platform == "linux":
            system_dirs = ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/dev", "/etc", "/sys", "/proc", "/run")
        elif sys.platform == "win32" and distro:
            from .native_linux import _windows_directory, validate_windows_root

            validate_windows_root(workdir, distro)
            system_dirs = (str(_windows_directory()),)
        else:
            raise ValueError("Native requires macOS, Linux or a verified WSL2 distribution")
        root = Path(workdir).resolve(strict=True)
        settings, native_settings = _settings()
        workspace = directory_identity(root)[0]
        roots = {workspace}
        control = control.resolve(strict=True)
        home = directory_identity(Path.home().resolve(strict=True))[0]
        if home.is_relative_to(workspace):
            raise ValueError("Choose a project directory instead of the home directory or its parent")
        if any(path.is_relative_to(workspace) or workspace.is_relative_to(path)
               for path in (control, *map(Path, system_dirs))):
            raise ValueError("Native workspace overlaps a host system or control directory")
        private = _private_inputs(root, control)
        inputs = _input_digest(settings, native_settings, _paths(private))
        runtime = {Path(sys.prefix), Path(sys.base_prefix), Path(__file__).resolve().parents[1]}
        if distro:
            from .native_linux import wsl_git_inventory, wsl_git_paths, wsl_git_worktrees

            registered_by_checkout = {}

            def read_git(work):
                if work == workspace:
                    def query():
                        return wsl_git_inventory(work, distro, roots, controller=controller)

                    reads, paths, registered = (
                        inventory.during_git(workspace, roots, (distro, inputs), watched, query)
                        if inventory is not None else query()
                    )
                    if paths:
                        registered_by_checkout[str(paths[0].parent)] = registered
                    return reads, paths
                return wsl_git_paths(work, distro, controller=controller)

            def list_worktrees(work):
                registered = registered_by_checkout.get(str(work))
                if registered is not None:
                    return registered
                return wsl_git_worktrees(work, distro, roots, controller=controller)
        else:
            from .native_git import git_paths as read_git
            from .native_git import git_worktrees as list_worktrees
        checked_git = _git_read_once(read_git, watched)
        hidden = _configured_hidden(native_settings, roots, workspace)
        marker = workspace / ".git"
        git_reads, git = _git_boundary(
            workspace, workspace, checked_git, marker=marker if os.path.lexists(marker) else None
        )
        checkouts = {}
        if git:
            checkouts[directory_identity(git[2])[0]] = directory_identity(git[0].parent)[0]
        hidden.update(_registered_hidden(checkouts, roots, workspace, set(hidden), checked_git, list_worktrees, watched))
        for directory in hidden:
            if any(p.resolve().is_relative_to(directory) for p in (*runtime, control, *git)):
                raise ValueError(f"Native hidden directory {_display(directory, workspace)} "
                                 "contains the active runtime, control directory, or Git metadata")
        private.update(hidden)
        private.update(r / name for r in roots for name in (".netrc", ".pypirc", ".npmrc"))
        private_names = _paths(private)
        if any(r.is_relative_to(Path(p)) for r in roots for p in private_names):
            raise ValueError("A Native workspace is inside a private credential or control directory")
        omitted = {Path(p).resolve() for p in (*runtime, *git, *private)}
        if inventory is not None and not inventory.begin(workspace, roots, omitted, (distro, inputs)):
            inventory = None
        protected, aliases = _project_boundaries(roots, omitted, checked_git, workspace, watched, inventory)
        private_names = _paths((*private, *aliases))
        fixed = set()
        readonly = _paths((*runtime, *git, *protected))
        for p in (*map(Path, readonly), *map(Path, private_names), *roots):
            fixed.update(a for a in (p, *p.parents) if any(a.is_relative_to(r) for r in roots))
        identities = []
        for path in sorted({*roots, control, *runtime, *git, *map(Path, readonly)}):
            try:
                info = path.stat()
            except FileNotFoundError:
                continue  # hooks can be configured before the directory is created
            identities.append((str(path), info.st_dev, info.st_ino))
        policy = cls(
            1,
            platform.release(),
            str(workspace),
            tuple(identities),
            _paths(roots),
            tuple(sorted(set(_paths((*(runtime if not distro else ()), *roots))) | set(git_reads))),
            private_names,
            readonly,
            _paths(fixed),
            str(control),
            distro=distro,
            hidden_directories=tuple((str(p), *hidden[p]) for p in sorted(hidden)),
            input_digest=inputs,
            toolchain=discover(roots, private_names) if sys.platform == "darwin" else (),
        )
        policy.verify_hidden_directories()
        return policy
