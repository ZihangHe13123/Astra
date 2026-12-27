"""Translate recognized container effects to the one live host bind mount."""

from __future__ import annotations

import fnmatch
import subprocess
import os
import posixpath
import re
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from agent.sandbox.capabilities import WorkspaceMount
from .approved_file_write import BoundFile
from .mount_guest import tree_snapshot
from .process_env import inherited_environment
from .protected_files import protected_kind
from .shell_hardline import HardlineDenied, HardlineIncomplete, HostPaths
from .shell_parse import charge
from .shell_scripts import ScriptWorkspace
from .tools.consequence import invocation_category
from .unicode_guard import guarded_excerpt


@dataclass(frozen=True)
class MountedWorkspace(ScriptWorkspace):
    mount: WorkspaceMount | None = None

    def script_root(self, path):
        from agent.sandbox.capabilities import NativeWorkspaceMount

        if isinstance(self.mount, NativeWorkspaceMount):
            return next((Path(m.host) for m in self.mount.views() if path.is_relative_to(Path(m.host))), self.host_root)
        return self.host_root

    def guest_directory(self, raw, cwd, mode):
        if not self.mount or not raw or raw.startswith("~") or any(c in raw for c in "$*?[]{}" + chr(96)):
            return None
        try:
            logical, guest, host, links = self.mount.resolve(raw, cwd)
            if host is not None and not host.is_dir():
                return None
            if ".." in logical.parts and mode != "physical":
                folded = PurePosixPath(posixpath.normpath(str(logical)))
                if mode == "logical":
                    return folded
                if self.mount.resolve(str(folded), None)[1] != guest:
                    return None
            return guest if mode == "physical" else logical
        except (OSError, ValueError):
            return None

    def locate(self, raw, cwd, *, expand_home=True):
        if (
            not self.mount
            or not raw
            or any(c in raw for c in "$*?[]{}" + chr(96))
            or expand_home
            and raw.startswith("~")
        ):
            return None
        try:
            _, guest, host, _ = self.mount.resolve(raw, cwd)
        except (OSError, ValueError):
            return None
        if host is None or self.may_read and not self.may_read(host):
            return None
        return guest, host


@dataclass(frozen=True)
class MountedFile(BoundFile):
    guest_raw: str

    def guest_write(self, actual, value, append, result):
        return (
            f"__import__('runpy').run_path(__import__('os').environ['ASTRA_MOUNT_HELPER'])['write_checked']("
            f"{self.guest_raw!r}, {actual}, {value!r}, {append!r}, {result!r})"
        )


class MountedPaths(HostPaths):
    def __init__(self, mount: WorkspaceMount, safety_paths):
        super().__init__(Path(mount.host), safety_paths=safety_paths)
        self.mount = mount
        self.root = PurePosixPath(mount.guest)
        self.checks = {
            "mount": mount.guest,
            "writable": mount.writable,
            "paths": {},
            "files": {},
            "scripts": {},
            "trees": {},
            "git_roots": {},
            "owned_outputs": [],
        }
        self.network_action = ""
        self.delete_scopes: set[str] = set()
        self.delete_operands: set[str] = set()
        self.removals: set[str] = set()
        self.topology_changes = set()
        self.git_override = False

    def _binding(self, raw, cwd, dialect, ns):
        first, _, host, _ = self.mount.resolve(raw, cwd)
        return first, host

    def observe(self, raw, cwd, *, tree=False, findings=None, writing=False):
        try:
            logical, guest, host, links = self.mount.resolve(raw, cwd)
        except (OSError, ValueError) as exc:
            raise HardlineIncomplete(str(exc)) from exc
        if writing and host is None and links and logical.is_relative_to(self.root):
            raise HardlineIncomplete("A mounted symlink leaves the bind; use an explicit container path")
        if any(guest.is_relative_to(changed) or logical.is_relative_to(changed) for changed in self.topology_changes):
            raise HardlineIncomplete("Split a path topology change from subsequent operations on that path")
        key = str(logical)
        inside = str(guest) if host is not None else None
        previous = self.checks["paths"].get(key)
        self.checks["paths"][key] = [inside, tree or bool(previous and previous[1])]
        if findings is not None:
            findings.versions.append(("mount", key, str(guest), links))
        if tree and (self.root.is_relative_to(guest) or self.root.is_relative_to(logical)):
            raise HardlineDenied("Would clear the mounted workspace or a parent directory")
        return logical, guest, host

    def target(
        self, findings, raw, cwd, dialect, ns, operation, *, tree=False, destructive=False, data=None, literal=False
    ):
        if not raw:
            raise HardlineIncomplete("Missing container write target")
        if not literal and (raw.startswith("~") or re.search(r"[$\x60{}]", raw)):
            raise HardlineIncomplete("Cannot bind the expanded container write target")
        if not literal and any(c in raw for c in "*?["):
            parent, pattern = posixpath.split(raw)
            if any(c in parent for c in "*?["):
                raise HardlineIncomplete("Cannot bind intermediate directories in a write glob")
            logical, guest, folder = self.observe(parent or ".", cwd, tree=False, findings=findings)
            if (
                (tree or destructive)
                and (self.root.is_relative_to(guest) or guest.name.casefold() == ".git")
                and pattern in {"*", ".*"}
            ):
                raise HardlineDenied("Would clear the mounted workspace or Git metadata")
            if folder is None:
                if tree and self.root.is_relative_to(guest):
                    raise HardlineIncomplete("Cannot bind the mount coverage of this glob")
                self.observe(str(logical), cwd, tree=tree)
                return
            if not folder.is_dir():
                raise HardlineIncomplete("Cannot verify this write glob")
            matches = []
            with os.scandir(folder) as entries:
                for index, entry in enumerate(entries):
                    charge()
                    if index >= 2048:
                        raise HardlineIncomplete("Too many files to bind the glob")
                    if (not entry.name.startswith(".") or pattern.startswith(".")) and fnmatch.fnmatchcase(
                        entry.name, pattern
                    ):
                        matches.append(entry.name)
            start = len(findings.targets)
            for name in sorted(matches):
                self.target(
                    findings,
                    str(logical / name),
                    cwd,
                    dialect,
                    ns,
                    operation,
                    tree=tree,
                    destructive=destructive,
                    data=data,
                    literal=True,
                )
            if len(findings.targets) != start:
                raise HardlineIncomplete("Name the protected files explicitly")
            if destructive and len(matches) > 1:
                findings.add("mounted_workspace_execution", f"批量删除 {logical}/{pattern}（{len(matches)} 项）")
            return
        logical, guest, host = self.observe(raw, cwd, tree=tree, findings=findings, writing=True)
        if destructive:
            self.delete_scopes.add("workspace" if host is not None else "container")
            self.delete_operands.add(raw)
        if host is None:
            return
        if host.resolve() != host or not host.is_relative_to(self.workspace):
            raise HardlineIncomplete("Host mapping changed before inspecting the bind")
        if not self.mount.writable:
            raise HardlineDenied("The host workspace is mounted read-only")
        git_metadata = guest.name.casefold() == ".git" or logical.name.casefold() == ".git"
        if destructive and guest == self.root or git_metadata and (destructive or host.is_file()):
            raise HardlineDenied("Would remove the mounted workspace or Git metadata")
        if (
            operation not in {"删除", "os.remove", "os.unlink", "unlink", "移动来源"}
            and host.is_file()
            and host.stat().st_nlink > 1
        ):
            raise HardlineIncomplete("Cannot bind every name of a hard-linked write target")
        old = len(findings.targets)
        # The guest resolver has already followed each link in guest order.
        # Run the shared host policy only on the proven host-side target.
        logical_host = (
            self.workspace.joinpath(*logical.relative_to(self.root).parts)
            if logical.is_relative_to(self.root)
            else host
        )
        self._host_target(
            findings,
            str(host),
            None,
            "bash",
            None,
            operation,
            tree=tree,
            destructive=destructive,
            data=data,
            literal=True,
            resolved_host=host,
            logical_name=logical_host,
        )
        if len(findings.targets) != old:
            bound = findings.targets[-1]
            if (destructive or operation in {"unlink", "移动来源"}) and logical != guest:
                raise HardlineIncomplete("Cannot preserve the protected link operation; use the versioned file tool")
            version = bound.before
            self.checks["files"][str(logical)] = [str(guest), version.digest if version else None]
            findings.targets[-1] = MountedFile(**vars(bound), guest_raw=str(logical))

        self.record_removals(findings, host, guest, operation, destructive, tree)

    def record_removals(self, findings, host, guest, operation, destructive, tree):
        if (
            destructive
            and operation in {"删除", "os.remove", "os.unlink", "unlink", "os.rmdir", "rmdir", "shutil.rmtree"}
            and host.exists()
        ):
            self.removals.add(str(guest))
            if len(self.removals) == 2:
                findings.add(
                    "mounted_workspace_execution",
                    "批量移除：" + "、".join(guarded_excerpt(n, limit=160) for n in sorted(self.removals)),
                )
            elif len(self.removals) > 2:
                findings.add("mounted_workspace_execution", "移除 " + guarded_excerpt(str(guest), limit=160))
        if tree and destructive and host.is_dir():
            self.bulk_tree(findings, host, guest, operation)

    def git_query(self, root, *args):
        # These two built-ins only examine the index and ignore rules.
        from agent.sandbox.strict_docker import host_search_dirs
        from agent.sandbox.strict_files import within_directory

        program = shutil.which("git", path=os.pathsep.join(host_search_dirs(self.workspace)))
        if not program or within_directory(Path(program).resolve(), self.workspace):
            return None
        env = {k: v for k, v in inherited_environment().items() if not k.startswith("GIT_")}
        env.update(GIT_NO_LAZY_FETCH="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        try:
            return subprocess.run(
                [
                    program,
                    "--no-optional-locks",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(root),
                    "--literal-pathspecs",
                    *args,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                env=env,
                timeout=2,
            ).returncode
        except (OSError, subprocess.TimeoutExpired):
            return None

    def tracked(self, root, name):
        return self.git_query(root, "ls-files", "--error-unmatch", "--", name) != 1

    def untouched_control(self, repo, work, action, args):
        control = self.workspace / ".astra" / "processes"
        if not control.is_relative_to(repo):
            return []
        relative = control.relative_to(repo).as_posix()
        if action != "clean":
            return [] if self.tracked(repo, relative) else [relative]
        exclusions = [v for k, v in zip(args, args[1:]) if k in {"-e", "--exclude"}]
        exclusions.extend(a.partition("=")[2] for a in args if a.startswith("--exclude="))
        if any(p.strip("/") in {relative, str(PurePosixPath(relative).parent)} for p in exclusions):
            return [relative]
        if "--" in args:
            names = args[args.index("--") + 1 :]
            if names and all(re.fullmatch(r"[A-Za-z0-9_. /-]+", n) for n in names):
                targets = [self.mount.resolve(n, work)[2] for n in names]
                if all(
                    t is not None and not t.is_relative_to(control) and not control.is_relative_to(t) for t in targets
                ):
                    return [relative]
        if (
            not any(a.startswith("-") and ("x" in a or "X" in a) for a in args)
            and self.git_query(repo, "check-ignore", "-q", "--", relative + "/") == 0
        ):
            return [relative]
        if control.is_dir() and next(control.glob("*.recoverable"), None) is not None:
            raise HardlineDenied(
                "Git cleanup includes live Astra process records; exclude .astra/processes or name the targets"
            )
        return []

    def excluded(self, directory):
        guest = self.root / directory.relative_to(self.workspace).as_posix()
        return [
            str(PurePosixPath(p).relative_to(guest))
            for p in self.checks["owned_outputs"]
            if PurePosixPath(p).is_relative_to(guest)
        ]

    def bulk_tree(self, findings, directory, guest, operation, *, git=False, untouched=()):
        if not git:
            cache = directory.name.casefold() in {
                "build",
                "dist",
                "target",
                "__pycache__",
                ".pytest_cache",
                ".ruff_cache",
                "node_modules",
            }
            if cache and (
                not (self.workspace / ".git").exists()
                or not self.tracked(self.workspace, directory.relative_to(self.workspace).as_posix())
            ):
                return
        exclude = [*self.excluded(directory), *untouched]
        try:
            portable, local, names = tree_snapshot(directory, git=git, exclude=exclude)
        except (OSError, ValueError, RecursionError) as exc:
            raise HardlineIncomplete(str(exc)) from exc
        charge(len(names))
        if not git and len(names) < 2:
            return
        self.checks["trees"][str(guest)] = [git, portable, exclude]
        findings.tree_checks.append(str(guest))
        findings.versions.append(("tree", str(directory), local, portable))
        findings.add(
            "mounted_workspace_execution", f"{operation} · {guarded_excerpt(str(guest))} · 核对 {len(names)} 个条目"
        )
        if git:
            for name in names:
                path = directory / name
                protected = protected_kind(path, path, self.settings)
                if not protected or (operation == "git reset" and not self.tracked(directory, name)):
                    continue
                findings.add(protected, "可能受 Git 操作影响：" + guarded_excerpt(name, limit=140))
                if len(findings.notices) > 16:
                    raise HardlineIncomplete("Too many protected Git targets for one approval card")

    def shell_operation(self, findings, name, args, cwd, inv):
        if any(
            str(a).split("=")[0] in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
            for a in [*inv.assignments, *(args if name == "export" else ())]
        ):
            self.git_override = True
        category = invocation_category(inv)
        if category in {"send", "publish", "pay"}:
            self.network_action = category
        if name in {"curl", "wget"} and any(
            a in {"-d", "-F", "-T", "--data", "--data-binary", "--form", "--upload-file", "--post-data", "--post-file"}
            or a.startswith(("--data=", "--data-binary=", "--upload-file=", "--form="))
            for a in args
        ):
            self.network_action = "send"
        if name == "curl" and any(
            a.upper() in {"POST", "PUT", "PATCH", "DELETE"}
            for a in [
                *(v for k, v in zip(args, args[1:]) if k in {"-X", "--request"}),
                *(a[2:] for a in args if a.startswith("-X") and len(a) > 2),
                *(a.partition("=")[2] for a in args if a.startswith("--request=")),
            ]
        ):
            self.network_action = "send"
        if name != "git":
            return
        git = inv.git
        if not git or not git.params:
            return
        action, *rest = git.params
        work = cwd
        for directory in git.directories:
            work = self.mount.resolve(directory, work)[1]
        if action in {"clean", "reset", "restore", "checkout", "switch", "rm", "push"} and (
            git.config
            or git.unseen_exec_path
            or any(a.split("=")[0] in {"--git-dir", "--work-tree", "--namespace"} for a in args)
        ):
            raise HardlineIncomplete("Cannot bind custom Git locations or configuration for this operation")
        if action == "push":
            self.network_action = "publish"
        flags = rest[: rest.index("--")] if "--" in rest else rest
        if not (
            action == "reset"
            and "--hard" in rest
            or action == "clean"
            and not any(
                v == "--dry-run" or v.startswith("-") and "n" in v[1:] and not v.startswith("--") for v in flags
            )
            or action in {"checkout", "restore", "switch", "rm"}
            and any(v in {".", ":/", "--force", "-f", "-r", "--discard-changes"} for v in rest)
        ):
            return
        self.checks["git"] = True
        self.delete_operands.add(".")
        if self.git_override:
            raise HardlineIncomplete("Cannot bind the Git target from environment overrides")
        _, guest, host = self.observe(".", work, findings=findings)
        if host is None:
            self.checks["git_roots"][str(guest)] = None
            return
        self.delete_scopes.add("workspace")
        if not self.mount.writable:
            raise HardlineDenied("Git cannot modify a read-only workspace")
        # A nested Git invocation may operate on its parent repository.
        repo = next(
            (p for p in (host, *host.parents) if p.is_relative_to(self.workspace) and (p / ".git").exists()), host
        )
        if self.checks.get("readonly_git") and repo == self.workspace and action == "reset":
            raise HardlineDenied("Docker mounts the project's .git read-only. git reset --hard needs a writable index.")
        self.checks["git_roots"][str(guest)] = str(self.root / repo.relative_to(self.workspace).as_posix())
        if not isinstance(self, NativePaths) and ((repo / ".git").is_file() or (repo / ".git").is_symlink()):
            raise HardlineIncomplete("Cannot bind Git metadata outside the mounted repository")
        if any(r == repo or r.is_relative_to(repo) for r in self.runtime_roots) or repo.is_relative_to(self.package):
            raise HardlineDenied("Would discard changes in the running Astra installation")
        self.bulk_tree(
            findings,
            repo,
            self.root / repo.relative_to(self.workspace).as_posix(),
            "git " + action,
            git=True,
            untouched=self.untouched_control(repo, work, action, rest),
        )

    def changed_path(self, raw, cwd):
        if raw is None:
            raise HardlineIncomplete("Cannot bind the path changed by this link or move")
        logical, guest, _, _ = self.mount.resolve(raw, cwd)
        self.topology_changes.update((logical, guest))

    def python_operation(self, call, node):
        method = call.rsplit(".", 1)[-1]
        if (
            call.startswith(("requests.", "httpx."))
            and method in {"post", "put", "patch"}
            or call == "urllib.request.urlopen"
            and (len(node.args) > 1 or any(kw.arg == "data" for kw in node.keywords))
            or call in {"smtplib.SMTP.sendmail", "smtplib.SMTP.send_message"}
        ):
            self.network_action = "send"


class WslPaths(MountedPaths):
    """Apply the normal mounted-workspace checks to the actual root of each WSL operand."""

    def __init__(self, mount, safety_paths):
        super().__init__(mount, safety_paths)
        from agent.sandbox.capabilities import NativeWorkspaceMount

        if not isinstance(mount, NativeWorkspaceMount):
            raise HardlineIncomplete("Missing verified WSL mount mappings")
        self.views = [MountedPaths(m, safety_paths) for m in mount.views()]
        self.checks["mounts"] = [str(view.root) for view in self.views]
        for view in self.views:
            view.checks = self.checks
            view.removals = self.removals
            view.delete_scopes = self.delete_scopes
            view.delete_operands = self.delete_operands
            view.topology_changes = self.topology_changes

    def view(self, raw, cwd):
        _, guest, _, _ = self.mount.resolve(raw, cwd)
        return next((v for v in self.views if guest.is_relative_to(v.root)), self.views[0])

    def target(self, findings, raw, cwd, dialect, ns, operation, **effects):
        logical, guest, _, _ = self.mount.resolve(raw, cwd)
        if effects.get("tree") or effects.get("destructive"):
            if any(v.root.is_relative_to(p) for v in self.views for p in (logical, guest)):
                raise HardlineDenied("Would clear a WSL workspace or an authorized write root")
        return self.view(raw, cwd).target(findings, raw, cwd, dialect, ns, operation, **effects)

    def shell_operation(self, findings, name, args, cwd, inv):
        if name != "git" or not inv.git:
            # Non-Git effects do not need a mount choice. A preceding cd may
            # have left the directory unknown even for a path-free command.
            return super().shell_operation(findings, name, args, cwd, inv)
        directory = cwd
        for option in inv.git.directories:
            directory = self.mount.resolve(option, directory)[1]
        view = self.view(".", directory)
        view.git_override = self.git_override
        view.shell_operation(findings, name, args, cwd, inv)
        self.git_override = view.git_override
        self.network_action = view.network_action or self.network_action


class NativePaths(MountedPaths):
    """Use host file bindings with the same destructive-workspace and send classifications."""

    def __init__(self, workspace, safety_paths, writable=(), *, mapped_only=False):
        super().__init__(WorkspaceMount(str(workspace), str(workspace)), safety_paths)
        self.mapped_only = mapped_only
        if mapped_only:
            self.home = Path("/tmp")
        self.extra = {
            Path(p): NativePaths(p, safety_paths, mapped_only=mapped_only)
            for p in writable
            if Path(p) != self.workspace
        }

    def _adopt(self, other, findings):
        previous = len(self.removals)
        self.removals.update(other.removals)
        if previous and len(self.removals) > previous:
            findings.add("mounted_workspace_execution", "批量移除已授权工作区中的多个目标")
        self.checks["trees"].update(other.checks["trees"])
        self.delete_operands.update(other.delete_operands)
        self.delete_scopes.update(other.delete_scopes)

    def shell_operation(self, findings, name, args, cwd, inv):
        if name == "git" and inv.git and self.extra and cwd is not None:
            work = Path(cwd)
            for folder in inv.git.directories:
                work = work / folder
            resolved = work.resolve()
            for root, child in self.extra.items():
                if resolved.is_relative_to(root):
                    child.git_override = self.git_override
                    child.shell_operation(findings, name, args, cwd, inv)
                    self._adopt(child, findings)
                    return
        super().shell_operation(findings, name, args, cwd, inv)

    def _binding(self, raw, cwd, dialect, ns):
        path = PurePosixPath(raw)
        if not path.is_absolute() and cwd is not None:
            path = PurePosixPath(cwd) / path
        host = Path(path) if path.is_absolute() else None
        if self.mapped_only and host is not None and not host.resolve().is_relative_to(self.workspace):
            # A path under guest /tmp can have the same spelling as unrelated host data.
            return PurePosixPath(posixpath.normpath(str(path))), None
        return path, host

    def target(self, findings, raw, cwd, dialect, ns, operation, *, tree=False, destructive=False,
               data=None, literal=False):
        if self.extra and cwd is not None and raw:
            raw_path = Path(cwd) / raw
            cover = raw_path.parent if not literal and raw_path.name in {"*", ".*", "{*,.*}"} else raw_path
            actual = cover.resolve()
            for root, child in self.extra.items():
                if destructive and root.is_relative_to(actual):
                    raise HardlineDenied("Would clear a Native writable root or a parent directory")
                if actual.is_relative_to(root):
                    child.target(findings, raw, cwd, dialect, ns, operation, tree=tree, destructive=destructive,
                                 data=data, literal=literal)
                    self._adopt(child, findings)
                    return
        HostPaths.target(self, findings, raw, cwd, dialect, ns, operation, tree=tree, destructive=destructive,
                         data=data, literal=literal)
        if cwd is None or not raw or (not literal and any(c in raw for c in "*?[$")):
            return
        logical = Path(cwd) / raw
        physical = logical.resolve()
        if not physical.is_relative_to(self.workspace):
            return
        if destructive and (physical == self.workspace or physical.name.casefold() == ".git"):
            raise HardlineDenied("Would clear the Native workspace or Git metadata")
        if destructive:
            self.delete_operands.add(raw)
            self.delete_scopes.add("workspace")
        self.record_removals(findings, physical, physical, operation, destructive, tree)

    def tree_check(self, keys):
        from . import mount_guest
        trees = {p: self.checks["trees"][p] for p in keys}
        return f"__import__('runpy').run_path({mount_guest.__file__!r})['verify_trees']({trees!r}, {tuple(trees)!r})"


def guest_tree_check(keys):
    return (
        "__import__('runpy').run_path(__import__('os').environ['ASTRA_MOUNT_HELPER'])"
        f"['recheck_trees']({tuple(dict.fromkeys(keys))!r})"
    )


def guest_request(plan):
    from . import approved_file_write, mount_guest

    checks = dict(plan.guest_checks)
    if checks["files"] or checks["scripts"] or checks["trees"]:
        checks["helper"] = Path(mount_guest.__file__).read_text(encoding="utf-8")
        checks["file_library"] = Path(approved_file_write.__file__).read_text(encoding="utf-8")
    return checks


def network_permission(args):
    plan = getattr(args, "host_execution", None)
    if plan is None or not plan.network_action:
        return None
    raw = plan.source if plan.kind != "notebook" else plan.notebook["path"]
    excerpt = guarded_excerpt(raw, limit=240)
    native = bool(plan.context.native_policy)
    location = "Native 回环" if native else "容器对外"
    return {
        "kind": "mounted_workspace_execution",
        "consequential": plan.network_action,
        "approval_title": location + "发送或发布",
        "approval_summary": plan.mount_description() + " · " + excerpt,
        "operation": location + "发送或发布",
        "target": plan.context.workspace if native else plan.context.mount.guest,
        "reason": "此调用启用网络并可读取宿主工作区",
        "approval_effect": "数据可能发送到外部目的地。",
        "arguments": {"operation": plan.network_action, "preview": excerpt},
        "_review_floor": plan.network_action,
    }
