"""Deterministic host-side effects of directly visible shell and Python input."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import re
import shlex
import stat
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from . import approval_effects
from .approval_policy import Effects
from .approved_file_write import BoundFile, execution_file_version
from .host_statements import python_write, shell_write, transfer_expression
from .paths import state_dir
from .protected_files import installation_paths, is_git_metadata, protected_kind, safety_keys
from .self_protection import HostProcessGuard
from .shell_parse import (
    Dialect,
    ParserBudgetExceeded,
    ShellText,
    charge,
    command_invocation,
    find_starting_paths,
    inspect_shell,
    parser_budget,
)
from .shell_scripts import ScriptWorkspace, commands_in_workspace
from .tools.script_ui import inline_python_action, inline_shell_action
from .unicode_guard import guarded_excerpt, render_hidden_unicode_preview, sensitive_approval_text


class HardlineDenied(ValueError):
    code = "shell_hardline_denied"


class HardlineIncomplete(HardlineDenied):
    code = "shell_hardline_incomplete"

    def __init__(self, message: str, *, recovery_hint: str = ""):
        super().__init__(message)
        self.recovery_hint = recovery_hint


_TARGET_HINT = (
    "Give the target as a literal absolute path in the workspace. "
    "For file edits, create with write_file or use read_file then edit_file or apply_patch."
)


def digest(data: str | bytes) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8", "surrogatepass")).hexdigest()


def fingerprint(value) -> str:
    return digest(json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True))


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
        return info.st_dev, info.st_ino
    except FileNotFoundError:
        return None


@dataclass
class Findings:
    policy_effects: Effects = field(default_factory=Effects, init=False, repr=False, compare=False)
    notices: list[tuple[str, str]] = field(default_factory=list)
    versions: list[tuple] = field(default_factory=list)
    targets: list[BoundFile] = field(default_factory=list, repr=False)
    edits: list[tuple[int, int, str]] = field(default_factory=list, repr=False)
    cell_programs: dict[str, str] = field(default_factory=dict, repr=False)
    bound_paths: set[Path] = field(default_factory=set, repr=False)
    tree_checks: list[str] = field(default_factory=list, repr=False)
    invokes_git: bool = False

    def bind_paths(self, paths: Iterable[Path]) -> None:
        participants = set(paths)
        if not self.bound_paths.isdisjoint(participants):
            raise HardlineIncomplete("Split statements that require successive versions of the same protected file")
        self.bound_paths.update(participants)

    def rewrite(self, source: str) -> str:
        end = len(source)
        for a, b, text in sorted(self.edits, reverse=True):
            if not 0 <= a < b <= end:
                raise HardlineIncomplete("Cannot bind overlapping protected statements")
            source = source[:a] + text + source[b:]
            end = a
        return source

    def add(self, kind: str, summary: str) -> None:
        if (kind, summary) not in self.notices:
            self.notices.append((kind, summary))

    def text(self, source: str, action: str | None, *, file: bool = False) -> None:
        if warning := render_hidden_unicode_preview(source, file_bom=file):
            self.add("invisible_unicode_obfuscation", warning)
        if action:
            self.add("script_ui_control", action)

    def merge(self, other: Findings) -> None:
        for notice in other.notices:
            self.add(*notice)
        self.policy_effects.extend(other.policy_effects)
        self.versions.extend(other.versions)
        self.tree_checks.extend(other.tree_checks)
        self.invokes_git |= other.invokes_git
        if other.edits:
            raise HardlineIncomplete(
                "Cannot bind a protected statement inside nested interpreter arguments; use a file tool"
            )


_SYSTEM = (
    "bin",
    "sbin",
    "etc",
    "usr",
    "var",
    "lib",
    "lib64",
    "dev",
    "proc",
    "sys",
    "boot",
    "System",
    "Library",
    "Applications",
    "private/etc",
    "private/var",
    "Users",
    "home",
    "root",
)
_STORAGE = re.compile(
    r"^(?:r?disk\d+(?:s\d+)*|sd[a-z]+\d*|nvme\d+n\d+(?:p\d+)?|vd[a-z]+\d*|mmcblk\d+(?:p\d+)?|loop\d+(?:p\d+)?|mem|kmem|port)$",
    re.I,
)
_POWER = {"shutdown", "reboot", "poweroff", "halt", "restart-computer", "stop-computer"}
_WRITE_REDIRECT = {">", ">>", ">|", "&>", "&>>", "<>", ">&"}
# Linux tools from Git for Windows read /c/Users as C:/Users. cmd.exe and PowerShell do not.
_GIT_FOR_WINDOWS_TOOLS = {"rm", "unlink", "cp", "mv", "ln", "install", "touch", "tee", "truncate", "chmod", "chown", "chgrp",
                          "find", "sed", "perl", "dd"}
_SAFE_DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "con"}


class HostPaths:
    def shell_operation(self, findings, name, args, cwd, inv):
        pass

    def python_operation(self, call, node):
        pass

    def changed_path(self, raw, cwd):
        pass

    def __init__(self, workspace: Path, *, safety_paths: tuple[Path, ...] = ()):
        self.workspace = workspace.absolute()
        self.settings = safety_keys(installation_paths(*safety_paths))
        install = Path(__file__).resolve().parents[2]
        self.runtime_roots = {state_dir(), install, Path(sys.prefix)}
        self.critical = {
            Path(sys.executable).absolute(),
            Path(sys.executable).resolve(),
            Path(sys.prefix) / "pyvenv.cfg",
            install / "agent",
        }
        self.runtime_roots.update(p.resolve() for p in tuple(self.runtime_roots))
        self.home = Path.home().resolve()
        self.package = Path(__file__).resolve().parents[1]
        self.prefix = Path(sys.prefix).resolve()
        self.runtime_ids = {
            identity
            for root in self.runtime_roots
            for p in (root, *root.parents)
            if (identity := _identity(p)) is not None
        }
        self.critical_ids = {identity for p in self.critical if (identity := _identity(p)) is not None}

    def _binding(self, raw: str, cwd: PurePath | None, dialect: Dialect, ns: ScriptWorkspace | None):
        foreign = (
            dialect == "wsl"
            or ns is not None
            and not ns.host_home
            or isinstance(cwd, PureWindowsPath)
            and os.name != "nt"
        )
        form = PureWindowsPath if dialect in {"cmd", "powershell"} and (os.name == "nt" or foreign) else PurePosixPath
        if dialect == "wsl":
            form = PurePosixPath
        path = form(raw)
        if not path.is_absolute() and cwd is not None:
            path = cwd / path
        if not path.is_absolute():
            return path, None
        if foreign:
            mapped = ns.locate(str(path), cwd) if ns is not None else None
            return path, mapped[1] if mapped else None
        return path, Path(path)

    def target(
        self,
        findings: Findings,
        raw: str,
        cwd: PurePath | None,
        dialect: Dialect,
        ns: ScriptWorkspace | None,
        operation: str,
        *,
        tree: bool = False,
        destructive: bool = False,
        data: str | None = None,
        literal: bool = False,
    ) -> None:
        self._host_target(
            findings, raw, cwd, dialect, ns, operation, tree=tree, destructive=destructive, data=data, literal=literal
        )

    def _host_target(
        self,
        findings: Findings,
        raw: str,
        cwd: PurePath | None,
        dialect: Dialect,
        ns: ScriptWorkspace | None,
        operation: str,
        *,
        tree: bool = False,
        destructive: bool = False,
        data: str | None = None,
        literal: bool = False,
        resolved_host: Path | None = None,
        logical_name: Path | None = None,
    ) -> None:
        if not raw:
            raise HardlineIncomplete("Cannot determine the target of " + operation)
        foreign = dialect == "wsl"
        # A final whole-directory glob affects its parent, including a root or a live environment.
        parent, slash, pattern = raw.replace("\\", "/").rpartition("/")
        whole = (not literal and (bool(slash) or destructive)
                 and (pattern == "{*,.*}" or bool(re.fullmatch(r"(?:\.|\[[!^]\.\])?\*+", pattern))))
        if whole:
            raw = (parent or "/") if slash else "."
        if not literal and (
            raw == "~"
            or raw.startswith("~/")
            or raw in {"$HOME", chr(36) + "{HOME}"}
            or raw.startswith(("$HOME/", chr(36) + "{HOME}/"))
        ):
            if foreign and ns is None:
                raise HardlineIncomplete("Cannot bind the home directory in this namespace")
            if foreign:
                raise HardlineIncomplete("Cannot bind WSL home without a verified mapping")
            raw = str(self.home) + ("/" + raw.split("/", 1)[1] if "/" in raw else "")
        if not literal and any(c in raw for c in "*?[") and not whole and ns and ns.host_home:
            parent, pattern = os.path.split(raw)
            if not re.search(r"[$\x60*?\[\]{}]", parent) and not re.search(r"[$\x60{}]", pattern):
                _, folder = self._binding(parent or ".", cwd, dialect, ns)
                if folder is not None and folder.is_dir():
                    original = len(findings.targets)
                    with os.scandir(folder) as items:
                        for index, item in enumerate(items):
                            charge()
                            if index >= 2048:
                                raise HardlineIncomplete("Too many directory entries to verify a write glob")
                            if (not item.name.startswith(".") or pattern.startswith(".")) and fnmatch.fnmatchcase(
                                item.name, pattern
                            ):
                                self.target(
                                    findings,
                                    item.path,
                                    cwd,
                                    dialect,
                                    ns,
                                    operation,
                                    tree=tree,
                                    destructive=destructive,
                                    data=data,
                                    literal=True,
                                )
                    if len(findings.targets) != original:
                        raise HardlineIncomplete("Name protected targets explicitly before modifying them")
                    return
        if not literal and (re.search(r"[$*?\[\]{}\x60]", raw) or dialect in {"cmd", "powershell"} and "%" in raw):
            raise HardlineIncomplete(
                "Cannot bind a computed " + operation + " target", recovery_hint=_TARGET_HINT,
            )
        visible, path = (
            (resolved_host, resolved_host) if resolved_host is not None else self._binding(raw, cwd, dialect, ns)
        )
        native_windows = isinstance(visible, PureWindowsPath)
        key = visible.as_posix().casefold() if native_windows else visible.as_posix()
        device = key.casefold()
        if device in _SAFE_DEVICES:
            return
        if device.startswith(("//./physicaldrive", "//?/globalroot/device/", "/dev/disk/")) or (
            device.startswith("/dev/") and _STORAGE.fullmatch(visible.name)
        ):
            raise HardlineDenied("Host storage device is a write target")
        if not visible.is_absolute():
            raise HardlineIncomplete("Cannot bind the execution directory for " + operation, recovery_hint=_TARGET_HINT)
        protected_roots = {visible.anchor.replace("\\", "/").casefold(), *("/" + s for s in _SYSTEM)}
        if native_windows:
            protected_roots |= {
                str(visible.anchor).replace("\\", "/").casefold() + x
                for x in ("windows", "windows/system32", "program files", "program files (x86)", "users")
            }
        if destructive and (
            key in protected_roots or len(visible.parts) == 3 and key.startswith(("/home/", "/Users/"))
        ):
            raise HardlineDenied("Destructive change to a system or home directory")
        logical = Path(os.path.normpath(path)) if path is not None else Path(visible.as_posix())
        target = path.resolve() if path is not None else logical
        if resolved_host is not None and target != resolved_host:
            raise HardlineIncomplete("The mapped host path changed during inspection")
        if (
            destructive
            and (tree or operation == "修改权限或属主")
            and (
                any(
                    key == base or key.startswith(base + "/")
                    for base in (
                        "/System",
                        "/bin",
                        "/sbin",
                        "/lib",
                        "/boot",
                        "/usr/bin",
                        "/usr/sbin",
                        "/usr/lib",
                        "/etc",
                        "/private/etc",
                    )
                )
                or native_windows
                and key.startswith(visible.anchor.replace("\\", "/").casefold() + "windows/")
            )
        ):
            raise HardlineDenied("Destructive change to a core system directory")
        if path is not None:
            try:
                mode = target.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                mode = 0
            if stat.S_ISBLK(mode) or stat.S_ISCHR(mode) and _STORAGE.fullmatch(target.name):
                raise HardlineDenied("Host storage device is a write target")
            ident = _identity(target)
            if ident is not None and (ident in self.runtime_ids or ident in self.critical_ids):
                raise HardlineDenied("Would damage the running Astra installation, interpreter or state directory")
            for name in (logical, target):
                cache = "__pycache__" in name.parts or ".pytest_cache" in name.parts
                installed = name.is_relative_to(self.package) and (tree or name.suffix in {".py", ".so", ".pyd"})
                running_bin = (
                    name.is_relative_to(self.prefix / "bin")
                    or name.is_relative_to(self.prefix / "Scripts")
                    or name.is_relative_to(self.prefix / "lib")
                    and (tree or name.suffix in {".py", ".so", ".pyd"})
                )
                if (
                    not cache
                    and (installed or running_bin)
                    or name in self.critical
                    or any(root == name or root.is_relative_to(name) for root in self.runtime_roots)
                ):
                    raise HardlineDenied("Would damage the running Astra installation, interpreter or state directory")
                if destructive and (
                    self.home == name or name == Path(name.anchor) or name.as_posix() in protected_roots
                ):
                    raise HardlineDenied("Destructive change to a system or home directory")
                if (tree or destructive and whole) and (
                    self.workspace == name or self.workspace.is_relative_to(name) or name == self.workspace / ".git"
                ):
                    raise HardlineDenied("Would clear the working project or its Git metadata")
        if path is not None:
            # Bind ordinary recognized effects as well: a different benign
            # destination is still outside the decision the user made.
            try:
                observed = target.stat()
                target_id = (
                    observed.st_dev,
                    observed.st_ino,
                    observed.st_mode,
                    observed.st_size,
                    observed.st_mtime_ns,
                    observed.st_ctime_ns,
                )
            except (FileNotFoundError, NotADirectoryError):
                target_id = None
            anchor = target.parent
            while not anchor.exists() and anchor != anchor.parent:
                anchor = anchor.parent
            findings.versions.append(
                (
                    operation,
                    str(path),
                    str(target),
                    str(anchor),
                    _identity(anchor),
                    target_id,
                    [(str(p), identity, stamp) for p, identity, stamp in BoundFile._links(path)],
                )
            )
        logical = logical_name if logical_name is not None else logical
        kind = protected_kind(logical, target, self.settings)
        if not kind and tree and path is not None and target.is_dir():
            # Directories consumed by instruction loaders or holding installed policy.
            if any(Path(*parts).is_relative_to(Path(*map(str.casefold, target.parts))) for parts in self.settings):
                kind = "astra_safety_settings"
            elif target.name.casefold() in {".astra", ".agents", ".claude", ".cursor", ".github"} or (
                target.name.casefold() == "rules" and target.parent.name.casefold() in {".astra", ".agents", ".cursor"}
            ):
                kind = "protected_instruction_file"
            else:
                # Bound the inspection of destructive directory operations; do not follow directory links.
                for base, dirs, files in os.walk(target, followlinks=False):
                    charge(1 + len(dirs) + len(files))
                    if any(protected_kind(Path(base) / f, Path(base) / f, self.settings) for f in dirs + files):
                        kind = "protected_instruction_file"
                        break
        if not kind:
            return
        if path is None or tree and target.is_dir():
            raise HardlineIncomplete(
                "Protected directory or foreign target cannot be bound; use the versioned file tools"
            )
        if target.is_file() and target.stat().st_size > 4 * 1024 * 1024:
            raise HardlineIncomplete("Protected target is too large to bind; use the versioned file tools")
        bound = BoundFile.capture(str(path), path, target)
        findings.targets.append(bound)
        findings.versions.append((operation, execution_file_version(bound)))
        shown = logical.relative_to(self.workspace) if logical.is_relative_to(self.workspace) else logical
        summary = operation + " " + guarded_excerpt(str(shown), limit=200)
        if data is not None:
            private = kind == "astra_safety_settings" or sensitive_approval_text(data)
            if not private and bound.before is not None:
                # A short appended value may belong to a key on a previous line.
                from .approved_file_write import _read

                version, old = _read(target, retain=True)
                if version != bound.before:
                    raise HardlineIncomplete("Protected content changed during inspection")
                private = old is None or sensitive_approval_text(old.decode("utf-8", errors="replace"))
            summary += " · " + ("内容已隐去" if private else guarded_excerpt(data))
        findings.add(kind, summary)


def _filesystem_operands(args, takes_value):
    positional, options = [], {}
    it = iter(args)
    for argument in it:
        charge()
        if argument == "--":
            positional.extend(it)
            break
        key, eq, value = argument.partition("=")
        if key in takes_value:
            options[key] = value if eq else next(it, None)
            if options[key] is None:
                raise HardlineIncomplete("Missing filesystem option operand")
        elif argument.startswith("-") and not argument.startswith("--"):
            attached = next((flag for flag in takes_value if len(flag) == 2 and argument.startswith(flag)), None)
            if attached:
                options[attached] = argument[len(attached) :]
        elif not argument.startswith("-") or argument == "-":
            positional.append(argument)
    return positional, options


def _quoted_path(spelling: str, dialect: Dialect) -> bool:
    if not spelling or len(spelling) < 2:
        return False
    if spelling[0] == spelling[-1] == "'" and dialect != "cmd":
        return "'" not in spelling[1:-1]
    if spelling[0] == spelling[-1] == '"':
        return not any(marker in spelling[1:-1] for marker in ('"', "$", chr(96), "%", "!"))
    return False


def _word_literals(command, word: str, dialect: Dialect) -> bool:
    spellings = [raw for value, raw in zip(command.words, command.raw_words) if value == word]
    return bool(spellings) and all(_quoted_path(spelling, dialect) for spelling in spellings)


def _cleans_ignored_files(params: list[str]) -> bool:
    if params[:1] != ["clean"]:
        return False
    ignored = False
    args = iter(params[1:])
    for arg in args:
        if arg == "--":
            break
        if arg in {"-e", "--exclude"}:
            next(args, None)
        elif arg == "--dry-run":
            return False
        elif arg.startswith("-") and not arg.startswith("--"):
            flags = arg[1:].partition("e")[0]
            if "n" in flags:
                return False
            ignored |= bool({"x", "X"}.intersection(flags))
    return ignored


def _project_glob(findings, paths, tree, cmd, name, args, cwd, dialect, ns) -> bool:
    """Bind a simple non-recursive operation on visible project entries."""
    if (type(paths) is not HostPaths or dialect not in {"bash", "sh"} or cwd != paths.workspace
            or not ns or not ns.host_home or not any(arg in {"*", "./*"} for arg in args)
            or len(tree.commands) != 1 or tree.commands[0] is not cmd or cmd.redirections
            or cmd.words != [name, *args]):
        return False
    destination = None
    match name, args:
        case "rm", [*options, glob] if ("--" not in options[:-1]
                                       and all(option in {"--", "-f", "-i", "-v"} for option in options)):
            operation = "删除"
        case "chmod", [mode, glob] if re.fullmatch(r"(?:[0-7]{3,4}|[ugoa]*[+\-=][rwxX]+)", mode):
            operation = "修改权限或属主"
        case "mv", [glob, folder]:
            operation = "移动来源"
            if (folder.startswith(("-", "~")) or re.search(r"[$*?\[\]{}`]", folder)
                    or ".." in PurePath(folder).parts):
                return False
            destination = cwd / folder
            if (destination == cwd or not destination.is_relative_to(cwd)
                    or destination.resolve() != destination or is_git_metadata(destination, destination)
                    or not destination.is_dir() and (destination.exists() or not folder.endswith("/"))):
                return False
        case _:
            return False
    position = -2 if destination else -1
    if glob not in {"*", "./*"} or not cmd.raw_words or cmd.raw_words[position] != glob:
        return False

    # Keep the original path-prefix policy. Resolve each source and the
    # corresponding move destination, including names about to be overwritten.
    findings.policy_effects.path(glob, cwd, dialect, ns, paths, tree=destination is not None)
    if destination is not None:
        paths.target(findings, str(destination), cwd, dialect, ns, "移动目标目录", literal=True)
    entries = []
    with os.scandir(cwd) as scan:
        for index, item in enumerate(scan):
            charge()
            if index >= 2048:
                raise HardlineIncomplete("Too many directory entries to verify a write glob")
            if item.name.startswith("."):
                continue
            if item.name.startswith("-") or item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise HardlineIncomplete("Name unusual targets explicitly before modifying them")
            entries.append(item.name)
    for entry in sorted(entries):
        candidate = cwd / entry
        paths.target(findings, str(candidate), cwd, dialect, ns, operation, tree=destination is not None,
                     destructive=True, literal=True)
        if destination is not None:
            output = destination / entry
            if output.is_symlink() or is_git_metadata(output, output):
                raise HardlineIncomplete("Cannot bind a move to this destination")
            paths.target(findings, str(output), cwd, dialect, ns, "写入目标", literal=True)
    if findings.targets:
        raise HardlineIncomplete("Name protected targets explicitly before modifying them")
    findings.add("host_execution", f"在当前项目对 {len(entries)} 个非隐藏条目执行 {guarded_excerpt(' '.join(cmd.raw_words))}")
    return True


def _artifact_cleanup(findings, paths, tree, cmd, args, cwd, dialect, ns) -> bool:
    """Bind one local, narrowly filtered cleanup for a single human decision."""
    if (type(paths) is not HostPaths or dialect not in {"bash", "sh"} or cwd != paths.workspace
            or len(tree.commands) != 1 or tree.commands[0] is not cmd or cmd.redirections
            or cmd.words != ["find", *args]):
        return False
    # A single positive artifact filter is mandatory. -type f and one
    # exclusion may narrow it. No alternative expressions or other actions.
    if not args or args[0] not in {".", "./"} or args[-1] != "-delete":
        return False
    test = pattern = exclusion = ""
    regular_only = False
    predicates = iter(args[1:-1])
    for item in predicates:
        value = next(predicates, "")
        if item == "-type" and value == "f" and not regular_only:
            regular_only = True
        elif item in {"-name", "-path"} and not test:
            test, pattern = item, value
        elif item == "-not" and value == "-path" and not exclusion:
            exclusion = next(predicates, "")
            if not (_word_literals(cmd, exclusion, dialect) and re.fullmatch(
                    r"(?:\.|\*)/(?:\.?[A-Za-z0-9_-][A-Za-z0-9_.-]*/)+\*", exclusion)):
                return False
        else:
            return False
    if pattern != ".DS_Store" and not _word_literals(cmd, pattern, dialect):
        return False
    directory, _, leaf = pattern.rpartition("/")
    if leaf not in {"*.pyc", "*.pyo", "*.tmp", "*.log", "*.bak", ".DS_Store"}:
        return False
    if test == "-name":
        if pattern != leaf:
            return False
    elif not re.fullmatch(r"(?:\.|\*)/[A-Za-z0-9_-][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*", directory):
        return False

    def unreadable(_error):
        raise HardlineIncomplete("Cannot verify all artifact cleanup targets")

    # The path-prefix policy still covers the entire search. The directory
    # is a traversal root, not itself a deletion target. Do not follow links.
    paths.target(findings, ".", cwd, dialect, ns, "遍历删除", destructive=True)
    count = 0
    try:
        for base, dirs, files in os.walk(paths.workspace, onerror=unreadable, followlinks=False):
            charge(1 + len(dirs) + len(files))
            dirs.sort()
            for name in sorted(n for n in dirs + files if fnmatch.fnmatchcase(n, leaf)):
                candidate = Path(base) / name
                charge(len(str(candidate)))
                relative = "./" + candidate.relative_to(paths.workspace).as_posix()
                if (test == "-path" and not fnmatch.fnmatchcase(relative, pattern)
                        or exclusion and fnmatch.fnmatchcase(relative, exclusion)):
                    continue
                if not stat.S_ISREG(candidate.lstat().st_mode):
                    if regular_only:
                        continue
                    raise HardlineIncomplete("Artifact cleanup includes a non-regular file")
                if (candidate.resolve() != candidate or is_git_metadata(candidate, candidate)
                        or protected_kind(candidate, candidate, paths.settings)):
                    raise HardlineDenied("Artifact cleanup includes a protected file")
                paths.target(findings, str(candidate), cwd, dialect, ns, "删除", destructive=True, literal=True)
                count += 1
    except OSError as exc:
        raise HardlineIncomplete("Cannot verify artifact cleanup targets") from exc
    excluded = f"，排除 {exclusion}" if exclusion else ""
    findings.add("host_execution", f"在当前项目递归删除匹配 {pattern} 的普通文件{excluded}（{count} 项）")
    return True


def shell_effects(
    source: str,
    tree: ShellText,
    ns: ScriptWorkspace | None,
    paths: HostPaths,
    process_guard: HostProcessGuard | None,
    *,
    defer_tree_checks: bool = False,
) -> Findings:
    findings = Findings()
    findings.text(source, inline_shell_action(source) if process_guard else None)
    numeric_bindings: dict[str, str] = {}
    pipeline_producers = {id(cmd.next_pipe_stage): cmd for cmd in tree.commands if cmd.next_pipe_stage is not None}
    top_level = {id(c) for c in tree.commands}
    with parser_budget(source):
        from .auto_review import _mark_temp_targets
        from .shell_parse import DoubleQuotedVariable

        _mark_temp_targets(source, tree)
        for cmd, inv, cwd, dialect in commands_in_workspace(tree, ns):
            start_targets = len(findings.targets)
            start_trees = len(findings.tree_checks)
            name, args = inv.program, inv.words[1:]
            name = name.casefold().removesuffix(".exe")
            flags = [a for a in args if a.startswith("-")]
            operands = [a for a in args if not a.startswith("-")]
            approval_effects.shell(findings.policy_effects, cmd, inv, cwd, dialect, ns, paths)
            paths.shell_operation(findings, name, args, cwd, inv)
            if name in {"rm", "chmod", "mv"} and _project_glob(findings, paths, tree, cmd, name, args, cwd, dialect, ns):
                continue
            if inv.git is not None:
                findings.invokes_git = True
                if _cleans_ignored_files(inv.git.params):
                    findings.add("host_execution", "git clean 会清理被忽略的文件，可能一并删除 Astra 检查点、撤销记录和执行日志。")
            if process_guard is not None and (
                name in _POWER
                or name
                in {
                    "format-volume",
                    "clear-disk",
                    "initialize-disk",
                    "diskpart",
                    "new-partition",
                    "remove-partition",
                }
            ):
                raise HardlineDenied("Host power or storage configuration operation")
            if (
                process_guard is not None
                and name == "diskutil"
                and args
                and args[0].casefold().startswith(("erase", "partition", "secureerase", "zero", "resize"))
            ):
                raise HardlineDenied("Destructive diskutil operation")
            if process_guard is not None and name == "format" and dialect == "cmd":
                raise HardlineDenied("Host volume formatting operation")
            if name in {"mkfs", "mkswap", "fdisk", "sfdisk", "parted"} or name.startswith("mkfs."):
                informational = args in (["--help"], ["--version"]) or (
                    name in {"fdisk", "sfdisk"}
                    and len(args) in {1, 2}
                    and args[0] in {"-l", "--list"}
                    and (len(args) == 1 or not args[1].startswith("-"))
                )
                if not informational:
                    image_args = (
                        args[2:]
                        if name == "mkfs" and len(args) == 3 and args[0] == "-t" and re.fullmatch(r"[a-z0-9]+", args[1])
                        else args
                    )
                    if len(image_args) != 1 or image_args[0].startswith("-"):
                        raise HardlineIncomplete("Cannot determine the disk utility's exact output")
                    operand = image_args[0]
                    paths.target(
                        findings,
                        operand,
                        cwd,
                        dialect,
                        ns,
                        "写入磁盘镜像",
                        destructive=True,
                        literal=_word_literals(cmd, operand, dialect),
                    )
                    _, image = paths._binding(operand, cwd, dialect, ns)
                    if image is None or not image.is_file() or not image.resolve().is_relative_to(paths.workspace):
                        raise HardlineIncomplete("Disk utility requires a verified regular image in the workspace")
            if name == ":" and re.match(r":\s*\(\s*\)\s*\{", source[cmd.start :]):
                if any(
                    c.next_pipe_stage is not None
                    and command_invocation(c, tree.dialect).program == ":"
                    and command_invocation(c.next_pipe_stage, tree.dialect).program == ":"
                    for c in tree.commands
                ):
                    raise HardlineDenied("Recursive shell process definition")
            if dialect == "powershell" and name in {
                "remove-item",
                "ri",
                "rm",
                "set-content",
                "add-content",
                "out-file",
                "new-item",
                "copy-item",
                "move-item",
                "rename-item",
            }:
                # Parse named operands independently of their order. Commands with
                # ambiguous abbreviations must not silently lose their destination.
                values = {}
                positional = []
                args_iter = iter(args)
                for item in args_iter:
                    flag = item.casefold()
                    if flag in {
                        "-literalpath",
                        "-path",
                        "-filepath",
                        "-destination",
                        "-newname",
                        "-value",
                        "-encoding",
                        "-itemtype",
                        "-inputobject",
                    }:
                        operand = next(args_iter, None)
                        if operand is None:
                            raise HardlineIncomplete("Missing PowerShell argument")
                        values[flag] = operand
                    elif not item.startswith("-"):
                        positional.append(item)
                    elif flag not in {
                        "-recurse",
                        "-r",
                        "-force",
                        "-confirm",
                        "-whatif",
                        "-nonewline",
                        "-append",
                        "-noclobber",
                    }:
                        raise HardlineIncomplete("Cannot determine this PowerShell filesystem option")
                named = values.get("-literalpath") or values.get("-path") or values.get("-filepath")
                operands = ([named] if named is not None else []) + positional
                destination = values.get("-destination") or values.get("-newname")
                if destination is not None:
                    operands.append(destination)
                if not operands:
                    raise HardlineIncomplete("Cannot determine PowerShell filesystem operands")
            for word in inv.assignments:
                key, _, value = word.partition("=")
                if re.fullmatch(r"-?\d+", value):
                    numeric_bindings[key] = key + "=" + value
                else:
                    numeric_bindings.pop(key, None)
            if process_guard is not None and name in {"kill", "pkill", "killall", "taskkill", "stop-process"}:
                # Only executable positions feed the existing PID-identity checker.
                # Keep its literal assignment, process lookup and producer-pipeline handling.
                raw = " ".join(cmd.raw_words) if cmd.raw_words else shlex.join(inv.words)
                if previous := pipeline_producers.get(id(cmd)):
                    raw = " ".join(previous.raw_words) + " | " + raw
                foreign_pid = tree.dialect == "wsl" and dialect not in {"cmd", "powershell"}
                prefix = "".join(value + "; " for value in numeric_bindings.values())
                process_guard.check_shell(prefix + raw, foreign_namespace=foreign_pid)
                process_guard.check_shell(shlex.join(inv.words), foreign_namespace=foreign_pid)

            def target(
                raw: str,
                op: str,
                *,
                recursive: bool = False,
                destructive: bool = False,
                data: str | None = None,
                cwd=cwd,
                dialect: Dialect = dialect,
                cmd=cmd,
                name=name,
                spelling=None,
            ):
                if name in _GIT_FOR_WINDOWS_TOOLS and dialect in {"cmd", "powershell"}:
                    raw = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", raw)
                    raw += "/" if raw.endswith(":") else ""
                findings.policy_effects.path(raw, cwd, dialect, ns, paths, tree=recursive)
                if op == "写入" and name in {"touch", "mkdir"}:
                    for prefix in cmd.temporary_targets:
                        leaf = raw.removeprefix(prefix + "/")
                        if (
                            leaf != raw
                            and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", leaf)
                            and not protected_kind(Path(leaf), Path(leaf), paths.settings)
                        ):
                            return
                paths.target(
                    findings,
                    raw,
                    cwd,
                    dialect,
                    ns,
                    op,
                    tree=recursive,
                    destructive=destructive,
                    data=data,
                    literal=_quoted_path(spelling, dialect) if spelling else _word_literals(cmd, raw, dialect),
                )

            known = " ".join(args) if name in {"echo", "printf", "write-output"} else None
            for redir in cmd.redirections:
                if redir.operator in _WRITE_REDIRECT and not (
                    redir.operator == ">&" and redir.target in {"-", *map(str, range(10))}
                ):
                    target(redir.target, "写入", data=known, spelling=redir.raw_target)
            if name == "dd":
                for a in args:
                    if a.startswith("of="):
                        target(a[3:], "写入镜像")
            elif name in {"rm", "rmdir", "unlink", "rd", "del", "erase", "remove-item", "ri"}:
                native = dialect in {"cmd", "powershell"}
                recursive = any(
                    a in {"--recursive", "/s", "-recurse", "-r"} or a.startswith("-") and "r" in a[1:]
                    for a in map(str.lower, args)
                )
                for a in operands:
                    if native and a.casefold() in {"/s", "/q", "/f", "/a", "/p"}:
                        continue
                    if isinstance(a, DoubleQuotedVariable) and a in cmd.temporary_targets:
                        continue
                    target(a, "删除", recursive=recursive, destructive=True)
            elif name == "find" and any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for a in args):
                if "-delete" in args or any(a in {"rm", "rmdir", "unlink"} for a in args):
                    if not _artifact_cleanup(findings, paths, tree, cmd, args, cwd, dialect, ns):
                        for raw in find_starting_paths(args):
                            target(raw, "遍历删除", recursive=True, destructive=True)
            elif name in {"chmod", "chown", "chgrp"}:
                for raw in operands[1:]:
                    target(raw, "修改权限或属主", recursive=any("R" in f for f in flags), destructive=True)
            elif name in {"touch", "mkdir", "tee", "truncate", "set-content", "add-content", "out-file", "new-item"}:
                if name == "touch":
                    operands, _ = _filesystem_operands(args, {"-r", "--reference", "-t", "-d", "--date"})
                elif name == "truncate":
                    operands, _ = _filesystem_operands(args, {"-s", "--size", "-r", "--reference"})
                elif name == "mkdir":
                    operands, _ = _filesystem_operands(args, {"-m", "--mode"})
                for raw in operands:
                    if name in {"set-content", "add-content", "out-file", "new-item"} and raw != operands[0]:
                        continue
                    target(raw, "写入")
            elif name in {"cp", "mv", "ln", "install", "copy-item", "move-item", "rename-item"}:
                named_dir = None
                if dialect not in {"cmd", "powershell"}:
                    value_flags = {"-t", "--target-directory", "-S", "--suffix"}
                    if name == "install":
                        value_flags |= {"-m", "--mode", "-g", "--group", "-o", "--owner"}
                    operands, opts = _filesystem_operands(args, value_flags)
                    named_dir = opts.get("-t") or opts.get("--target-directory")
                if not operands or (named_dir is None and len(operands) < 2):
                    if len(findings.targets) != start_targets:
                        raise HardlineIncomplete("Cannot bind the input of this protected redirection")
                    continue
                sources, destination = (operands, named_dir) if named_dir else (operands[:-1], operands[-1])
                directory = paths._binding(destination, cwd, dialect, ns)[1]
                into_directory = named_dir is not None or (
                    directory is not None
                    and directory.is_dir()
                    and "-T" not in flags
                    and "--no-target-directory" not in flags
                )
                for raw in sources:
                    if name == "ln" and not any("s" in flag for flag in flags):
                        target(raw, "创建链接来源")
                    if name in {"mv", "move-item", "rename-item"}:
                        target(raw, "移动来源", recursive=True, destructive=True)
                    dest = str(PurePath(destination) / PurePath(raw).name) if into_directory else destination
                    target(dest, "写入目标", recursive=any("r" in f.lower() for f in flags))
                    if name in {"ln", "mv", "move-item", "rename-item"}:
                        paths.changed_path(dest, cwd)
            elif name in {"sed", "perl"} and any(
                re.match(r"^-[Enrsuzpal]*i", f) or f.startswith("--in-place") for f in flags
            ):
                from .auto_review import _write_targets

                for raw in _write_targets(name, args):
                    target(raw, "原地编辑")
            elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", name):
                body = None
                if "-c" in args:
                    index = args.index("-c") + 1
                    if index < len(args):
                        body = args[index]
                elif (
                    not args
                    or args == ["-"]
                    or all(a in {"-I", "-u", "-B", "-O", "-E", "-s", "-S", "-q", "-"} for a in args)
                ):
                    documents = iter(cmd.documents)
                    for redirection in cmd.redirections:
                        doc = None
                        if redirection.operator in {"<<", "<<-"}:
                            doc = next(documents, None)
                            if doc is None:
                                raise HardlineIncomplete("Cannot verify the Python here-document body")
                        if redirection.descriptor not in {"", "0"}:
                            continue
                        if doc is not None:
                            if not doc.quoted and any(c in doc.body for c in ("$", chr(96), chr(92))):
                                raise HardlineIncomplete("Cannot freeze expanded Python here-document input")
                            body = doc.body
                        elif redirection.operator == "<<<":
                            body = redirection.target
                        elif redirection.operator.startswith("<"):
                            body = None
                if body is not None:
                    findings.merge(python_effects(body, cwd, ns, paths, process_guard, dialect))
            if any(PurePosixPath(w).name == "xargs" for w in inv.wrappers) and name in {
                "rm",
                "rmdir",
                "mv",
                "cp",
                "ln",
                "install",
                "dd",
                "chmod",
                "chown",
                "truncate",
                "tee",
                "touch",
                "mkdir",
                "sh",
                "bash",
                "find",
                "sed",
                "perl",
            }:
                # xargs can append extra targets from stdin even when fixed
                # operands were present. Their names are not part of this receipt.
                raise HardlineIncomplete("Cannot bind additional filesystem or program operands from xargs stdin")
            if len(findings.targets) > start_targets:
                if id(cmd) not in top_level:
                    raise HardlineIncomplete(
                        "Cannot bind protected shell writes inside this expansion; use a file tool"
                    )
                try:
                    replacement, data, paired = shell_write(
                        cmd,
                        inv,
                        findings.targets[start_targets:],
                        dialect,
                        cwd,
                        ns,
                        paths if process_guard is None else None,
                    )
                    for bound in paired:
                        findings.targets.append(bound)
                        findings.versions.append(("transfer", execution_file_version(bound)))
                except ValueError as exc:
                    raise HardlineIncomplete(str(exc)) from exc
                findings.bind_paths(bound.path for bound in findings.targets[start_targets:])
                findings.edits.append((cmd.start, cmd.end, replacement + " "))
                if data is not None:
                    kind, summary = findings.notices[-1]
                    findings.notices[-1] = (kind, summary + " · 写入字节 SHA-256 " + digest(data)[:16])
            if not defer_tree_checks and len(findings.tree_checks) > start_trees:
                if (
                    id(cmd) not in top_level
                    or not cmd.word_spans
                    or inv.wrappers
                    or inv.assignments
                    or len(findings.targets) > start_targets
                ):
                    raise HardlineIncomplete("Use a standalone command to recheck this bulk operation")
                first, last = cmd.word_spans[0]
                from .mounted_execution import guest_tree_check

                probe = getattr(paths, "tree_check", guest_tree_check)(findings.tree_checks[start_trees:])
                prefix = shlex.join(
                    [sys.executable if process_guard else "python3", "-I", "-c", "import os,sys; " + probe + "; os.execvp(sys.argv[1],sys.argv[1:])"]
                )
                findings.edits.append((first, last, prefix + " " + source[first:last]))
    return findings


@dataclass
class PythonState:
    cwd: PurePath | None
    aliases: dict[str, str] = field(default_factory=lambda: {"open": "open"})
    names: dict[str, str] = field(default_factory=dict)


def python_effects(
    source: str,
    cwd: PurePath | None,
    ns: ScriptWorkspace | None,
    paths: HostPaths,
    process_guard: HostProcessGuard | None,
    dialect: Dialect = "bash",
    *,
    script: PurePath | None = None,
    state: PythonState | None = None,
) -> Findings:
    findings = Findings()
    if len(source) > 262144 or len(source.encode("utf-8", "surrogatepass")) > 262144:
        raise HardlineIncomplete("Python source exceeds the host inspection limit")
    try:
        tree = ast.parse(source)
    except (ValueError, SyntaxError, RecursionError) as exc:
        raise HardlineIncomplete("Cannot inspect Python source syntax") from exc
    findings.text(source, inline_python_action(source) if process_guard else None, file=script is not None)
    if process_guard is not None and dialect != "wsl":
        process_guard.check_python(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    state = state if state is not None else PythonState(cwd)
    cwd, aliases, names = state.cwd, state.aliases, state.names
    if script:
        names["__file__"] = str(script)

    path_type = PurePosixPath if process_guard is None else PurePath

    def qualified(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return qualified(node.value) + "." + node.attr
        return ""

    def literal(node: ast.AST | None, depth: int = 0) -> str | None:
        if depth > 32:
            raise HardlineIncomplete("Python path expression is too deeply nested")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return names.get(node.id)
        if isinstance(node, ast.BinOp):
            a, b = literal(node.left, depth + 1), literal(node.right, depth + 1)
            if a is not None and b is not None:
                if isinstance(node.op, ast.Div):
                    return str(path_type(a) / b)
                if isinstance(node.op, ast.Add) and len(a) + len(b) <= 262144:
                    return a + b
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            value = literal(node.value, depth + 1)
            return str(path_type(value).parent) if value is not None else None
        if isinstance(node, ast.Call):
            name = qualified(node.func)
            if name in {"pathlib.Path.home", "os.path.expanduser"} and dialect != "wsl" and process_guard is not None:
                if not node.args:
                    return str(paths.home)
                text = literal(node.args[0], depth + 1)
                return os.path.expanduser(text) if text is not None else None
            if name in {"pathlib.Path.cwd", "os.getcwd"}:
                return str(cwd) if cwd else None
            if name in {"pathlib.Path", "pathlib.PurePath", "os.path.join"}:
                values = [literal(arg, depth + 1) for arg in node.args]
                if all(isinstance(v, str) for v in values):
                    return str(path_type(*(v for v in values if v is not None)))
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "resolve",
                "absolute",
                "expanduser",
                "joinpath",
            }:
                base = literal(node.func.value, depth + 1)
                if base is not None:
                    if node.func.attr == "expanduser":
                        return os.path.expanduser(base) if dialect != "wsl" and process_guard is not None else None
                    if node.func.attr == "joinpath":
                        pieces = [literal(v, depth + 1) for v in node.args]
                        return (
                            str(path_type(base, *(v for v in pieces if v is not None))) if None not in pieces else None
                        )
                    return str(cwd / base) if cwd else base
        return None

    def effect(node, label, *, recursive=False, destructive=False, data=None):
        raw = literal(node)
        findings.policy_effects.path(raw, cwd, dialect, ns, paths, tree=recursive)
        if raw is None:
            raise HardlineIncomplete("Cannot bind a Python filesystem target for " + label)
        paths.target(
            findings, raw, cwd, dialect, ns, label, tree=recursive, destructive=destructive, data=data, literal=True
        )

    line_starts: list[int] = []

    def span(node):
        # CPython columns count UTF-8 bytes. Only CR and LF delimit source lines.
        if not line_starts:
            charge(len(source))
            line_starts.extend([0, *(m.end() for m in re.finditer(r"\r\n?|\n", source)), len(source)])

        def offset(number, column):
            start, end = line_starts[number - 1], line_starts[number]
            charge(end - start + 1)
            return start + len(source[start:end].encode("utf-8")[:column].decode("utf-8"))

        return offset(node.lineno, node.col_offset), offset(node.end_lineno, node.end_col_offset)

    uncertain_cwd = 0

    def may_change_directory(node: ast.AST) -> bool:
        # Iterations, exception exits and match arms do not establish a single
        # cwd for either a later iteration or the statement after the join.
        aliases_in_block = {"os.chdir", "os.fchdir"}
        calls = []
        for child in ast.walk(node):
            charge()
            if isinstance(child, ast.ImportFrom) and child.module == "os":
                aliases_in_block.update(i.asname or i.name for i in child.names if i.name in {"chdir", "fchdir"})
            elif isinstance(child, ast.Call):
                calls.append(child.func)
        return any(
            qualified(fn) in aliases_in_block or isinstance(fn, ast.Attribute) and fn.attr in {"chdir", "fchdir"}
            for fn in calls
        )

    def visit(node: ast.AST) -> None:
        nonlocal cwd, uncertain_cwd
        charge()
        if isinstance(
            node, (ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.Match)
        ) and may_change_directory(node):
            cwd = None
            uncertain_cwd += 1
            try:
                for child in ast.iter_child_nodes(node):
                    visit(child)
            finally:
                uncertain_cwd -= 1
            cwd = None
            return
        if isinstance(node, ast.If):
            visit(node.test)
            entry = (names.copy(), aliases.copy(), cwd)
            for child in node.body:
                visit(child)
            then = (names.copy(), aliases.copy(), cwd)
            names.clear()
            names.update(entry[0])
            aliases.clear()
            aliases.update(entry[1])
            cwd = entry[2]
            for child in node.orelse:
                visit(child)
            for mapping, branch in [(names, then[0]), (aliases, then[1])]:
                for key in list(mapping):
                    if mapping[key] != branch.get(key):
                        del mapping[key]
            if cwd != then[2]:
                cwd = None
            return
        if isinstance(node, ast.Import):
            aliases.update({i.asname or i.name: i.name for i in node.names})
        elif isinstance(node, ast.ImportFrom):
            aliases.update({i.asname or i.name: (node.module or "") + "." + i.name for i in node.names})
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            old = (names.copy(), aliases.copy(), cwd)
            if not isinstance(node, ast.ClassDef):
                for parameter in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    names.pop(parameter.arg, None)
                    aliases.pop(parameter.arg, None)
            for child in ast.iter_child_nodes(node):
                visit(child)
            names.clear()
            names.update(old[0])
            aliases.clear()
            aliases.update(old[1])
            cwd = old[2]
            return
        elif isinstance(node, ast.Assign):
            value = literal(node.value)
            for lhs in node.targets:
                if isinstance(lhs, ast.Name):
                    names.pop(lhs.id, None)
                    if value is not None:
                        names[lhs.id] = value
        elif isinstance(node, ast.Call):
            start_targets = len(findings.targets)
            start_trees = len(findings.tree_checks)
            call = qualified(node.func)
            paths.python_operation(call, node)
            kw = {item.arg: item.value for item in node.keywords}

            def arg(index, *keys):
                return node.args[index] if index < len(node.args) else next((kw[k] for k in keys if k in kw), None)

            receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
            method = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            approval_effects.python(findings.policy_effects, call, method, receiver, node, literal, arg, cwd, dialect, ns, paths)
            if (
                call in {"open", "builtins.open", "io.open"}
                or method == "open"
                and receiver is not None
                and literal(receiver) is not None
            ):
                builtin = call in {"open", "builtins.open", "io.open"}
                mode_node = arg(1 if builtin else 0, "mode")
                mode = literal(mode_node) if mode_node is not None else "r"
                if mode is None or any(flag in mode for flag in "wax+"):
                    effect(arg(0, "file") if builtin else receiver, "写入文件")
            elif call == "os.open":
                flags_node = arg(1, "flags")
                bits = 0
                for expr in ast.walk(flags_node) if flags_node is not None else ():
                    if isinstance(expr, ast.Attribute) and qualified(expr).startswith("os.O_"):
                        bits |= getattr(os, expr.attr, os.O_WRONLY)
                    elif isinstance(expr, ast.Constant) and isinstance(expr.value, int):
                        bits |= expr.value
                    elif isinstance(expr, ast.Name) and expr.id not in aliases:
                        bits |= os.O_WRONLY
                if bits & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                    if "dir_fd" in kw:
                        raise HardlineIncomplete("Cannot bind descriptor-relative file creation")
                    effect(arg(0, "path"), "打开写入")
            elif call in {"os.chdir", "os.fchdir"}:
                raw = literal(arg(0, "path")) if call == "os.chdir" and not uncertain_cwd else None
                cwd = paths._binding(raw, cwd, dialect, ns)[0] if raw is not None else None
                if cwd is not None and not cwd.is_absolute():
                    cwd = None
            elif call in {
                "os.unlink",
                "os.remove",
                "os.rmdir",
                "shutil.rmtree",
                "os.removedirs",
                "os.truncate",
                "os.chmod",
                "os.chown",
                "os.mkdir",
                "os.makedirs",
            }:
                if "dir_fd" in kw:
                    raise HardlineIncomplete("Cannot bind a descriptor-relative filesystem target")
                effect(
                    arg(0, "path", "name"),
                    call,
                    recursive=call in {"shutil.rmtree", "os.removedirs"},
                    destructive=call not in {"os.mkdir", "os.makedirs"},
                )
            elif call in {
                "os.rename",
                "os.replace",
                "shutil.move",
                "shutil.copy",
                "shutil.copyfile",
                "shutil.copy2",
                "shutil.copytree",
                "os.link",
                "os.symlink",
            }:
                if "src_dir_fd" in kw or "dst_dir_fd" in kw or "dir_fd" in kw:
                    raise HardlineIncomplete("Cannot bind a descriptor-relative filesystem target")
                if call in {"os.rename", "os.replace", "shutil.move"}:
                    effect(arg(0, "src"), "移动来源", recursive=True, destructive=True)
                effect(arg(1, "dst"), "写入目标", recursive=call == "shutil.copytree")
                if call in {"os.rename", "os.replace", "shutil.move", "os.link", "os.symlink"}:
                    paths.changed_path(literal(arg(1, "dst")), cwd)
            elif method in {
                "write_text",
                "write_bytes",
                "touch",
                "unlink",
                "rmdir",
                "mkdir",
                "chmod",
                "symlink_to",
                "hardlink_to",
                "rename",
                "replace",
            } and (
                method in {"write_text", "write_bytes", "unlink", "rmdir", "chmod", "symlink_to", "hardlink_to"}
                or literal(receiver) is not None
                and not isinstance(receiver, ast.Constant)
                or isinstance(receiver, ast.Call)
                and qualified(receiver.func) == "pathlib.Path"
            ):
                if (
                    method == "replace"
                    and receiver is not None
                    and isinstance(receiver, ast.Name)
                    and len(node.args) != 1
                ):
                    pass  # str.replace on a known string.
                else:
                    effect(
                        receiver,
                        method,
                        destructive=method in {"unlink", "rmdir", "chmod", "rename", "replace"},
                        data=literal(arg(0, "data")) if method == "write_text" else None,
                    )
                    if method in {"rename", "replace"}:
                        effect(arg(0, "target"), "写入目标")
                        paths.changed_path(literal(arg(0, "target")), cwd)
                    elif method in {"symlink_to", "hardlink_to"}:
                        paths.changed_path(literal(receiver), cwd)
            elif call in {
                "os.system",
                "subprocess.run",
                "subprocess.call",
                "subprocess.check_call",
                "subprocess.check_output",
                "subprocess.Popen",
            }:
                first = arg(0, "args", "command")
                shell = (
                    call == "os.system"
                    or isinstance(kw.get("shell"), ast.Constant)
                    and getattr(kw["shell"], "value", False)
                )
                text = None
                if shell:
                    text = literal(first)
                elif isinstance(first, (ast.List, ast.Tuple)) and first.elts and dialect not in {"cmd", "powershell"}:
                    words = [literal(item) for item in first.elts]
                    if all(w is not None for w in words):
                        text = shlex.join([w for w in words if w is not None])
                if text is None:
                    findings.policy_effects.add("unknown", "command_program", "command_prefix", "domain", "path_prefix")
                if text is not None:
                    child_cwd = cwd
                    if "cwd" in kw:
                        location = literal(kw["cwd"])
                        if location is None:
                            child_cwd = None
                        else:
                            child_cwd = paths._binding(location, cwd, dialect, ns)[0]
                    child_ns = replace(ns, cwd=child_cwd) if ns else None
                    parsed = inspect_shell(text, dialect)
                    findings.merge(shell_effects(text, parsed, child_ns, paths, process_guard, defer_tree_checks=True))
                    # A second interpreter reopening a named script cannot use the
                    # shell tool's frozen argv at this nested Python call site.
                    from .shell_scripts import inspect_local_scripts

                    if child_ns and inspect_local_scripts(parsed, child_ns).inputs:
                        raise HardlineIncomplete(
                            "Run the named child script through the shell tool to pin its input",
                            recovery_hint="Use execute_shell with the project interpreter and explicit script path "
                            "(for example, python scratch/check.py). Run pytest directly with python -m pytest. "
                            "Do not wrap the script in another execute_python subprocess.",
                        )
            if len(findings.targets) > start_targets:
                try:
                    transfer = call in {"os.rename", "os.replace", "shutil.copyfile", "shutil.move"} or method in {
                        "rename",
                        "replace",
                    }
                    if transfer and (
                        call in {"os.rename", "os.replace", "shutil.copyfile", "shutil.move"} or len(node.args) == 1
                    ):
                        builtin = call in {"os.rename", "os.replace", "shutil.copyfile", "shutil.move"}
                        left = arg(0, "src") if builtin else receiver
                        right = arg(1, "dst") if builtin else arg(0, "target")
                        src_name, dst_name = literal(left), literal(right)
                        if src_name is None or dst_name is None or kw.keys() - {"src", "dst", "target"}:
                            raise ValueError("Cannot bind the named transfer operands")
                        result_expr = None
                        if call.startswith("shutil."):
                            result_expr = repr(dst_name)
                        elif not builtin:
                            result_expr = f"__import__('pathlib').Path({dst_name!r})"
                        replacement, paired = transfer_expression(
                            src_name,
                            dst_name,
                            cwd,
                            ns,
                            "copyfile" if call == "shutil.copyfile" else "move",
                            allow_directory=call == "shutil.move",
                            destination_result=result_expr,
                            mounted=paths if process_guard is None else None,
                        )
                        start, end = span(node)
                        data = None
                        findings.targets.extend(paired)
                        findings.versions.extend(("transfer", execution_file_version(b)) for b in paired)
                    else:
                        if len(findings.targets) != start_targets + 1:
                            raise ValueError("Use a file tool to bind this multi-target Python operation")
                        start, end, replacement, data = python_write(
                            source, span, node, parents, findings.targets[-1], call, method
                        )
                except (ValueError, KeyError, IndexError) as exc:
                    raise HardlineIncomplete(str(exc)) from exc
                findings.bind_paths(bound.path for bound in findings.targets[start_targets:])
                findings.edits.append((start, end, replacement))
                if data is not None:
                    kind, summary = findings.notices[-1]
                    findings.notices[-1] = (kind, summary + " · 写入字节 SHA-256 " + digest(data)[:16])
            if len(findings.tree_checks) > start_trees:
                if len(findings.targets) > start_targets:
                    raise HardlineIncomplete("Split the bulk operation from the protected write")
                from .mounted_execution import guest_tree_check

                start, end = span(node)
                check = getattr(paths, "tree_check", guest_tree_check)(findings.tree_checks[start_trees:])
                findings.edits.append((start, end, "(" + check + ", " + source[start:end] + ")[1]"))
        for child in ast.iter_child_nodes(node):
            visit(child)

    try:
        with parser_budget(source):
            visit(tree)
    except ParserBudgetExceeded as exc:
        raise HardlineIncomplete(str(exc)) from exc
    except RecursionError as exc:
        raise HardlineIncomplete("Python inspection depth exceeded") from exc
    state.cwd = cwd
    return findings
