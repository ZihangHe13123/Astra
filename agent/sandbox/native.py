"""Opt-in local execution under macOS Seatbelt or verified Linux namespaces."""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

from .local import LocalSandbox, _TimeLimitExceeded
from . import native_job, native_linux
from .native_control import control_directory
from .native_git import path_stamp
from .native_probe import probe, scratch_directory
from .native_policy import NativeSandboxPolicy, directory_identity
from .native_seatbelt import LAUNCHER, child_environment, profile


def _inventory_changed(watched) -> bool:
    same_leaf = getattr(watched, "same_leaf", None)

    def changed(entries):
        for path, stamp in entries:
            current = path_stamp(path)
            if current != stamp and not (same_leaf and same_leaf(path, current)):
                return True
        return False

    if sys.platform != "win32" or len(watched) < 512:
        return changed(watched.items())
    # A Windows checkout may have thousands of directory identities. Re-read
    # every witness from the filesystem before accepting the original inventory.
    from concurrent.futures import ThreadPoolExecutor

    entries = list(watched.items())
    workers = 8 if len(entries) >= 4096 else 4
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return any(pool.map(changed, (entries[i::workers] for i in range(workers))))


class NativeSandbox(LocalSandbox):
    def __init__(self, *, workdir, timeout=30, expected_policy=None, **limits):
        super().__init__(workdir=str(Path(workdir).absolute()), timeout=timeout, **limits)
        self._verified: NativeSandboxPolicy | None = None
        self._probe_lock = threading.Lock()
        self.unavailable_reason = ""
        self._root = None
        self._expected_policy = expected_policy
        self._wsl_verifier: native_linux.WSLVerifier | None = None
        self._windows_inventory = None
        if os.name == "nt":
            from .native_windows_inventory import WindowsInventory

            self._windows_inventory = WindowsInventory()

    def _release_verifier(self):
        if self._wsl_verifier is not None:
            self._wsl_verifier.close()
            self._wsl_verifier = None
        if self._windows_inventory is not None:
            self._windows_inventory.clear()
        self._verified = None

    def release_verifier(self):
        # Running jobs have independent controllers. Only the read-only
        # verifier and the NTFS watches belong to the selected mode.
        if self._windows_inventory is not None:
            with self._probe_lock:
                self._release_verifier()

    async def close(self):
        if self._windows_inventory is not None:
            await asyncio.to_thread(self.release_verifier)
        await super().close()

    @staticmethod
    def resolve_shell_environment(command, environment="auto"):
        if sys.platform == "win32":
            if environment.strip().lower() not in {"auto", "wsl"}:
                raise ValueError("Windows Native only supports WSL2 Bash. Use auto or wsl.")
            return "wsl"
        return LocalSandbox.resolve_shell_environment(command, environment)

    def process_directory(self) -> Path:
        # A workspace can contain untrusted supervisor records. Keep Native
        # manifests, output and cancellation requests under the private owner.
        identity = os.fsencode(Path(self.workdir).resolve())
        if sys.platform == "win32":
            distro = self._verified.distro if self._verified else native_linux.selected_distro()
            identity += b"\0" + distro.casefold().encode()
        key = hashlib.sha256(identity).hexdigest()
        return control_directory() / "jobs" / key

    def _output_directory(self):
        return self.process_directory() / "output"

    def supervisor_spec(self):
        policy = self.ensure_available()
        return {
            "type": "native", "workdir": self.workdir, "timeout": self.timeout,
            "max_output_bytes": self.max_output_bytes,
            "max_memory_mb": self.max_memory_mb, "max_cpu_seconds": self.max_cpu_seconds,
            "expected_policy": policy.digest,
        }

    def _inventory(self):
        inventory = self._windows_inventory
        watched = inventory.stamps() if inventory is not None else {}
        distro = native_linux.selected_distro() if sys.platform == "win32" else ""
        if distro:
            verifier = native_linux.WSLVerifier.acquire(distro, self._wsl_verifier)
            if verifier is not self._wsl_verifier:
                self._verified = None
                self._wsl_verifier = verifier

        def build(stamps):
            return NativeSandboxPolicy.build(
                self.workdir, control_directory(), stamps, distro=distro,
                inventory=inventory, controller=self._wsl_verifier,
            )

        def inspect(candidate):
            return native_linux.inspect_policy(candidate, controller=self._wsl_verifier)

        if inventory is not None and inventory.branches:
            from .native_windows_inventory import inspect_with_files

            policy, evidence = inspect_with_files(build, inspect, watched)
        else:
            policy = build(watched)
            evidence = inspect(policy) if sys.platform in {"linux", "win32"} else None
        if evidence is not None:
            policy = replace(policy, launch_identity=evidence["identity"], guest_workspace=evidence["workspace"])
        if self._expected_policy is not None and policy.digest != self._expected_policy:
            raise ValueError("Native policy changed before supervised execution")
        identity = directory_identity(Path(policy.workspace))
        if self._root is not None and self._root != identity:
            raise ValueError("Native workspace identity changed. Select the workspace again.")
        return policy, watched, identity

    def _prepare(self):
        with self._probe_lock:
            try:
                policy, watched, identity = self._inventory()
                if self._verified != policy:
                    if policy.launch_identity:
                        if native_linux.inspect_policy(policy, probe=True)["identity"] != policy.launch_identity:
                            raise ValueError("Native guest changed during verification")
                    else:
                        probe(policy)
                    # The canary itself changes directory timestamps. Rebuild
                    # after removing it and reject any change to the policy.
                    current, watched, _ = self._inventory()
                    if current != policy:
                        raise ValueError("Native policy changed during verification")
                    self._verified = policy
                    self._root = identity
                self.unavailable_reason = ""
                return policy, watched
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, TypeError, AttributeError, KeyError) as exc:
                self._release_verifier()
                self.unavailable_reason = str(exc)
                raise ValueError(f"Native unavailable: {exc}") from exc

    def ensure_available(self) -> NativeSandboxPolicy:
        return self._prepare()[0]

    @property
    def description(self):
        if self._verified is None:
            return "NativeSandbox unavailable: " + (self.unavailable_reason or "verification pending")
        if self._verified.distro:
            return (f"NativeSandbox (WSL2 {self._verified.distro}, bubblewrap, workspace writes, private loopback only)"
                    f"\nGuest workspace: {self._verified.guest_workspace}")
        if sys.platform == "linux":
            return "NativeSandbox (Linux bubblewrap, workspace writes, private loopback only)"
        return "NativeSandbox (macOS Seatbelt, workspace writes, network blocked)"

    async def execute_persistent_bash_stream(self, command, on_output=None):
        raise ValueError("Native does not support persistent Bash. Use execute_shell.")

    async def execute_python_stream(self, code, on_output=None):
        return await self._execute_native("python", code, "auto", on_output)

    async def execute_shell_stream(self, command, environment="auto", on_output=None):
        return await self._execute_native("shell", command, environment, on_output)

    async def _execute_native(self, kind, source, environment, on_output):
        if kind == "python":
            self.process_guard.check_python(source)
        else:
            self._check_dangerous(source, environment)
        policy, watched = await asyncio.to_thread(self._prepare)

        def authorize():
            # The execution owner waits for the final check before it receives
            # the program. No permission to run survives a changed workspace.
            policy.verify_launch_inputs()
            if _inventory_changed(watched):
                with self._probe_lock:
                    current, _, _ = self._inventory()
                    if current != policy:
                        raise ValueError("Native workspace changed before launch")

        if policy.launch_identity:
            result = await native_linux.run(self, policy, kind, source, on_output, authorize)
        else:
            result = await self._run_seatbelt(policy, kind, source, on_output, authorize)
        exit_code, stdout, stderr, expired = result
        if expired:
            return self._time_limit_result(_TimeLimitExceeded(stdout, stderr))
        return self._native_result(exit_code, stdout, stderr)

    async def _run_seatbelt(self, policy, kind, source, on_output, authorize):
        args = (
            [sys.executable, "-"]
            if kind == "python"
            else ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", source]
        )
        with (
            scratch_directory(policy) as scratch,
            tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=policy.control, suffix=".sb") as rules,
        ):
            rules.write(profile(policy, scratch))
            rules.flush()
            stop = threading.Event()
            loop = asyncio.get_running_loop()

            def stream(channel, value):
                if on_output is not None:
                    loop.call_soon_threadsafe(on_output, channel, value)

            execution = asyncio.create_task(
                asyncio.to_thread(
                    native_job.run,
                    policy.control,
                    [LAUNCHER, "-f", rules.name, *args],
                    policy.workspace,
                    child_environment(scratch, Path(policy.workspace), policy.toolchain),
                    authorize=authorize,
                    stdin=source.encode() if kind == "python" else b"",
                    timeout=self.timeout,
                    cpu=self.max_cpu_seconds,
                    memory_mb=self.max_memory_mb,
                    stop=stop,
                    on_output=stream,
                )
            )
            try:
                return await asyncio.shield(execution)
            except asyncio.CancelledError:
                stop.set()
                await asyncio.gather(execution, return_exceptions=True)
                raise

    def _native_result(self, exit_code, stdout, stderr):
        output, error = self._decode_limited(stdout, stderr)
        if exit_code and ("Operation not permitted" in error or "Permission denied" in error):
            error += "\nNative may have denied this operation. Check the effects before retrying."
        return {
            "output": output,
            "error": error,
            "exit_code": exit_code,
            "environment": "wsl" if sys.platform == "win32" else "posix",
            "artifact_path": self._preserve_output_artifact(stdout, stderr),
        }
