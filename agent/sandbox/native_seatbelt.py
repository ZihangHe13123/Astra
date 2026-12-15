"""Generate the macOS Seatbelt profile and its minimal child environment."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .native_policy import INSTRUCTION_NAMES, PROJECT_CONFIG_FILES, PROJECT_RULE_DIRS, NativeSandboxPolicy

LAUNCHER = "/usr/bin/sandbox-exec"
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


def profile(policy: NativeSandboxPolicy, scratch: Path):
    rules = [
        "(version 1)",
        "(deny default file-link)",
        '(import "dyld-support.sb")',
        "(allow process-exec* process-fork sysctl-read)",
        "(allow signal process-info* (target self) (target children))",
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
    if policy.toolchain:
        rule("deny", "file-write*", "subpath", [scratch / "tools"])
    rule("deny", "file-read* file-write* file-map-executable", "subpath", policy.private)
    rule("deny", "file-write*", "subpath", policy.readonly)
    rule("deny", "file-write-unlink", "literal", policy.fixed_entries)
    protected = [*INSTRUCTION_NAMES, ".git", *("/".join(pair) for pair in PROJECT_CONFIG_FILES | PROJECT_RULE_DIRS)]
    regex = "/(" + "|".join(map(_folded, sorted(protected))) + ")(/|$)"
    work_roots = " ".join(f"(subpath {_quoted(p)})" for p in policy.writable)
    rules.append(f'(deny file-write* (require-all (require-any {work_roots}) (regex #"{regex}")))')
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
    }
