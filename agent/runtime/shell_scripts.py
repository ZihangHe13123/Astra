"""Read small, directly named scripts in their execution namespace."""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from .shell_parse import (
    Dialect,
    Invocation,
    charge,
    command_invocation,
    Script,
    ShellCommand,
    ShellText,
)

_EXECUTION_LIMIT = 4_000
_SCRIPT_BYTE_LIMIT = 16_384
_SCRIPT_CHAR_LIMIT = 8_192
_DIRECTORY_COMMANDS = frozenset({"cd", "pushd", "popd"})
_DIRECTORY_FLAGS = re.compile(r"-[LPe@qs]+")
_DIRECTORY_STACK_ENTRY = re.compile(r"[+-][0-9]+")
_SHELL_INTERPRETERS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_PYTHON_INTERPRETER = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_SHELL_SCRIPT_FLAGS = re.compile(r"-[euxv]+")
_PYTHON_SCRIPT_FLAGS = frozenset({"-I", "-u", "-B", "-O", "-OO", "-E", "-s", "-S", "-q"})
_SYSTEM_PROGRAM_DIRS = ("/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/", "/usr/local/bin/", "/opt/homebrew/bin/")


def _resolved_home() -> Path | None:
    try:
        return Path.home().resolve()
    except Exception:
        return None


def _dynamic_shell_path(raw: str) -> bool:
    return "$" in raw or "`" in raw


def _shell_path(raw: str, cwd: Path | None) -> Path | None:
    if _dynamic_shell_path(raw):
        return None
    try:
        path = Path(raw).expanduser()
    except RuntimeError:  # A named home directory may be unknown.
        return None
    if path.is_absolute():
        return path
    return cwd / path if cwd is not None else None


def _command_cwd(cwd: Path | None, directories: Iterable[str]) -> Path | None:
    for directory in directories:
        if directory == "-" or _DIRECTORY_STACK_ENTRY.fullmatch(directory):
            cwd = None
        else:
            path = _shell_path(directory, cwd)
            cwd = path.resolve() if path is not None else None
    return cwd


def _directory_after(program: str, params: list[str], cwd: Path | None) -> Path | None:
    if program == "popd":
        return None
    remaining = iter(params)
    for option in remaining:
        if option == "--":
            targets = list(remaining)
            break
        if option == "-" or not option.startswith("-"):
            targets = [option, *remaining]
            break
        if not _DIRECTORY_FLAGS.fullmatch(option):
            return None
    else:
        targets = []
    if not targets:
        return _resolved_home() if program == "cd" else None
    if len(targets) != 1:
        return None
    return _command_cwd(cwd, targets)


def script_commands(parsed: ShellText, cwd: Path | None) -> Iterator[tuple[ShellCommand, Invocation, Path | None]]:
    """Visit only simple commands and their substitutions, at the call site's directory."""
    if not parsed.commands:  # Arithmetic expansions can contain further command substitutions.
        for child in parsed.substitutions:
            yield from script_commands(child, cwd)
    for command in parsed.commands:
        invocation = command_invocation(command, parsed.dialect)
        yield command, invocation, _command_cwd(cwd, invocation.directories)
        for index in command.substitutions:
            yield from script_commands(parsed.substitutions[index], cwd)
        if invocation.program in _DIRECTORY_COMMANDS:
            cwd = _directory_after(invocation.program, invocation.words[1:], cwd)


def _venv_program(path: Path) -> bool:
    return path.parent.name in {"bin", "Scripts"} and (
        path.parent.parent.name in {"venv", ".venv"} or (path.parent.parent / "pyvenv.cfg").is_file()
    )


def script_invocation(invocation: Invocation, *, local: bool = False) -> tuple[str, str] | None:
    if not invocation.words:
        return None
    executable, *params = invocation.words
    program = invocation.program
    if local and program.casefold().removesuffix(".exe") in {"pwsh", "powershell"}:
        for index, option in enumerate(params):
            if option.casefold() in {"-c", "-command", "-encodedcommand"}:
                return None
            if option.casefold() in {"-file", "-f"} and index + 1 < len(params):
                return params[index + 1], "powershell"
        return None
    if local and invocation.dialect == "cmd" and executable.casefold().endswith((".cmd", ".bat")):
        # A bare program is selected by the caller's PATH/PATHEXT.
        return (executable, "cmd") if "/" in executable or "\\" in executable else None
    if program in _SHELL_INTERPRETERS or _PYTHON_INTERPRETER.fullmatch(program):
        shell = program in _SHELL_INTERPRETERS
        operands = iter(params)
        for word in operands:
            if local and word == "--":
                path = next(operands, "")
                if not path:
                    return None
                kind = "shell" if shell else "python"
                break
            if not word.startswith("-"):
                path, kind = word, "shell" if shell else "python"
                break
            if not (_SHELL_SCRIPT_FLAGS.fullmatch(word) if shell else word in _PYTHON_SCRIPT_FLAGS):
                return None
        else:
            return None
    else:
        if executable.startswith(_SYSTEM_PROGRAM_DIRS):
            return None
        path, kind = executable, "shebang"
    if _dynamic_shell_path(path):
        return None
    if Path(path).is_absolute() or path.startswith("~"):
        return path, kind
    if local and not re.search(r"[*?\[{}]", path) and (kind != "shebang" or "/" in path or "\\" in path):
        return path, kind
    return None


def _trusted_script_program(raw: str) -> bool:
    if not raw or raw.startswith("~") or _dynamic_shell_path(raw) or "\\" in raw:
        return False
    return "/" not in raw or (
        raw.startswith(_SYSTEM_PROGRAM_DIRS) and ".." not in raw.split("/") and not _venv_program(Path(raw))
    )


def _script_dialect(kind: str, program: str) -> Dialect | None:
    if kind == "shell":
        return "sh" if program in {"sh", "dash"} else "bash"
    if kind == "powershell":
        return "powershell"
    if kind == "cmd":
        return "cmd"
    return None


def _shebang_kind(text: str) -> tuple[str, Dialect | None] | None:
    if not text.startswith("#!"):
        return None
    # Shebangs use literal interpreter words. Shell quoting does not grant a flag or name.
    program, *options = re.split(r"[ \t]+", text.partition("\n")[0][2:].strip(" \t"))
    if program == "/usr/bin/env":
        if len(options) != 1:
            return None
        name = options.pop()
    elif program.startswith(_SYSTEM_PROGRAM_DIRS) and _trusted_script_program(program):
        name = program.rsplit("/", 1)[-1]
    else:
        return None
    if name in _SHELL_INTERPRETERS and all(_SHELL_SCRIPT_FLAGS.fullmatch(flag) for flag in options):
        return "shell", _script_dialect("shell", name)
    if _PYTHON_INTERPRETER.fullmatch(name) and all(flag in _PYTHON_SCRIPT_FLAGS for flag in options):
        return "python", None
    return None


@dataclass(frozen=True, repr=False)
class LocalScript:
    requested: str
    target: Path
    text: str
    kind: str
    dialect: Dialect | None
    sha256: str
    identity: tuple[int, int, int, int, int]
    cwd: PurePath | None = None
    original_path: Path | None = None
    # A login shell can resolve bare program names differently from the parent.
    interpreter: tuple[str, ...] = ()
    link_identity: tuple[int, ...] = ()
    cwd_identity: tuple[int, ...] | None = None


def _identity(info: os.stat_result, *, bind_handle: bool = False) -> tuple[int, int, int, int, int]:
    stamp = info.st_ctime_ns
    if bind_handle and os.name == "nt":
        # Windows Python can expose creation time via stat and change time via
        # fstat. Bind the name to its handle using their common creation time.
        stamp = getattr(info, "st_birthtime_ns", stamp)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp


def _read_regular(
    requested: str,
    path: Path,
    kind: str,
    *,
    root: Path | None,
    pipe_filters: bool = True,
    dialect: Dialect | None = None,
    issues: set[str] | None = None,
    char_limit: int = _EXECUTION_LIMIT,
) -> tuple[LocalScript | None, str | None]:
    try:
        target = path.resolve(strict=True)
        if root is not None and not target.is_relative_to(root):
            return None, None
        initial = target.stat()
        if not stat.S_ISREG(initial.st_mode):
            return None, None
        if initial.st_size > _SCRIPT_BYTE_LIMIT:
            if issues is not None:
                issues.add("script_bytes")
            return None, None
        if kind == "shebang" and (_venv_program(target) or not os.access(target, os.X_OK)):
            return None, None
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(target, flags), "rb", buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or path.resolve() != target
                or _identity(initial, bind_handle=True) != _identity(info, bind_handle=True)
            ):
                return None, None
            header = b""
            if kind == "shebang":
                if stream.read(2) != b"#!":
                    return None, None
                header = b"#!" + stream.readline(_SCRIPT_BYTE_LIMIT - 1)
                detected = _shebang_kind(header.decode("utf-8"))
                if detected is None:
                    return None, "R1"
                kind, dialect = detected
                if kind == "shell" and not pipe_filters:
                    return None, "R5"
            charge(info.st_size + 1)
            data = header + stream.read(_SCRIPT_BYTE_LIMIT + 1 - len(header))
            if (
                _identity(os.fstat(stream.fileno())) != _identity(info)
                or path.resolve() != target
                or _identity(target.stat()) != _identity(initial)
            ):
                return None, None
        if len(data) != info.st_size or len(data) > _SCRIPT_BYTE_LIMIT or b"\x00" in data:
            return None, None
        text = data.decode("utf-8")
        if len(text) > char_limit:
            if issues is not None:
                issues.add("script_chars")
            return None, None
        return LocalScript(
            requested, target, text, kind, dialect, hashlib.sha256(data).hexdigest(), _identity(info), original_path=path
        ), None
    except (OSError, ValueError, RuntimeError):
        return None, None


def read_review_script(
    raw: str, kind: str, cwd: Path | None, *, pipe_filters: bool, root: Path | None = None
) -> tuple[Script | None, str | None]:
    # Preserve the reviewer's existing absolute/home-only evidence eligibility.
    path = Path(raw).expanduser()
    if not path.is_absolute():
        return None, None
    result, blocker = _read_regular(raw, path, kind, root=root, pipe_filters=pipe_filters)
    return (Script(raw, result.text, result.kind, cwd) if result else None), blocker


@dataclass(frozen=True)
class ScriptWorkspace:
    """One verified mount in the actual shell namespace, with its known initial directory."""

    host_root: Path
    visible_root: PurePath
    cwd: PurePath | None
    host_home: bool = False
    may_read: Callable[[Path], bool] | None = field(default=None, compare=False, repr=False)
    wsl_distribution: str | None = None

    def script_root(self, path: Path) -> Path:
        return self.host_root

    def host_script_directory_id(self, cwd: PurePath | None) -> tuple[int, ...] | None:
        """Bind the directory reached by this command, including a final cd symlink."""
        if not self.host_home or cwd is None or not cwd.is_absolute():
            return None  # Never interpret a guest path as a host directory.
        try:
            path = Path(cwd)
            entry = path.lstat()
            link = stat.S_ISLNK(entry.st_mode)
            target = path.stat() if link else entry
        except OSError:
            return None
        if not stat.S_ISDIR(target.st_mode) or not target.st_ino:
            return None
        # Child edits change directory timestamps and size without replacing it.
        identity = (target.st_dev, target.st_ino, getattr(target, "st_birthtime_ns", 0))
        return identity + _identity(entry) if link else identity

    def directory_ids(self) -> tuple[tuple[int, int] | None, ...]:
        paths = [self.host_root]
        if self.cwd is not None and self.cwd != self.visible_root:
            if self.host_home:
                paths.append(Path(self.cwd))
            elif self.cwd.is_relative_to(self.visible_root):
                paths.append(self.host_root.joinpath(*self.cwd.relative_to(self.visible_root).parts))
        ids = []
        for path in paths:
            try:
                entry = path.stat()
                ids.append((entry.st_dev, entry.st_ino))
            except OSError:
                ids.append(None)
        return tuple(ids)

    @classmethod
    def host(cls, workspace: Path, cwd: Path | None, may_read: Callable[[Path], bool] | None = None) -> ScriptWorkspace:
        root = workspace.resolve()
        return cls(root, root, cwd, host_home=True, may_read=may_read)

    def locate_operand(self, raw: str, base: PurePath | None, cmd: ShellCommand, dialect: Dialect) -> tuple[PurePath, Path] | None:
        expand = False
        if raw.startswith("~"):
            # Quoted or escaped tildes on POSIX are ordinary relative names.
            matches = {spelling.startswith("~") for word, spelling in zip(cmd.words, cmd.raw_words) if word == raw}
            if len(matches) != 1 or dialect == "powershell":
                return None
            expand = True in matches and dialect != "cmd"
        return self.locate(raw, base, expand_home=expand)


    @classmethod
    def wsl(cls, root: Path, cwd: Path, may_read: Callable[[Path], bool]) -> ScriptWorkspace | None:
        if os.name != "nt" or not cwd.is_relative_to(root):
            return None
        distro = os.getenv("AGENT_WSL_DISTRO", "").strip()
        if not distro:
            # wsl.exe without -d uses the current user's default distribution.
            # Read only its name. A candidate mount still has to pass samefile.
            import winreg

            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as key:
                    guid, _ = winreg.QueryValueEx(key, "DefaultDistribution")
                    with winreg.OpenKey(key, guid) as distribution:
                        distro, _ = winreg.QueryValueEx(distribution, "DistributionName")
            except (OSError, ValueError, TypeError):
                return None
        if not isinstance(distro, str) or not re.fullmatch(r"[\w .-]+", distro) or distro in {".", ".."}:
            return None
        share = Path(f"//wsl.localhost/{distro}")
        if root.drive.casefold() in {share.drive.casefold(), Path(f"//wsl$/{distro}").drive.casefold()}:
            mount = PurePosixPath("/", *root.parts[1:])
        elif len(root.drive) == 2 and root.drive.endswith(":"):
            mount = PurePosixPath("/mnt", root.drive[0].lower(), *root.parts[1:])
        else:
            return None
        try:
            if share.joinpath(*mount.parts[1:]).samefile(root):
                return cls(
                    root,
                    mount,
                    mount.joinpath(*cwd.relative_to(root).parts),
                    may_read=may_read,
                    wsl_distribution=distro,
                )
        except OSError:
            pass
        return None

    def locate(self, raw: str, cwd: PurePath | None, *, expand_home: bool = True) -> tuple[PurePath, Path] | None:
        if not raw or _dynamic_shell_path(raw) or re.search(r"[*?\[{}]", raw):
            return None
        if isinstance(self.visible_root, PureWindowsPath) and ("%" in raw or "!" in raw):
            return None
        if expand_home and raw.startswith("~"):
            if not self.host_home:
                return None
            try:
                raw = str(Path(raw).expanduser())
            except RuntimeError:
                return None
        form = PureWindowsPath if isinstance(self.visible_root, PureWindowsPath) else PurePosixPath
        visible = form(raw)
        if not visible.is_absolute():
            if cwd is None or visible.anchor:
                return None
            visible = cwd / visible
        try:
            suffix = visible.relative_to(self.visible_root)
        except ValueError:
            return None
        # Preserve links followed by .. until the actual filesystem resolves them.
        host = self.host_root.joinpath(*suffix.parts)
        if not self.host_home:
            # A host-absolute link may mean a different file inside a container or
            # WSL. Only translate components proven to stay inside this one mount.
            current = self.host_root
            for part in suffix.parts:
                charge()
                current = current / part
                try:
                    entry = current.lstat()
                except OSError:
                    return None
                if (
                    stat.S_ISLNK(entry.st_mode)
                    or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    return None
                if not current.resolve().is_relative_to(self.host_root):
                    return None
        resolved = host.resolve()
        if not resolved.is_relative_to(self.host_root) or (self.may_read and not self.may_read(host)):
            return None
        return visible, host


@dataclass(frozen=True)
class ScriptInspection:
    inputs: tuple[LocalScript, ...]
    has_candidates: bool
    issues: tuple[str, ...] = ()


def commands_in_workspace(
    tree: ShellText, workspace: ScriptWorkspace | None,
) -> Iterator[tuple[ShellCommand, Invocation, PurePath | None, Dialect]]:
    """Yield executable occurrences in their proven execution directory and dialect."""
    def directory(
        raw: str, base: PurePath | None, cmd: ShellCommand, dialect: Dialect, cd_mode: str = "physical"
    ) -> PurePath | None:
        if workspace is None:
            return None
        mounted_directory = getattr(workspace, "guest_directory", None)
        if mounted_directory:
            return mounted_directory(raw, base, cd_mode)
        result = workspace.locate_operand(raw, base, cmd, dialect)
        if result is None or not result[1].is_dir():
            return None
        visible, host = result
        if cd_mode == "physical":
            return workspace.visible_root.joinpath(*host.resolve().relative_to(workspace.host_root).parts)
        if ".." not in visible.parts or dialect in {"cmd", "powershell"}:
            return visible
        # Bash -L folds .. in PWD before following links. Without an explicit
        # mode the shell may have physical mode enabled, so require agreement.
        logical = type(visible)(posixpath.normpath(visible.as_posix()))
        logical_target = workspace.locate(str(logical), base)
        if logical_target is None or not logical_target[1].is_dir():
            return None
        if cd_mode == "logical" or logical_target[1].samefile(host):
            return logical
        return None

    def visit(scope: ShellText, cwd: PurePath | None) -> Iterator[tuple[ShellCommand, Invocation, PurePath | None, Dialect]]:
        seen = set()
        needs_cd_success = False
        grouped: list[tuple[PurePath | None, bool]] = []
        posix_shell = scope.dialect in {"bash", "sh", "wsl"}
        for cmd in scope.commands:
            charge(1 + len(cmd.words))
            continues_and_list = False
            for op in cmd.operators_before:
                # A pipeline stage still depends on the earlier cd succeeding.
                # A POSIX line break after a pipe or && continues that list.
                if op == "\n" and posix_shell and continues_and_list:
                    continue
                continues_and_list = op == "&&" or (posix_shell and op in {"|", "|&"})
                if op == "(":
                    grouped.append((cwd, needs_cd_success))
                elif op == ")" and grouped:
                    cwd, needs_cd_success = grouped.pop()
                elif needs_cd_success and not continues_and_list:
                    # Leaving the successful AND-list also rejoins the path
                    # on which cd failed or its conditional branch was skipped.
                    cwd, needs_cd_success = None, False
            for index in cmd.substitutions:
                seen.add(index)
                yield from visit(scope.substitutions[index], cwd)
            if cmd.syntax == "data":
                continue
            inv = command_invocation(cmd, scope.dialect)

            here = cwd
            for change in inv.directories:
                here = directory(change, here, cmd, scope.dialect)
            if cmd.inline is not None:
                yield from visit(cmd.inline, here)
            for child in cmd.nested_programs:
                # Custom Git commands / find -execdir can choose a different cwd.
                # Only absolute script names are independently verifiable there.
                yield from visit(child, None)
            yield cmd, inv, here, scope.dialect
            program = inv.program
            if scope.dialect in {"cmd", "powershell"} and program == "chdir":
                program = "cd"
            if scope.dialect == "powershell":
                program = {"set-location": "cd", "sl": "cd", "push-location": "pushd", "pop-location": "popd"}.get(
                    program, program
                )
            if program in {"eval", ".", "source"}:
                cwd = None
            if program in _DIRECTORY_COMMANDS:
                target = inv.words[1:]
                mode = "default"
                if target[:1] in (["-L"], ["-P"]):
                    mode = "logical" if target[0] == "-L" else "physical"
                    target = target[1:]
                if target[:1] == ["--"]:
                    target = target[1:]
                # A wrapped cd cannot establish its parent's directory.
                direct = (
                    program == "cd"
                    and len(target) == 1
                    and not inv.wrappers
                    and not cmd.piped
                    and cmd.next_pipe_stage is None
                    and "||" not in cmd.operators_before
                )
                cwd = directory(target[0], here, cmd, scope.dialect, mode) if direct else None
                needs_cd_success = True
        for index, child in enumerate(scope.substitutions):
            if index not in seen:
                yield from visit(child, cwd)

    yield from visit(tree, workspace.cwd if workspace else None)


def _interpreter(snapshot: LocalScript, program: str, direct: bool) -> tuple[str, ...]:
    """Bind a system interpreter without consulting a different process's PATH."""
    if direct:
        program = snapshot.text.partition("\n")[0][2:].strip().split()[0]
    if not Path(program).is_absolute() or program == "/usr/bin/env" or not _trusted_script_program(program):
        return ()
    try:
        path = Path(program)
        target = path.resolve(strict=True)
        info = target.stat()
        if not stat.S_ISREG(info.st_mode) or not os.access(target, os.X_OK):
            return ()
        return program, str(target), str(_identity(info)), str(_identity(path.lstat()))
    except (OSError, RuntimeError):
        return ()


def inspect_local_scripts(tree: ShellText, workspace: ScriptWorkspace, *, required: bool = False) -> ScriptInspection:
    """Additional local evidence stays inside the execution boundary."""
    found: list[LocalScript] = []
    issues: set[str] = set()
    candidates = 0
    for cmd, inv, here, dialect in commands_in_workspace(tree, workspace):
        candidate = script_invocation(inv, local=True)
        if candidate:
            candidates += 1
            raw, kind = candidate
            if not raw.startswith("~") and not Path(raw).is_absolute():
                issues.add("relative_path")
            if kind != "shebang" and not _trusted_script_program(inv.words[0]):
                issues.add("interpreter")
            result = workspace.locate_operand(raw, here, cmd, dialect)
            snap = None
            if result is not None:
                snap, blocker = _read_regular(
                    raw,
                    result[1],
                    kind,
                    root=workspace.script_root(result[1]),
                    dialect=_script_dialect(kind, inv.program),
                    issues=issues,
                    char_limit=_SCRIPT_CHAR_LIMIT if workspace.host_home and dialect in {"sh", "bash"} else _EXECUTION_LIMIT,
                )
                if blocker == "R1":
                    issues.add("interpreter")
            if snap is not None:
                identity = _interpreter(snap, inv.words[0], kind == "shebang") if workspace.host_home else ()
                if not identity and len(snap.text) > _EXECUTION_LIMIT:
                    issues.add("interpreter")
                link = _identity(result[1].lstat()) if result is not None and workspace.host_home else ()
                found.append(replace(
                    snap, cwd=here, cwd_identity=workspace.host_script_directory_id(here),
                    interpreter=identity, link_identity=link,
                ))
            elif required:
                raise ValueError("Required local script is unavailable in the bound workspace")
    if candidates > 1:
        issues.add("multiple_scripts")
    if issues and any(len(s.text) > _EXECUTION_LIMIT for s in found):
        # These scripts were read in full. Keep the size statistic separate
        # from a real character limit failure reported by _read_regular.
        issues.add("long_script")
    if candidates > len(found) and not issues.intersection({"interpreter", "script_bytes", "script_chars"}):
        issues.add("script_unavailable")
    return ScriptInspection(tuple(found), bool(candidates), tuple(sorted(issues)))


def local_script_inputs(
    tree: ShellText, workspace: ScriptWorkspace, *, required: bool = False
) -> tuple[LocalScript, ...]:
    return inspect_local_scripts(tree, workspace, required=required).inputs
