"""Detached runner for background Local/Docker sandbox executions.

The frontend/backend may disappear while this process continues to own the
actual sandbox child. State and output are exchanged through bounded files
under ``.astra/processes`` so a new backend can reattach. An inherited private
handle can return the terminal result to a live caller if those files vanish.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from agent.runtime.tools.processes import unfinished_result
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(
        path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt >= 4:
                    raise
                # Windows can briefly hold the destination while another
                # process is reading or replacing the same manifest.
                time.sleep(0.01 * (2**attempt))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _sandbox_from_spec(spec: dict[str, Any], *, inherited=False):
    config = dict(spec.get("sandbox") or {})
    sandbox_type = config.pop("type", None)
    if sandbox_type == "native_host_once":
        from agent.runtime.native_elevation import HostOnce
        return HostOnce.from_spec(config, inherited=inherited)
    if sandbox_type == "native":
        from agent.sandbox.native import NativeSandbox
        return NativeSandbox.from_spec(config, inherited=inherited)
    if sandbox_type == "docker":
        # A detached supervisor owns a uniquely named reusable container.
        # Backend shutdown cannot touch it, while cancellation can still
        # explicitly remove the daemon-side container after killing docker
        # exec (killing a one-shot docker CLI alone may leave its container).
        config["reuse_container"] = True
        config["container_name"] = f"agent-supervisor-{os.getpid()}"
        return DockerSandbox(**config)
    if sandbox_type == "local":
        return LocalSandbox(**config)
    raise ValueError("Unknown or missing supervisor sandbox type")


async def _run(spec_path: Path) -> int:
    from agent.runtime.supervisor_launch import open_launch

    # The child PID is known only after Popen. Only a short proof arrives
    # through the workspace; all executable fields come from the inherited handle.
    authority = os.fstat(sys.stdin.fileno())
    if not stat.S_ISREG(authority.st_mode) or (os.name == "posix" and authority.st_nlink != 0):
        raise ValueError("Supervisor requires its private inherited launch handle")
    deadline = time.monotonic() + 3
    while not spec_path.exists() and time.monotonic() < deadline:
        await asyncio.sleep(.01)
    proof_limit = 4096 if os.name == "nt" else 256
    with spec_path.open("rb") as proof_file:
        record = proof_file.read(proof_limit + 1)
    if len(record) > proof_limit:
        raise ValueError("Invalid supervisor proof")
    proof = json.loads(record)
    import base64

    channel = base64.b64decode(proof.get("channel", ""), validate=True)
    spec = open_launch(sys.stdin.buffer, proof.get("tag", ""), os.getpid(), channel)
    if bool(channel) != (os.name == "nt" and spec.get("windows_launch_channel") is True):
        raise ValueError("The Windows launch channel does not match this process")
    sys.stdin.close()
    sys.stdin = open(os.devnull, encoding="ascii")
    manifest_path = Path(spec["manifest_path"]).resolve()
    output_path = Path(spec["output_path"]).resolve()
    stdout_path = Path(spec["stdout_path"]).resolve()
    stderr_path = Path(spec["stderr_path"]).resolve()
    cancel_path = Path(spec["cancel_path"]).resolve()
    for path in (output_path, stdout_path, stderr_path):
        path.parent.mkdir(parents=True, exist_ok=True)

    initial_manifest = _read_manifest(manifest_path)
    output_chars = int(initial_manifest.get("output_chars") or 0)
    stdout_chars = int(initial_manifest.get("stdout_chars") or 0)
    stderr_chars = int(initial_manifest.get("stderr_chars") or 0)

    # The command/code is sensitive and only needed to start execution.
    try:
        spec_path.unlink(missing_ok=True)
    except OSError:
        pass

    def update_manifest(
        status: str,
        *,
        result: dict[str, Any] | None = None,
        completed_at: float | None = None,
    ) -> None:
        payload = _read_manifest(manifest_path) or dict(initial_manifest)
        payload.update({
            "version": 2,
            "execution_owner": "supervisor",
            "supervisor_pid": os.getpid(),
            "status": status,
            "completed_at": completed_at,
            "output_chars": output_chars,
            "stdout_chars": stdout_chars,
            "stderr_chars": stderr_chars,
            "result": result,
        })
        try:
            _atomic_json_write(manifest_path, payload)
        except FileNotFoundError:
            if not spec.get("private_terminal_receipt"):
                raise
            if result is not None:
                # The parent owns this anonymous file. It is separate from the
                # sandbox's output pipes and survives deletion of project logs.
                sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=True).encode("ascii"))
                sys.stdout.buffer.flush()

    def on_output(stream: str, text: str) -> None:
        nonlocal output_chars, stdout_chars, stderr_chars
        if not text:
            return
        target = stderr_path if stream == "stderr" else stdout_path
        try:
            with target.open("a", encoding="utf-8", newline="") as handle:
                handle.write(text)
            with output_path.open("a", encoding="utf-8", newline="") as handle:
                if stream == "stderr":
                    handle.write("[stderr]\n")
                handle.write(text)
        except FileNotFoundError:
            return  # Keep draining the real command even if its logs were cleaned.
        chars = len(text)
        output_chars += chars + (9 if stream == "stderr" else 0)
        if stream == "stderr":
            stderr_chars += chars
        else:
            stdout_chars += chars
        update_manifest("running")

    from agent.runtime.approval_policy import PolicyDenied
    sandbox = None
    kind = str(spec.get("kind") or "")
    async def dispatch():
        nonlocal sandbox
        from agent.runtime import host_execution
        from agent.sandbox.native import native_invocation

        if kind not in {"python", "shell"}:
            raise ValueError("Unexpected supervised execution kind")
        source = str(spec.get("code" if kind == "python" else "command") or "")
        environment = str(spec.get("environment") or "auto")
        from agent.runtime.approval_policy import supervised
        with native_invocation(new=True), supervised(spec.get("host_handoff")):
            sandbox = _sandbox_from_spec(spec, inherited=True)
            receipt = None
            if isinstance(sandbox, (LocalSandbox, DockerSandbox)):
                handoff = spec.get("host_handoff")
                if not isinstance(handoff, dict):
                    raise ValueError("Missing approved host invocation")
                # Keep the original runtime in the same PID-identity check as the
                # child supervisor. HostProcessGuard pins ancestors by start time.
                if isinstance(sandbox, LocalSandbox):
                    sandbox.process_guard.parent_pids.append(spec["parent_pid"])
                receipt = await asyncio.to_thread(host_execution.receive, sandbox, kind, source, environment, handoff)
            from contextlib import ExitStack
            from agent.runtime.native_elevation import HostOnce
            with ExitStack() as stack:
                if isinstance(sandbox, HostOnce):
                    if not receipt or not receipt.human or not (channel or isinstance(spec.get("launch_fd"), int)):
                        raise ValueError("This supervisor has no live one-time host authority")
                    sandbox.attach(channel or spec["launch_fd"], stack)
                with host_execution.use_receipt(receipt):
                    if kind == "python":
                        return await sandbox.execute_python_stream(source, on_output=on_output)
                    return await sandbox.execute_shell_stream(source, environment=environment, on_output=on_output)

    update_manifest("running")
    task = asyncio.create_task(dispatch())
    cancelled = False
    while not task.done():
        if cancel_path.exists():
            cancelled = True
            task.cancel()
            break
        # Wake immediately on completion, while retaining the cancellation
        # polling interval for running tools. A timeout must not cancel the job.
        await asyncio.wait((task,), timeout=0.1)

    if cancelled:
        output_still_held = False
        try:
            await task
        except asyncio.CancelledError as exc:
            output_still_held = getattr(exc, "output_still_held", False)
        result = {
            "output": "",
            "error": "[Cancelled] Process cancelled by user",
            "exit_code": -1,
        }
        if output_still_held:
            result["output_still_held"] = True
        status = "cancelled"
    else:
        try:
            result = await task
        except asyncio.CancelledError:
            result = {
                "output": "",
                "error": "[Cancelled] Supervisor execution was cancelled",
                "exit_code": -1,
            }
            status = "cancelled"
        except PolicyDenied as exc:
            result = {"output": "", "error": str(exc), "exit_code": -1, "code": "policy_denied", "details": exc.failure().details}
            status = "failed"
        except Exception as exc:
            # Keep what the run had written before the sandbox failed.
            result = unfinished_result(
                stdout_path,
                stderr_path,
                output_path,
                f"[ExecutionFailed] {type(exc).__name__}: {exc}",
            )
            status = "failed"
        else:
            status = (
                "failed"
                if int(result.get("exit_code", -1 if result.get("error") else 0)) != 0
                else "completed"
            )

    completed_at = time.time()
    update_manifest(status, result=result, completed_at=completed_at)
    cancel_path.unlink(missing_ok=True)
    close = getattr(sandbox, "close", None)
    if close is not None:
        closed = close()
        if hasattr(closed, "__await__"):
            await closed
    return 0 if status == "completed" else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    args = parser.parse_args()
    try:
        return asyncio.run(_run(Path(args.spec).resolve()))
    except Exception as exc:
        # The parent will convert a dead supervisor with a non-terminal
        # manifest to ``interrupted``. Avoid writing command/code to stderr.
        print(f"process supervisor failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
