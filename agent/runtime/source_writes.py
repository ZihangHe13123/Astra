"""Which source files in the workspace a shell command or Python snippet writes, read from its syntax.

Only a destination known to be inside the workspace counts. One outside it, or one that only
running the command can tell (``"$DIR/x.py"``), is none of the edit journal's business.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterator
from pathlib import Path, PurePath

from .auto_review import _SHELL_WRITE_REDIRECTIONS, _write_targets
from .shell_parse import Invocation, ParserBudgetExceeded, ShellCommand, ShellText, inspect_shell
from .shell_scripts import _command_cwd, _shell_path, script_commands

GIT_APPLY_TARGETS = "<paths selected by git apply>"
_CODE_FILE = re.compile(r"\.(?:py|[jt]sx?)", re.IGNORECASE)
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?|py")
# Report on a patch, or change only the index: the files stay as they are.
_GIT_APPLY_READS = {"--check", "--stat", "--numstat", "--summary", "--cached"}


def workspace_source_writes(tool: str, args: dict, workspace: Path) -> dict[str, str]:
    """Each source file inside ``workspace`` the call writes, with how it writes it."""
    found: dict[str, str] = {}

    def note(raw: str, cwd: Path | None, how: str) -> None:
        path = _resolved(raw, cwd)
        if path is not None and path.is_relative_to(workspace) and _CODE_FILE.fullmatch(path.suffix):
            found.setdefault(path.relative_to(workspace).as_posix(), how)

    if tool == "execute_python":
        for raw, how in _python_writes(str(args.get("code") or "")):
            note(raw, workspace, how)
        return found
    source = str(args.get("command") or "")
    if os.name == "nt":
        source = re.sub(r"\\(?=[\w.])", "/", source)  # A path separator there, an escape to the parser.
    try:
        tree = inspect_shell(source)
        for command, call, cwd in _commands(tree, _resolved(str(args.get("workdir") or "."), workspace)):
            program, words = call.program.casefold().removesuffix(".exe"), call.words[1:]
            for redirection in command.redirections:
                if redirection.operator in _SHELL_WRITE_REDIRECTIONS:
                    note(redirection.target, cwd, "shell output redirection")
            if program == "sed":
                for raw in _write_targets(program, words):
                    note(raw, cwd, "sed in-place edit")
            elif program in {"set-content", "add-content", "out-file"}:
                note(_powershell_path(words), cwd, f"PowerShell {program}")
            elif _PYTHON.fullmatch(program):
                for raw, how in _python_writes(_inline_python(command, words)):
                    note(raw, cwd, how)
            elif call.git is not None and call.git.params[:1] == ["apply"]:
                repository = _command_cwd(cwd, call.git.directories)
                if (repository is not None and repository.resolve().is_relative_to(workspace)
                        and not _GIT_APPLY_READS.intersection(call.git.params)):
                    found[GIT_APPLY_TARGETS] = "git apply bypasses the file edit journal"
    except (ValueError, ParserBudgetExceeded):
        pass  # The shell tool's own inspection reports a command it cannot read.
    return found


def _commands(tree: ShellText, cwd: Path | None) -> Iterator[tuple[ShellCommand, Invocation, Path | None]]:
    """Every simple command with the directory it runs in, those inside ``bash -c`` and the like too."""
    for command, call, here in script_commands(tree, cwd):
        yield command, call, here
        for nested in (command.inline, *command.nested_programs):
            if nested is not None:
                yield from _commands(nested, here)


def _resolved(raw: str, cwd: Path | None) -> Path | None:
    from .tools.files import _clean_path

    try:
        path = _shell_path(_clean_path(raw), cwd) if raw else None
        return path.resolve() if path is not None else None
    except (OSError, RuntimeError, ValueError):
        return None


def _powershell_path(words: list[str]) -> str:
    for option, value in zip(words, words[1:]):
        if option.casefold() in {"-literalpath", "-filepath", "-path"}:
            return value
    return words[0] if words else ""


def _inline_python(command: ShellCommand, words: list[str]) -> str:
    if "-c" in words[:-1]:
        return words[words.index("-c") + 1]
    return command.documents[-1].body if command.documents else ""


def _python_writes(code: str) -> Iterator[tuple[str, str]]:
    """The spelled-out destinations of ``open`` in a write mode and of ``Path.write_text/bytes``."""
    try:
        nodes = list(ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return
    bound: dict[str, list[ast.expr]] = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            for name in node.targets:
                if isinstance(name, ast.Name):
                    bound.setdefault(name.id, []).append(node.value)

    def text(node: ast.AST | None, depth: int = 0) -> str | None:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if depth > 16:
            return None
        if isinstance(node, ast.Name):
            values = bound.get(node.id, [])
            return text(values[0], depth + 1) if len(values) == 1 else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts: list[ast.expr] = [node.left, node.right]
        elif isinstance(node, ast.Call) and ast.unparse(node.func) in {"Path", "pathlib.Path", "os.path.join"}:
            parts = node.args
        else:
            return None
        pieces = [piece for part in parts if (piece := text(part, depth + 1)) is not None]
        return str(PurePath(*pieces)) if pieces and len(pieces) == len(parts) else None

    moves = any(isinstance(node, ast.Attribute) and node.attr == "chdir" for node in nodes)
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        target, how = None, ""
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"write_text", "write_bytes"}:
            target, how = text(node.func.value), "Path.write_text/write_bytes"
        elif node.args and ast.unparse(node.func) in {"open", "io.open"}:
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
            if set("wax+").intersection(text(mode) or ""):
                target, how = text(node.args[0]), "Python open(..., write-mode)"
        if target is not None and (PurePath(target).is_absolute() or not moves):
            yield target, how
