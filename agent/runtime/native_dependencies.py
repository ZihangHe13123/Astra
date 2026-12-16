"""One immutable lockfile selection shared by the preview, card and Native installer."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys

from agent.sandbox.native import NativeSandbox, native_invocation
from agent.sandbox.native_policy import DirectoryAccess, NativeSandboxPolicy, directory_identity, path_stamp
from agent.sandbox.native_probe import scratch_directory
from .async_io import durable_io
from .native_inputs import read_input, visible as _visible
from .instance_lock import InstanceAlreadyRunning, InstanceLock
from .native_artifacts import Cache
from .native_locks import Artifact, NPM, PYPI, PythonTarget, npm_packages, python_wheels

_WSL_TAGS = """import json
try:
    from packaging import markers, tags
except ImportError:
    from pip._vendor.packaging import markers, tags
print(json.dumps([markers.default_environment(), [str(t) for t in tags.sys_tags()]]))
"""


async def wsl_target(native: NativeSandbox) -> PythonTarget:
    """Ask the sandbox's isolated system Python for the distro's actual marker and ABI tags."""
    result = await native.execute_shell("/usr/bin/python3 -I -c " + shlex.quote(_WSL_TAGS))
    if result["exit_code"] or len(result["output"]) > 180_000:
        raise ValueError("Cannot verify WSL2 Python wheel tags. Install packaging for the distro's system Python.")
    env, tags = json.loads(result["output"])
    if (not isinstance(env, dict) or env.get("sys_platform") != "linux" or "python_full_version" not in env
            or not all(isinstance(v, str) for v in env.values()) or not isinstance(tags, list) or not tags
            or not all(isinstance(tag, str) for tag in tags)):
        raise ValueError("Invalid Python environment returned by the Native guest")
    return PythonTarget(env, tuple(tags))


def _project_key(root, project):
    identities = (directory_identity(root), directory_identity(project))
    return hashlib.sha256(json.dumps(identities, default=str).encode()).hexdigest()


class MissingNpmManifest(ValueError):
    """A package-lock.json requires the project and local package manifests."""


def _read(policy: NativeSandboxPolicy, path: Path) -> bytes:
    try:
        return read_input(policy, path)
    except FileNotFoundError as exc:
        if path.name != "package.json":
            raise
        relative = path.relative_to(policy.workspace).as_posix()
        raise MissingNpmManifest(f"Missing {relative!r} required by package-lock.json.") from exc


@dataclass(frozen=True)
class Plan:
    policy: NativeSandboxPolicy
    lock: Path
    inputs: tuple[tuple[Path, str], ...]
    target: Path
    target_stamp: tuple[int, int, int, int] | None
    cache: Cache
    packages: tuple[Artifact, ...]
    missing: tuple[Artifact, ...]
    cached_bytes: int
    scripts: bool

    @property
    def relative(self):
        return self.lock.relative_to(self.policy.workspace).as_posix()

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps([
            self.cache.project, self.relative, self.scripts,
            [h for path, h in self.inputs if path.name != "pyvenv.cfg"],
            [(p.url, p.digest) for p in self.packages],
        ]).encode()).hexdigest()

    def summary(self):
        return {
            "lockfile": self.relative,
            "origin": self.cache.origin,
            "plan_sha256": self.fingerprint,
            "packages": len(self.packages),
            "verified_cached": len(self.packages) - len(self.missing),
            "missing": len(self.missing),
            "missing_packages": [a.label for a in self.missing],
            "target": self.target.relative_to(self.policy.workspace).as_posix(),
            "existing_target": self.target_stamp is not None,
            "npm_scripts": self.scripts,
        }

    def verify(self):
        if _project_key(Path(self.policy.workspace), self.lock.parent) != self.cache.project:
            raise ValueError("The Native project directory changed after review")
        for path, expected in self.inputs:
            if hashlib.sha256(_read(self.policy, path)).hexdigest() != expected:
                raise ValueError("Dependency lock or manifest changed after review")
        _visible(self.policy, self.target, tree=True)
        if path_stamp(self.target) != self.target_stamp:
            raise ValueError("Install destination changed after review")

    def stage(self, folder: Path) -> None:
        self.cache.stage(self.packages, folder)
        if self.cache.origin == NPM:
            for index, (path, expected) in enumerate(self.inputs):
                snapshot = _read(self.policy, path)
                if hashlib.sha256(snapshot).hexdigest() != expected:
                    raise ValueError("The reviewed npm manifest changed during staging")
                (folder / f"input-{index}").write_bytes(snapshot)

    def command(self, stage: str) -> str:
        # Only a checked project path, a runtime-created input directory and fixed flags enter this command.
        project = self.lock.parent.relative_to(self.policy.workspace).as_posix()
        commands = ["cd -- " + shlex.quote("./" + project)]
        folder = shlex.quote(stage)
        if self.cache.origin == NPM:
            opts = '--offline --no-audit --no-fund --cache "$HOME/npm"'
            commands.append(f"npm cache add {opts} --ignore-scripts {folder}/*.tgz")
            # Populating npm's temporary cache can take seconds. Check the inputs again at the
            # point npm ci would remove node_modules, including a project's local link manifests.
            for index, (path, _) in enumerate(self.inputs):
                local = Path(os.path.relpath(path, self.lock.parent)).as_posix()
                commands.append(f"/usr/bin/cmp -s {shlex.quote('./' + local)} {folder}/input-{index}")
            commands.extend(["test ! -e npm-shrinkwrap.json", "test ! -L npm-shrinkwrap.json", "test ! -L node_modules"])
            if self.target_stamp is None:
                commands.append("test ! -e node_modules")
            commands.append(f"npm ci {opts} --ignore-scripts={'false' if self.scripts else 'true'}")
        else:
            if self.target_stamp is None:
                python = "/usr/bin/python3" if self.policy.backend == "wsl2-bwrap" else shlex.quote(str(Path(sys.executable).resolve()))
                commands.append(f"{python} -I -m venv --without-pip .venv")
            commands.append(
                "uv --offline --no-config --no-cache pip install --python .venv/bin/python "
                "--no-index --only-binary=:all: --require-hashes --link-mode copy "
                f"--find-links {folder} -r {folder}/requirements.txt"
            )
        return " && ".join(commands)


def make_plan(policy: NativeSandboxPolicy, lockfile: str, scripts: bool, *, preview=False, python_target=None) -> Plan:
    relative = Path(lockfile)
    if (relative.anchor or ".." in relative.parts or not lockfile.isprintable() or len(lockfile) > 1024
            or relative.name not in {"package-lock.json", "uv.lock"}):
        raise ValueError("Choose workspace-relative package-lock.json or uv.lock")
    root = Path(policy.workspace)
    lock = root / relative
    project = lock.parent
    _visible(policy, project)
    key = _project_key(root, project)
    inputs = {}

    def take(path: Path) -> bytes:
        data = _read(policy, path)
        inputs[path] = hashlib.sha256(data).hexdigest()
        return data

    raw = take(lock)
    if lock.name == "package-lock.json":
        origin, target = NPM, project / "node_modules"
        if os.path.lexists(project / "npm-shrinkwrap.json"):
            raise ValueError("npm-shrinkwrap.json overrides this lock. Use a project with only package-lock.json.")
        items, links = npm_packages(raw, take(project / "package.json"))
        for local in links:
            linked = Path(os.path.normpath(project / local))
            _visible(policy, linked)
            directory_identity(linked)
            take(linked / "package.json")
    else:
        if scripts:
            raise ValueError("allow_scripts applies only to npm")
        origin, target = PYPI, project / ".venv"
        if os.path.lexists(project / "pyproject.toml"):
            take(project / "pyproject.toml")
        items = python_wheels(raw, python_target)
    if not preview:
        _visible(policy, target, tree=True)
        if any(target.is_relative_to(p) for p in policy.readonly):
            raise ValueError("The install target belongs to a read-only Native root")
        if os.path.lexists(target):
            directory_identity(target)
            if origin == PYPI:
                config = take(target / "pyvenv.cfg").decode("utf-8")
                runtime = (python_target.environment["python_full_version"] if python_target else
                           ".".join(map(str, sys.version_info[:3])))
                version = re.search(r"(?m)^version(?:_info)?\s*=\s*(\d+\.\d+\.\d+)\b", config)
                if version is None or version[1] != runtime:
                    raise ValueError("The existing .venv must match the Native Python version for wheel selection")
                if not (target / "bin/python").is_file():
                    raise ValueError("The existing .venv does not contain a Python interpreter")
    cache = Cache(Path(policy.control), key, origin)
    missing, size = cache.inspect(items)
    return Plan(policy, lock, tuple(inputs.items()), target, path_stamp(target), cache, items, missing, size, scripts)


async def install(native: NativeSandbox, plan: Plan, check) -> dict:
    lock = Path(plan.policy.control) / f"dependency-install-{plan.cache.project}.lock"
    if os.path.lexists(lock):
        info = lock.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unsafe Native installation lock")
    try:
        with InstanceLock(lock):
            return await _install_locked(native, plan, check)
    except InstanceAlreadyRunning as exc:
        raise ValueError("A dependency operation is already running in this project") from exc


async def _install_locked(native: NativeSandbox, plan: Plan, check) -> dict:
    def verify():
        check()
        plan.verify()
        if (plan.lock.name == "package-lock.json" and os.path.lexists(plan.lock.parent / "npm-shrinkwrap.json")):
            raise ValueError("The npm lock selection changed during review")

    await asyncio.to_thread(verify)
    await asyncio.to_thread(native.verify_execution_policy)
    if plan.missing:
        async with asyncio.timeout(240):
            await plan.cache.download(plan.missing, plan.cached_bytes, check)
    # No process ever sees the persistent cache. Copy only selected and re-hashed bytes
    # to a disposable read-only P1 directory for this single synchronous invocation.
    with scratch_directory(plan.policy) as folder, native_invocation(new=True):
        await durable_io(plan.stage, folder)
        await asyncio.to_thread(verify)
        access = DirectoryAccess.resolve(native.workdir, str(folder), "read")
        await durable_io(native.prepare_directory, access, verify)
        policy = native.execution_policy()
        if (policy.backend, policy.distro, policy.workspace) != (
                plan.policy.backend, plan.policy.distro, plan.policy.workspace):
            raise ValueError("Native dependency installation backend changed")
        path = policy.guest_input if policy.backend == "wsl2-bwrap" else str(folder)
        if not path:
            raise ValueError("Native could not verify the guest input directory")
        return await native.execute_shell(plan.command(path))
