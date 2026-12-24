"""Immutable host path inventory shared by the native execution backends."""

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

from agent.runtime.paths import (DESKTOP_WORKSPACES_MARKER, desktop_personal_workspace, desktop_project_copies,
                                 sessions_dir, state_dir)
from agent.runtime.protected_files import INSTRUCTION_NAMES, PROJECT_CONFIG_FILES, PROJECT_RULE_DIRS, installation_paths

from .native_git import git_input_stamps, path_stamp, verify_hidden_checkout
from .native_ports import configured_ports
from .native_toolchain import NativeTool, discover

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
    from agent.runtime.tools.files import FilesystemPolicy

    fs_config = FilesystemPolicy.load(str(root)).config_path
    private = {
        control, state_dir(), sessions_dir(), *(Path.home() / p for p in PRIVATE_HOME),
        *installation_paths(fs_config),
        root / ".astra", root / ".sessions", root / ".env",
    }
    personal = desktop_personal_workspace()
    if root.is_relative_to(personal):
        private.add(personal / ".astra")
    elif desktop_project_copies() in root.parents:
        # A project copy is a workspace like the project itself; the personal folder beside it stays private.
        private.add(personal)
    elif personal.parent.resolve() == personal.parent and (personal.parent / DESKTOP_WORKSPACES_MARKER).is_file():
        private.add(personal.parent)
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


def _input_digest(settings: Path, preferences: dict, private: tuple[str, ...], access: DirectoryAccess | None = None) -> str:
    # A grant for a different directory or project must not invalidate this invocation.
    if "project_directories" in preferences:
        preferences = preferences.copy()
        projects = preferences.pop("project_directories")
        if access is not None:
            if not isinstance(projects, dict):
                raise ValueError("Invalid Native project directories")
            rows = [row for row in projects.get(access.workspace, []) if row["path"] == access.path]
            if rows:
                preferences["project_directories"] = rows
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


@dataclass(frozen=True)
class DirectoryAccess:
    """A single physical directory, relative to one checked workspace identity."""

    workspace: str
    workspace_dev: int
    workspace_ino: int
    path: str
    dev: int
    ino: int
    mode: str

    @classmethod
    def resolve(cls, workdir, path, mode) -> DirectoryAccess:
        if not isinstance(path, str) or not path or not path.isprintable() or mode not in ("read", "write"):
            raise ValueError("Directory access requires an absolute directory and mode read or write")
        requested = Path(path).expanduser()
        if not requested.is_absolute() or ".." in requested.parts:
            raise ValueError("Use an absolute directory without '..'")
        workspace, wdev, wino = directory_identity(Path(workdir).resolve(strict=True))
        directory, dev, ino = directory_identity(requested)
        home = Path.home().resolve()
        if (workspace.is_relative_to(directory) or directory.is_relative_to(workspace)
                or home.is_relative_to(directory) or directory == Path(directory.anchor)
                or os.name == "posix" and len(directory.parts) < 3
                or any(part.casefold() in {".git", ".astra", ".ssh", ".gnupg", ".aws", ".kube", ".docker",
                                          ".codex", ".claude", ".config", ".azure"}
                       for part in directory.parts)):
            raise ValueError("Select a separate project or output directory outside the workspace and private state")
        if os.name == "posix" and (
            str(directory) in {"/private/tmp", "/private/var", "/var/tmp", "/private/var/folders"}
            or any(directory.is_relative_to(p) for p in ("/private/etc", "/private/var/db", "/private/var/root"))
        ):
            raise ValueError("Choose a project directory outside host system and shared temporary roots")
        if mode == "write":
            from agent.runtime.tools.files import FilesystemPolicy

            configured = FilesystemPolicy.load(str(workspace)).configured_roots
            if any(r.mode == "ro" and (directory.is_relative_to(r.path) or r.path.is_relative_to(directory))
                   for r in configured):
                raise ValueError("Native directory access overlaps a configured read-only root")
        return cls(str(workspace), wdev, wino, str(directory), dev, ino, mode)

    def verify(self) -> None:
        if self.resolve(self.workspace, self.path, self.mode) != self:
            raise ValueError("The Native workspace or requested directory changed")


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
    ports: tuple[int, ...]
    network_reason: str = ""
    backend: str = "seatbelt"
    distro: str = ""
    guest_workspace: str = ""
    guest_roots: tuple[tuple[str, str], ...] = ()
    guest_input: str = ""
    launch_identity: str = ""
    hidden_directories: tuple[tuple[str, int, int], ...] = ()
    input_digest: str = ""
    toolchain: tuple[NativeTool, ...] = ()
    directory_access: DirectoryAccess | None = None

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
        if self.directory_access is not None:
            self.directory_access.verify()
        for tool in self.toolchain:
            tool.verify()
        settings, preferences = _settings()
        private = _paths(_private_inputs(Path(self.workspace), Path(self.control)))
        if (
            _input_digest(settings, preferences, private, self.directory_access) != self.input_digest
            or self.backend == "seatbelt" and configured_ports() != self.ports
        ):
            raise ValueError(
                "Native policy inputs changed before launch. Check sandbox settings, ports and "
                'runtime_diagnostics(kind="runtime", section="startup"). '
                "If Astra was updated, restart the backend when idle before retrying."
            )

    @classmethod
    def from_launch_record(cls, record: dict) -> NativeSandboxPolicy:
        """Restore the parent policy from the supervisor's authenticated launch input."""
        return cls(**{
            **record,
            **{key: tuple(record[key]) for key in ("writable", "readable", "private", "readonly", "fixed_entries", "ports")},
            **{key: tuple(map(tuple, record[key])) for key in ("root_identities", "guest_roots", "hidden_directories")},
            "toolchain": tuple(NativeTool.from_record(tool) for tool in record.get("toolchain", ())),
            "directory_access": DirectoryAccess(**record["directory_access"]) if record.get("directory_access") else None,
        })

    @classmethod
    def build(
        cls, workdir, control: Path, *, workspace_only=False, backend="seatbelt", distro="", watched=None,
        inventory=None, controller=None, directory_access: DirectoryAccess | None = None,
    ):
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
        settings, native_settings = _settings()
        extras = native_settings.get("extra_writable_paths", [])
        if not isinstance(extras, list) or any(
            not isinstance(p, str) or not Path(p).expanduser().is_absolute() for p in extras
        ):
            raise ValueError("Native extra_writable_paths must contain absolute directories")
        if workspace_only:
            extras = []
        writable = {root, *(Path(p).expanduser().resolve(strict=True) for p in extras)}
        root_paths = {path: directory_identity(path)[0] for path in writable}
        roots = set(root_paths.values())
        workspace = root_paths[root]
        writable_roots = roots.copy()
        read_only = set()
        if directory_access is not None:
            directory_access.verify()
            directory = Path(directory_access.path)
            if workspace_only or directory_access.workspace != str(workspace):
                raise ValueError("Native directory access does not belong to this workspace")
            if any(r.is_relative_to(directory) or directory.is_relative_to(r) for r in roots):
                raise ValueError("The requested directory overlaps an existing writable root")
            if backend == "wsl2-bwrap":
                from .native_linux import validate_windows_root
                validate_windows_root(directory, distro)
            if directory_access.mode == "read":
                read_only.add(directory)
            else:
                writable_roots.add(directory)
            roots.add(directory)
        control = control.resolve(strict=True)
        home = directory_identity(Path.home().resolve(strict=True))[0]
        for path in sorted(roots):
            label = "workspace" if path == workspace else "extra writable root"
            if home.is_relative_to(path):
                raise ValueError(f"Native {label} {ascii(str(path))} is the home directory or contains it. "
                                 "Choose a project directory inside your home or outside it.")
            if control.is_relative_to(path) or path.is_relative_to(control) or any(
                Path(s).is_relative_to(path) or path.is_relative_to(s) for s in system_dirs
            ):
                raise ValueError(f"Native {label} {ascii(str(path))} overlaps a host system or control directory")
        private = _private_inputs(root, control)
        inputs = _input_digest(settings, native_settings, _paths(private), directory_access)
        if directory_access is not None:
            directory = Path(directory_access.path)
            if any(directory.is_relative_to(p) for p in _paths(private)):
                raise ValueError("The requested directory is private")
            private.update(directory / name for name in (".astra", ".sessions", ".env", ".ssh", ".aws", ".gnupg", ".kube", ".docker"))
        runtime = {Path(sys.prefix), Path(sys.base_prefix), Path(__file__).resolve().parents[1]}
        if backend == "wsl2-bwrap":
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
        git_reads, git = set(), set()
        checkouts = {}
        for r in sorted(roots):
            marker = r / ".git"
            reads, exclusions = _git_boundary(
                r, workspace, checked_git, marker=marker if os.path.lexists(marker) else None
            )
            # A scoped directory must not implicitly expose its parent repository or a linked worktree's objects.
            if directory_access is None or str(r) != directory_access.path:
                git_reads.update(reads)
            git.update(exclusions)
            if exclusions:
                checkout = directory_identity(exclusions[0].parent)[0]
                common = directory_identity(exclusions[2])[0]
                if checkouts.setdefault(common, checkout) != checkout:
                    raise ValueError(f"Native writable roots include multiple registered worktrees "
                                     f"from the same Git repository at {_display(r, workspace)}")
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
        readonly = _paths((*runtime, *git, *protected, *read_only))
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
            str(root),
            tuple(identities),
            _paths(writable_roots),
            tuple(sorted(set(_paths((*(runtime if backend != "wsl2-bwrap" else ()), *roots))) | git_reads)),
            private_names,
            readonly,
            _paths(fixed),
            str(control),
            configured_ports() if backend == "seatbelt" else (),
            backend=backend,
            distro=distro,
            hidden_directories=tuple((str(p), *hidden[p]) for p in sorted(hidden)),
            input_digest=inputs,
            toolchain=discover(roots, private_names) if backend == "seatbelt" else (),
            directory_access=directory_access,
        )
        policy.verify_hidden_directories()
        return policy
