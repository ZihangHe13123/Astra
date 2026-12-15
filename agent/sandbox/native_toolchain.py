"""Narrow read-only imports for developer tools outside the macOS system paths."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
import sys

from .native_git import path_stamp

# Only installed entry points. Do not read shell startup files, run shims on
# the host, or add the user's bin or an entire version manager to Seatbelt.
_PACKAGES = {
    "npm": ("npm", ("npm-cli.js",)),
    "npx": ("npm", ("npx-cli.js",)),
    "pnpm": ("pnpm", ("pnpm.cjs", "pnpm.mjs", "pnpm.js")),
}
_TOOLS = ("node", "uv", "uvx", *_PACKAGES)


@dataclass(frozen=True)
class NativeTool:
    name: str
    source: str
    executable: str
    package: str
    identity: tuple[tuple[int, int, int, int], ...]

    def verify(self) -> None:
        if _binding(Path(self.source)) != self:
            raise ValueError(f"Native toolchain changed before launch ({self.name})")

    @classmethod
    def from_record(cls, record: dict) -> NativeTool:
        return cls(**{**record, "identity": tuple(map(tuple, record["identity"]))})


def _trusted(info: os.stat_result) -> bool:
    return sys.platform == "darwin" and info.st_uid in (0, os.getuid()) and not info.st_mode & 0o022


def _binding(source: Path) -> NativeTool | None:
    """Bind a real executable, and for a JS CLI just its own package tree."""
    name = source.name
    if name not in _TOOLS:
        return None
    try:
        if not source.is_absolute() or not _trusted(source.parent.stat()):
            return None
        target = source.resolve(strict=True)
        home = Path.home().resolve()
        if not (target.is_relative_to(home) or target.is_relative_to("/usr/local")):
            return None
        info = target.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not _trusted(info)
            or not os.access(target, os.X_OK)
            or target.parent.name != "bin"
        ):
            return None
        package = ""
        paths = [source, target]
        if name in _PACKAGES:
            expected, scripts = _PACKAGES[name]
            root = target.parent.parent
            if (
                target.name not in scripts
                or root.name != expected
                or root.parent.name != "node_modules"
                or root.parent.parent.name != "lib"
            ):
                return None
            manifest = (root / "package.json").lstat()
            if not stat.S_ISREG(manifest.st_mode) or manifest.st_nlink != 1 or not _trusted(manifest):
                return None
            package = str(root)
            paths.extend((root, root / "package.json"))
        elif target.name != name:
            return None
        # A package or executable reached through a writable-by-others
        # installation directory is not a trusted source of extra read rights.
        for directory in target.parents:
            if directory in (home, Path("/usr/local")):
                break
            if not _trusted(directory.stat()):
                return None
        stamps = tuple(stamp for path in paths if (stamp := path_stamp(path)) is not None)
        if len(stamps) == len(paths):
            return NativeTool(name, str(source), str(target), package, stamps)
        return None
    except (OSError, RuntimeError, ValueError):
        return None


def discover(writable, private) -> tuple[NativeTool, ...]:
    home = Path.home().resolve()
    # GUI launches may omit ~/.local/bin. Only consult PATH for the active
    # version in known Node managers, never arbitrary PATH entries or cwd.
    default_bin = home / ".local/bin"
    bins = []
    managers = (home / ".nvm/versions/node", home / ".local/share/fnm/node-versions", home / ".volta/tools/image/node")
    for raw in os.get_exec_path():
        path = Path(raw)
        if path == default_bin or (
            path.name == "bin" and ".." not in path.parts and any(path.is_relative_to(prefix) for prefix in managers)
        ):
            bins.append(path)
    bins.extend((default_bin, Path("/usr/local/bin")))
    # The policy builder already includes both lexical names and physical paths.
    denied = tuple(map(Path, (*writable, *private)))
    selected = {}
    for directory in dict.fromkeys(bins):
        if any(directory.is_relative_to(p) for p in denied):
            continue
        for name in _TOOLS:
            if name in selected:
                continue
            source = directory / name
            if source in denied:
                continue
            tool = _binding(source)
            if tool is None:
                continue
            grant = Path(tool.package or tool.executable)
            if any(grant.is_relative_to(p) or p.is_relative_to(grant) for p in denied):
                continue
            selected[name] = tool
    return tuple(selected.values())


def describe(tools: tuple[NativeTool, ...], search: str) -> str:
    """Report discoverability at the selected boundary, without running binaries."""
    imported = {t.name for t in tools}
    found, restricted, missing = [], [], []
    for name in ("python", "git", *_TOOLS):
        if name in imported or shutil.which(name, path=search):
            found.append(name)
        elif shutil.which(name):
            restricted.append(name)
        else:
            missing.append(name)
    rows = [("Native PATH", found), ("Host only", restricted), ("Not found", missing)]
    return "\n".join(f"{label} · {', '.join(names)}" for label, names in rows if names)
