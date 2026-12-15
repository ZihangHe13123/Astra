"""Run the Linux namespace owner separately from the asynchronous tool caller."""

from __future__ import annotations

import asyncio
import codecs
import json
from pathlib import Path
import subprocess
import sys

from . import native_bwrap


def _command():
    return [sys.executable, "-I", "-S", str(Path(native_bwrap.__file__).resolve())]


def _environment():
    return {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def request_for(policy):
    return {
        "workspace": policy.workspace,
        "writable": policy.writable,
        "readonly": policy.readonly,
        "private": policy.private,
        "hidden_directories": policy.hidden_directories,
        "readable": policy.readable,
        "python": sys.executable,
        "identity": policy.launch_identity,
    }


def _frame(request):
    data = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(data) >= native_bwrap.MAX_HEADER:
        raise ValueError("Native launch request exceeds the controller input budget")
    return data + b"\n"


def probe(policy) -> None:
    request = {**request_for(policy), "op": "probe"}
    result = subprocess.run(
        _command(), input=_frame(request), capture_output=True, env=_environment(), cwd="/", timeout=25,
    )
    if result.returncode:
        raise ValueError("Cannot verify bubblewrap isolation: " + result.stderr.decode(errors="replace")[-900:])
    if json.loads(result.stdout) != policy.launch_identity:
        raise ValueError("Native Linux inputs changed during verification")


async def run(executor, policy, kind, source, on_output, authorize):
    request = {
        **request_for(policy),
        "op": "run",
        "kind": kind,
        "source": source,
        "cpu": executor.max_cpu_seconds,
        "memory": executor.max_memory_mb * 1024**2 if executor.max_memory_mb else None,
    }
    data = _frame(request)
    process = await asyncio.create_subprocess_exec(
        *_command(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, close_fds=True, env=_environment(), cwd="/",
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    control = process.stdin

    async def output(reader, channel):
        data = bytearray()
        decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while chunk := await reader.read(65536):
                data.extend(chunk)
                if on_output is not None and (piece := decode.decode(chunk)):
                    on_output(channel, piece)
        except BaseException:
            control.close()
            raise
        if on_output is not None and (piece := decode.decode(b"", final=True)):
            on_output(channel, piece)
        return bytes(data)

    readers = asyncio.gather(output(process.stdout, "stdout"), output(process.stderr, "stderr"))

    async def stop():
        # Closing the owner pipe also covers abrupt caller exit. The controller
        # waits for the namespace leader to exit before acknowledging shutdown.
        control.close()
        try:
            await asyncio.wait_for(process.wait(), 8)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise RuntimeError("The Linux controller failed to confirm cleanup")

    expired = False
    try:
        await asyncio.to_thread(authorize)
        control.write(data)
        await control.drain()
        try:
            await asyncio.wait_for(process.wait(), timeout=executor.timeout)
        except TimeoutError:
            expired = True
            await stop()
    except BaseException:
        try:
            await stop()
        finally:
            await asyncio.gather(readers, return_exceptions=True)
        raise
    finally:
        control.close()
    stdout, stderr = await readers
    return process.returncode, stdout, stderr, expired
