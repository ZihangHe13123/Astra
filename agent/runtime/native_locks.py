"""Compile pinned dependency metadata into a finite, non-executable download list."""

from __future__ import annotations

import base64
from collections import defaultdict, deque
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import platform
import re
import sys
import tomllib

from .json_preferences import unique_object

NPM = "registry.npmjs.org"
PYPI = "files.pythonhosted.org"
MAX_PACKAGES = 2048
MAX_FILE = 128 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024


@dataclass(frozen=True)
class Artifact:
    name: str
    version: str
    url: str
    algorithm: str
    digest: str
    size: int | None = None

    @property
    def filename(self) -> str:
        # Scoped npm names can have identical tarball basenames.
        return self.digest + ".tgz" if self.algorithm == "sha512" else self.url.rsplit("/", 1)[1]

    @property
    def label(self) -> str:
        return f"{self.name}@{self.version}"


def _limited(items: list[Artifact]) -> tuple[Artifact, ...]:
    unique = {}
    for item in items:
        if item.url in unique and unique[item.url] != item:
            raise ValueError("Conflicting hashes for the same package URL")
        unique[item.url] = item
    if not unique:
        raise ValueError("No eligible locked dependencies for this platform")
    if len(unique) > MAX_PACKAGES or sum(a.size or 0 for a in unique.values()) > MAX_TOTAL:
        raise ValueError("Native dependency batch exceeds the package count or size limit")
    return tuple(unique.values())


_NPM_NAME = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
_NPM_VERSION = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"


def _matches(values, target):
    if not values or not target:
        return True
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("Invalid npm platform selector")
    return "!" + target not in values and (target in values or all(v.startswith("!") for v in values))


def npm_packages(raw: bytes, manifest: bytes) -> tuple[tuple[Artifact, ...], tuple[str, ...]]:
    lock = json.loads(raw, object_pairs_hook=unique_object)
    project = json.loads(manifest, object_pairs_hook=unique_object)
    if lock.get("lockfileVersion") not in (2, 3) or not isinstance(lock.get("packages"), dict):
        raise ValueError("Use package-lock.json version 2 or 3 with a packages table")
    entries = lock["packages"]
    if len(entries) > 10_000:
        raise ValueError("Too many lockfile entries")
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        if project.get(key, {}) != entries[""].get(key, {}):
            raise ValueError(f"package.json and package-lock.json disagree on {key}")
    os_name = "linux" if sys.platform == "win32" else sys.platform
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if sys.platform == "win32":
        arch = None  # WSL2 processes can use a different architecture.
    items = []
    links = set()
    for key, item in entries.items():
        if not key or "node_modules/" not in key:
            continue
        if not re.fullmatch(rf"(?:node_modules/{_NPM_NAME}/)*node_modules/{_NPM_NAME}", key, re.ASCII):
            raise ValueError("Unsupported npm package location")
        name = item.get("name", key.rsplit("node_modules/", 1)[1])
        if len(name) > 214 or not re.fullmatch(_NPM_NAME, name):
            raise ValueError("Invalid npm package name")
        if item.get("link") is True:
            local = item["resolved"]
            if (not local or not re.fullmatch(r"[\w./-]+", local) or PurePosixPath(local).is_absolute()
                    or local not in entries or entries[local].get("name") != name or "resolved" in entries[local]):
                raise ValueError("Only locked local npm workspace links are supported")
            links.add(local)
            continue
        version = item.get("version", "")
        if len(version) > 128 or not re.fullmatch(_NPM_VERSION, version, re.ASCII):
            raise ValueError(f"{name} needs an exact npm version")
        expected = f"https://{NPM}/{name}/-/{name.split('/')[-1]}-{version}.tgz"
        if item.get("resolved") != expected:
            raise ValueError(f"{name} needs its canonical HTTPS npm registry tarball")
        integrity = item.get("integrity", "")
        if not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", integrity):
            raise ValueError(f"{name} needs one SHA-512 integrity value")
        digest = base64.b64decode(integrity[7:], validate=True)
        if base64.b64encode(digest).decode() != integrity[7:]:
            raise ValueError(f"Invalid SHA-512 integrity for {name}")
        if item.get("optional") is True and not (
            _matches(item.get("os"), os_name) and _matches(item.get("cpu"), arch)
        ):
            continue
        items.append(Artifact(name, version, expected, "sha512", digest.hex()))
    if any(key and "node_modules/" not in key and key not in links for key in entries):
        raise ValueError("Unsupported unlinked npm workspace entry")
    return _limited(items), tuple(sorted(links))


@dataclass(frozen=True)
class PythonTarget:
    environment: dict[str, str]
    tags: tuple[str, ...]


def python_wheels(raw: bytes, target: PythonTarget | None = None) -> tuple[Artifact, ...]:
    """Select only the default root's active transitive closure, never an sdist."""
    from packaging.markers import Marker, default_environment
    from packaging.specifiers import SpecifierSet
    from packaging.tags import sys_tags
    from packaging.utils import canonicalize_name, parse_wheel_filename
    from packaging.version import Version

    if sys.platform == "win32" and target is None:
        raise ValueError("Cannot select WSL2 wheels from Windows Python tags")
    lock = tomllib.loads(raw.decode("utf-8"))
    if lock.get("version") != 1 or len(lock["package"]) > 10_000:
        raise ValueError("Use a supported uv.lock version 1")
    env = target.environment if target else {k: str(v) for k, v in default_environment().items()}
    if not SpecifierSet(lock.get("requires-python", "")).contains(env["python_full_version"]):
        raise ValueError("This Native Python does not satisfy requires-python")
    tags = {tag: rank for rank, tag in enumerate(target.tags if target else map(str, sys_tags()))}
    roots = []
    by_name = defaultdict(list)
    for package in lock["package"]:
        if package["source"] in ({"editable": "."}, {"virtual": "."}):
            roots.append(package)
        by_name[canonicalize_name(package["name"], validate=True)].append(package)
    if len(roots) != 1:
        raise ValueError("uv.lock needs one local project root")
    pending = deque(roots[0].get("dependencies", []))
    selected: dict[str, Artifact] = {}
    expanded = set()
    count = 0
    while pending:
        count += 1
        if count > 50_000:
            raise ValueError("Too many uv dependency edges")
        edge = pending.popleft()
        if "marker" in edge and not Marker(edge["marker"]).evaluate(env):
            continue
        name = canonicalize_name(edge["name"], validate=True)
        matches = [p for p in by_name[name]
                   if ("version" not in edge or p["version"] == edge["version"])
                   and ("source" not in edge or p["source"] == edge["source"])
                   and (not p.get("resolution-markers") or any(Marker(m).evaluate(env) for m in p["resolution-markers"]))]
        if len(matches) != 1 or matches[0]["source"] != {"registry": "https://pypi.org/simple"}:
            raise ValueError(f"{name} needs exactly one public PyPI version for this environment")
        package = matches[0]
        version = str(Version(package["version"]))
        if name in selected and version != selected[name].version:
            raise ValueError(f"Conflicting uv versions of {name}")
        if name not in selected:
            best = None
            for wheel in package.get("wheels", []):
                url = wheel["url"]
                if not re.fullmatch(
                    r"https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/[\w.+-]+\.whl",
                    url, re.ASCII,
                ):
                    raise ValueError(f"Invalid PyPI download location for {name}")
                parsed, release, _, supported = parse_wheel_filename(url.rsplit("/", 1)[1])
                if parsed != name or release != Version(version):
                    raise ValueError(f"Wheel name or version does not match {name}")
                rank = min((tags[str(tag)] for tag in supported if str(tag) in tags), default=None)
                if rank is None or (best and rank >= best[0]):
                    continue
                if not re.fullmatch("sha256:[0-9a-f]{64}", wheel.get("hash", "")):
                    raise ValueError(f"{name} needs a locked SHA-256")
                size = wheel.get("size")
                if size is not None and (type(size) is not int or not 0 < size <= MAX_FILE):
                    raise ValueError(f"Invalid or excessive wheel size for {name}")
                best = rank, Artifact(name, version, url, "sha256", wheel["hash"][7:], size)
            if not best:
                raise ValueError(f"No compatible locked wheel for {name}=={version}. Source builds are disabled.")
            selected[name] = best[1]
            pending.extend(package.get("dependencies", []))
        for extra in edge.get("extra", ()):
            if (name, extra) not in expanded:
                pending.extend(package["optional-dependencies"][extra])
                expanded.add((name, extra))
    return _limited(list(selected.values()))
