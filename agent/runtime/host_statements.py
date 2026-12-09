"""Prepare versioned host writes only for forms whose operands and bytes can be frozen."""

from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from . import approved_file_write
from .approved_file_write import BoundFile, execution_file_version


def _expression(bound, target, value, append, result):
    if bound.anchor != bound.path.parent:
        raise ValueError("Create the parent directory before issuing a protected host write")
    if bound.raw_path.is_symlink() and value is None:
        raise ValueError("Cannot preserve protected symlink deletion semantics")
    if value is not None and bound.before is not None and bound.path.stat().st_nlink > 1:
        raise ValueError("The protected file has multiple links; use a dedicated file operation")
    if guest_write := getattr(bound, "guest_write", None):
        return guest_write(target, value, append, result)
    helper = str(Path(approved_file_write.__file__).resolve())
    return (
        f"__import__('runpy').run_path({helper!r})['apply_execution_write']("
        f"{execution_file_version(bound)!r}, {target}, {value!r}, {append!r}, {result!r})"
    )


def _shell_string(words, dialect):
    if dialect == "cmd":
        # CMD has an additional expansion/quoting pass. Use only an ASCII token
        # for the Python program so the command processor sees no user data.
        import base64

        program = base64.b64encode(words[-1].encode()).decode("ascii")
        return subprocess.list2cmdline([*words[:-1], "import base64;exec(base64.b64decode('" + program + "'))"])
    if dialect == "powershell":
        return "& " + " ".join("'" + w.replace("'", "''") + "'" for w in words)
    return shlex.join(words)


def transfer_expression(src_name, dst_name, cwd, ns, action, *, allow_directory, destination_result, mounted=None):
    if ns is None or not (ns.host_home or mounted) or cwd is None:
        raise ValueError("Cannot bind both transfer paths in this execution namespace")
    guest_pair = None
    if mounted:
        src_guest, src_real, src, _ = mounted.mount.resolve(src_name, cwd)
        dst_guest, dst_real, dst, _ = mounted.mount.resolve(dst_name, cwd)
        if src is None or dst is None or src_guest != src_real or dst_guest != dst_real:
            raise ValueError("Bind both regular transfer operands explicitly inside the same mount")
        if allow_directory and dst.is_dir():
            dst_guest = dst_guest / src.name
        guest_pair = (src_guest, dst_guest)
    else:
        src, dst = Path(cwd) / src_name, Path(cwd) / dst_name
    if allow_directory and dst.is_dir():
        dst = dst / src.name
    if (
        src.is_symlink()
        or dst.is_symlink()
        or not src.is_file()
        or src.stat().st_size > 4 * 1024 * 1024
        or not dst.parent.is_dir()
        or dst.exists()
        and not dst.is_file()
        or dst.exists()
        and dst.stat().st_size > 4 * 1024 * 1024
        or ns.may_read
        and (not ns.may_read(src) or not ns.may_read(dst))
    ):
        raise ValueError("Cannot bind these transfer operands; use the versioned file tools")
    if src.stat().st_nlink != 1 or dst.exists() and dst.stat().st_nlink != 1:
        raise ValueError("Cannot preserve multiple hard links in this file transfer")
    bounds = [BoundFile.capture(str(p), p, p.resolve()) for p in (src, dst)]
    versions = [execution_file_version(b) for b in bounds]
    helper = str(Path(approved_file_write.__file__).resolve())
    expression = (
        f"__import__('runpy').run_path({helper!r})['apply_execution_transfer']("
        f"{versions[0]!r}, {versions[1]!r}, {str(src)!r}, {str(dst)!r}, {action!r})"
    )
    if guest_pair and mounted is not None:
        left, right = map(str, guest_pair)
        for guest, bound in zip((left, right), bounds):
            mounted.checks["paths"][guest] = [guest, False]
            mounted.checks["files"][guest] = [guest, bound.before.digest if bound.before else None]
        expression = (
            f"__import__('runpy').run_path(__import__('os').environ['ASTRA_MOUNT_HELPER'])"
            f"['transfer_checked']({left!r}, {right!r}, {action!r})"
        )
    if destination_result:
        expression = f"({expression}, {destination_result})[1]"
    return expression, bounds


def shell_write(command, invocation, targets, dialect, cwd, ns, mounted=None):
    if dialect == "wsl" and os.name == "nt":
        raise ValueError("Use a version-checked file tool for this write across the WSL mount")
    if command.substitutions or invocation.wrappers or invocation.assignments:
        raise ValueError("Cannot bind all effects of this protected shell write")
    program, words = invocation.program.lower(), invocation.words[1:]
    if program in {"cp", "mv"} and not command.redirections:
        operands = words[1:] if words[:1] == ["--"] else words
        if len(operands) == 2 and not any(w.startswith("-") or any(c in w for c in "$*?[{}") for w in operands):
            expression, bounds = transfer_expression(
                operands[0],
                operands[1],
                cwd,
                ns,
                "copy" if program == "cp" else "move",
                allow_directory=True,
                destination_result=None,
                mounted=mounted,
            )
            return (
                _shell_string(["python3" if mounted else sys.executable, "-I", "-c", expression], dialect),
                None,
                bounds,
            )
    if len(targets) != 1:
        raise ValueError("Cannot bind all protected targets; use the versioned file tools")
    (bound,) = targets
    raw = "".join(command.raw_words)
    if any(c in raw for c in ("$", chr(96))) or program == "printf" and any("\\" in v for v in words[1:]):
        raise ValueError("Cannot bind computed protected shell output")
    value = None
    append = False
    if command.redirections:
        if dialect in {"cmd", "powershell"}:
            raise ValueError("Use a version-checked file tool for native redirects with shell-specific encoding")
        for raw_word in command.raw_words:
            if any(char in raw_word for char in "*?[]{}~") and not (
                len(raw_word) > 1 and raw_word[0] == raw_word[-1] and raw_word[0] in {"'", '"'}
            ):
                raise ValueError("Cannot bind pathname or brace expansion in protected output")
        if (
            len(command.redirections) != 1
            or command.redirections[0].operator not in {">", ">|", ">>"}
            or command.redirections[0].descriptor not in {"", "1"}
        ):
            raise ValueError("Cannot bind this protected redirection")
        append = command.redirections[0].operator == ">>"
        if (
            program == "echo"
            and not any("\\" in w for w in words)
            and not any(re.fullmatch(r"-[enE]+", w) for w in words[:1] if w != "-n")
        ):
            newline = not words or words[0] != "-n"
            value = " ".join(words if newline else words[1:]) + ("\n" if newline else "")
        elif program == "printf" and words:
            fmt, *args = words
            if fmt in {"%s", "%s\\n"}:
                value = "".join(w + ("\n" if fmt.endswith("\\n") else "") for w in args or [""])
            elif len(words) == 1 and "%" not in fmt and "\\" not in fmt and not fmt.startswith("-"):
                value = fmt
        elif not program or program == ":":
            value = ""
        if value is None:
            raise ValueError("Use a file tool to bind the bytes of this protected redirection")
        data = value.encode("utf-8")
    elif program in {"rm", "unlink", "del", "erase", "remove-item", "ri"}:
        if len([arg for arg in words if not arg.startswith("-") and arg.lower() not in {"/f", "/q", "/s"}]) != 1:
            raise ValueError("Use a file tool to bind all deletion targets")
        if bound.before is None and not any("f" in a for a in words if a.startswith("-")):
            raise ValueError("Protected delete target is missing")
        data = None
    else:
        raise ValueError("Use a version-checked file tool for this protected operation")
    expression = _expression(bound, repr(getattr(bound, "guest_raw", str(bound.raw_path))), data, append, None)
    return (
        _shell_string(["python3" if hasattr(bound, "guest_raw") else sys.executable, "-I", "-c", expression], dialect),
        data,
        (),
    )


def python_write(source, span, node, parents, target: BoundFile, call, method):
    """Return a source range and a replacement expression with identical simple-write result."""
    args = node.args
    kw = {item.arg: item.value for item in node.keywords}

    def literal(n):
        return n.value if isinstance(n, ast.Constant) else None

    def segment(n):
        start, end = span(n)
        return source[start:end]

    actual = ""
    append = False
    value = None
    if method in {"write_text", "write_bytes"}:
        actual = segment(node.func.value)
        value = literal(args[0] if args else kw.get("data"))
        if len(args) > 2 or set(kw) - {"encoding", "data"} or method == "write_bytes" and not isinstance(value, bytes):
            raise ValueError("Use a file tool to bind these Python write options")
        encoding = literal(args[1] if len(args) > 1 else kw.get("encoding")) or "utf-8"
        if (
            not isinstance(encoding, str)
            or not isinstance(value, (str, bytes))
            or encoding.lower().replace("-", "") not in {"utf8", "ascii"}
        ):
            raise ValueError("Use a file tool to bind the bytes of this Python write")
        data = (
            value
            if isinstance(value, bytes)
            else value.replace("\n", "\n" if hasattr(target, "guest_raw") else os.linesep).encode(encoding)
        )
        result = len(value)
    elif call in {"open", "builtins.open", "io.open"} or method == "open":
        builtin = call in {"open", "builtins.open", "io.open"}
        actual = segment((args[0] if args else kw["file"]) if builtin else node.func.value)
        options = args[int(builtin) :]
        mode = literal(options[0] if options else kw.get("mode"))
        if (
            mode not in {"w", "wt", "wb", "a", "at", "ab", "x", "xb"}
            or len(options) > 1
            or set(kw) - {"file", "mode", "encoding"}
        ):
            raise ValueError("Cannot bind this protected open mode")
        if mode.startswith("x") and target.before is not None:
            raise ValueError("Protected output already exists")
        append = mode.startswith("a")
        attr = parents.get(node)
        outer = parents.get(attr)
        if (
            isinstance(attr, ast.Attribute)
            and attr.attr == "write"
            and isinstance(outer, ast.Call)
            and len(outer.args) == 1
        ):
            value = literal(outer.args[0])
            node = outer
        elif isinstance(attr, ast.withitem):
            block = parents.get(attr)
            if not (
                isinstance(attr.optional_vars, ast.Name)
                and isinstance(block, ast.With)
                and len(block.items) == 1
                and len(block.body) == 1
                and isinstance(block.body[0], ast.Expr)
            ):
                raise ValueError("Cannot bind the effects of this protected file handle")
            write = block.body[0].value
            if not (
                isinstance(write, ast.Call)
                and isinstance(write.func, ast.Attribute)
                and write.func.attr == "write"
                and isinstance(write.func.value, ast.Name)
                and write.func.value.id == attr.optional_vars.id
                and len(write.args) == 1
            ):
                raise ValueError("Cannot bind the effects of this protected file handle")
            node, value = block, literal(write.args[0])
        else:
            raise ValueError("Use a version-checked file tool for an escaping protected handle")
        if not isinstance(value, (str, bytes)) or (isinstance(value, bytes) != ("b" in mode)):
            raise ValueError("Cannot bind the bytes of this protected file write")
        encoding = literal(kw.get("encoding")) or "utf-8"
        if not isinstance(encoding, str) or encoding.lower().replace("-", "") not in {"utf8", "ascii"}:
            raise ValueError("Unsupported protected file encoding")
        data = (
            value
            if isinstance(value, bytes)
            else value.replace("\n", "\n" if hasattr(target, "guest_raw") else os.linesep).encode(encoding)
        )
        result = len(value)
    elif call in {"os.unlink", "os.remove"} or method == "unlink":
        actual = segment((args[0] if args else kw["path"]) if call in {"os.unlink", "os.remove"} else node.func.value)
        if target.before is None and not literal(kw.get("missing_ok")):
            raise ValueError("Protected delete target is missing")
        data, result = None, None
    else:
        raise ValueError("Use a version-checked file tool for this protected operation")
    start, end = span(node)
    return start, end, _expression(target, actual, data, append, result), data
