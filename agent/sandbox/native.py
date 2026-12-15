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
from . import native_job
from .native_control import control_directory
from .native_git import path_stamp
from .native_probe import probe, scratch_directory
from .native_policy import NativeSandboxPolicy, directory_identity
from .native_seatbelt import LAUNCHER, child_environment, profile


class NativeSandbox(LocalSandbox):
    def __init__(self, *, workdir, timeout=30, expected_policy=None, **limits):
        super().__init__(workdir=str(Path(workdir).absolute()), timeout=timeout, **limits)
        self._verified: NativeSandboxPolicy | None = None
        self._probe_lock = threading.Lock()
        self.unavailable_reason = ""
        self._root = None
        self._expected_policy = expected_policy

    def process_directory(self) -> Path:
        # A workspace can contain untrusted supervisor records. Keep Native
        # manifests, output and cancellation requests under the private owner.
        key = hashlib.sha256(os.fsencode(Path(self.workdir).resolve())).hexdigest()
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
        watched = {}
        policy = NativeSandboxPolicy.build(self.workdir, control_directory(), watched)
        if sys.platform == "linux":
            from . import native_bwrap, native_linux

            identity = native_bwrap.layout(native_linux.request_for(policy))[-1]
            policy = replace(policy, launch_identity=identity)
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
                    if sys.platform == "linux":
                        from . import native_linux

                        native_linux.probe(policy)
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
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, TypeError, AttributeError) as exc:
                self._verified = None
                self.unavailable_reason = str(exc)
                raise ValueError(f"Native unavailable: {exc}") from exc

    def ensure_available(self) -> NativeSandboxPolicy:
        return self._prepare()[0]

    @property
    def description(self):
        if self._verified is None:
            return "NativeSandbox unavailable: " + (self.unavailable_reason or "verification pending")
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
            if any(path_stamp(path) != stamp for path, stamp in watched.items()):
                current, _, _ = self._inventory()
                if current != policy:
                    raise ValueError("Native workspace changed before launch")

        if sys.platform == "linux":
            from . import native_linux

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
            "environment": "posix",
            "artifact_path": self._preserve_output_artifact(stdout, stderr),
        }
