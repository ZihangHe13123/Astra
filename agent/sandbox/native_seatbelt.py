"""Generate the macOS Seatbelt profile and its minimal child environment."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from agent.runtime.protected_files import INSTRUCTION_NAMES, PROJECT_CONFIG_FILES, PROJECT_RULE_DIRS
from .native_policy import NativeSandboxPolicy

LAUNCHER = "/usr/bin/sandbox-exec"
SDK = "/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk"
SYSTEM_READ = (
    "/System/Library",
    "/System/iOSSupport",
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/usr/lib",
    "/usr/libexec",
    "/usr/share",
    "/Library/Apple",
    "/Library/Developer/CommandLineTools",
    "/Applications/Xcode.app/Contents/Developer",
    "/opt/homebrew/bin",
    "/opt/homebrew/opt",
    "/opt/homebrew/Cellar",
    "/private/var/db/timezone",
)

def _quoted(value):
    # Seatbelt accepts quoted UTF-8 strings with escaped quotes and backslashes.
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Cannot represent a control character in a Native policy path")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _folded(text):
    return "".join(
        "[" + c.lower() + c.upper() + "]" if c.isascii() and c.isalpha() else "[.]" if c == "." else c for c in text
    )


def profile(policy: NativeSandboxPolicy, scratch: Path, *, probe_ports: tuple[int, ...] = (),
            proxy_socket: Path | None = None):
    rules = [
        "(version 1)",
        "(deny default file-link)",
        '(import "dyld-support.sb")',
        "(allow process-exec* process-fork sysctl-read)",
        "(allow signal process-info* (target self) (target children))",
        # The named semaphores of Python's process pools. Other programs' names stay closed.
        '(allow ipc-posix-sem (ipc-posix-name-regex #"^/(mp|loky)-"))',
        "(allow file-read-metadata)",
        '(allow file-read* file-write-data (literal "/dev/null") (literal "/dev/zero"))',
        '(allow file-read* (literal "/dev/random") (literal "/dev/urandom") (literal "/private/etc/localtime"))',
        '(allow file-read-data file-write-data (subpath "/dev/fd"))',
    ]

    def rule(action, operation, matcher, names):
        if names:
            filters = " ".join(f"({matcher} {_quoted(str(p))})" for p in sorted(set(names)))
            rules.append(f"({action} {operation} {filters})")

    rule("allow", "file-read* file-map-executable", "subpath", (*SYSTEM_READ, *policy.readable, str(scratch)))
    rule("allow", "file-read* file-map-executable", "literal", {t.executable for t in policy.toolchain})
    rule("allow", "file-read* file-map-executable", "subpath", {t.package for t in policy.toolchain if t.package})
    rule("allow", "file-write*", "subpath", (*policy.writable, str(scratch)))
    if proxy_socket is not None:
        # Apple's curl initializes LibreSSL even for local HTTP over a Unix socket.
        rules.append('(allow file-read-data (literal "/private/etc/ssl/openssl.cnf"))')
    if policy.toolchain:
        rule("deny", "file-write*", "subpath", [scratch / "tools"])
    rule("deny", "file-read* file-write* file-map-executable", "subpath", policy.private)
    # Inside the project a listing still has to show such files. Elsewhere even their size and time stay private.
    roots = [Path(p) for p in (*policy.readable, *policy.writable)]
    rule("deny", "file-read-metadata", "subpath",
         [p for p in policy.private if not any(Path(p).is_relative_to(r) or r.is_relative_to(p) for r in roots)])
    rule("deny", "file-write*", "subpath", policy.readonly)
    rule("deny", "file-write-unlink", "literal", policy.fixed_entries)
    protected = [*INSTRUCTION_NAMES, ".git", *("/".join(pair) for pair in PROJECT_CONFIG_FILES | PROJECT_RULE_DIRS)]
    regex = "/(" + "|".join(map(_folded, sorted(protected))) + ")(/|$)"
    work_roots = " ".join(f"(subpath {_quoted(p)})" for p in policy.writable)
    rules.append(f'(deny file-write* (require-all (require-any {work_roots}) (regex #"{regex}")))')
    # Only the fixed trusted capability probe may try this candidate. User launches always deny TCP.
    if proxy_socket is not None:
        if probe_ports or proxy_socket != scratch / "api.sock" or not proxy_socket.is_socket():
            raise ValueError("Expected the private proxy socket for this launch")
        literal = _quoted(str(proxy_socket))
        rules.append(f"(deny file-write* (literal {literal}))")
        rules.append(f"(allow network-outbound (remote unix-socket (literal {literal})))")
    else:
        # tsx, Jupyter and others reach their own children over a socket in the temporary folder.
        directory = _quoted(str(scratch))
        rules.extend((f"(allow network-bind network-inbound (local unix-socket (subpath {directory})))",
                      f"(allow network-outbound (remote unix-socket (subpath {directory})))"))
    # A broad localhost allow followed by port denials is not reliable on all macOS versions.
    # The listener lives in the parent. Only the fixed probe needs outbound connections.
    if any(type(port) is not int or not 1 <= port <= 65535 for port in probe_ports):
        raise ValueError("Invalid Native probe port")
    allowed = sorted(set(probe_ports).difference(policy.ports))
    if allowed:
        filters = " ".join(f'(remote tcp "localhost:{port}")' for port in allowed)
        rules.append(f"(allow network-outbound {filters})")
    return "\n".join(rules) + "\n"


def search_path(work: Path, tools_dir: Path | None = None) -> str:
    path = [
        *([str(tools_dir)] if tools_dir else []),
        str(work / ".venv/bin"),
        str(Path(sys.prefix) / "bin"),
        "/Library/Developer/CommandLineTools/usr/bin",
        "/opt/homebrew/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    return os.pathsep.join(dict.fromkeys(path))


def child_environment(scratch: Path, work: Path, toolchain=()):
    tools_dir = None
    if toolchain:
        tools_dir = scratch / "tools"
        tools_dir.mkdir(mode=0o700)
        for tool in toolchain:
            (tools_dir / tool.name).symlink_to(tool.executable)
    return {
        "PATH": search_path(work, tools_dir),
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "TMP": str(scratch),
        "TEMP": str(scratch),
        "XDG_CACHE_HOME": str(scratch / "cache"),
        "XDG_CONFIG_HOME": str(scratch / "config"),
        "XDG_DATA_HOME": str(scratch / "data"),
        "PIP_CACHE_DIR": str(scratch / "pip"),
        "UV_CACHE_DIR": str(scratch / "uv"),
        "npm_config_cache": str(scratch / "npm"),
        "YARN_CACHE_FOLDER": str(scratch / "yarn"),
        "RUFF_CACHE_DIR": str(scratch / "ruff"),
        "PYTEST_ADDOPTS": "-o cache_dir=" + str(scratch / "pytest"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "LANG": "en_US.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        # search_path prefers the command line tools' own compilers, which do not look for the SDK themselves.
        **({"SDKROOT": SDK} if os.path.isdir(SDK) else {}),
    }
