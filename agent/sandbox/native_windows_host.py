"""Windows side of an explicitly approved WSL2 → host transition."""

from __future__ import annotations

import asyncio
import codecs
import json
import os
from pathlib import Path
import sys

from ..runtime.process_env import hidden_process_creationflags
from .native_linux import _windows_directory
from .windows_job import WindowsJob, asyncio_process_handle


# This inert launcher waits on its private inherited pipe until it belongs to the
# supervisor's kill-on-close Job and the live approval gate has accepted the exact call.
_LAUNCH = """
import json, subprocess, sys
packet = json.load(sys.stdin)
argv = packet["argv"]
if packet["kind"]=="shell":
    command = subprocess.list2cmdline([argv[0]]) + ' /d /s /c "' + packet["source"] + '"'
    result = subprocess.run(command, executable=argv[0], cwd=packet["cwd"], stdin=subprocess.DEVNULL, close_fds=True)
else:
    result = subprocess.run(argv, cwd=packet["cwd"], input=packet["source"].encode("utf-8"), close_fds=True)
sys.exit(result.returncode)
"""


async def run_once(host, kind, source, on_output, *, authorize, extra_env=None) -> tuple[int, bytes, bytes, bool]:
    if os.name != "nt" or host.scratch is None:
        raise ValueError("A verified Windows host job is required")
    system = _windows_directory(system=True)
    scratch = str(host.scratch)
    env = {
        "SystemRoot": str(_windows_directory()),
        "WINDIR": str(_windows_directory()),
        "COMSPEC": str(system / "cmd.exe"),
        "PATH": os.pathsep.join(
            [str(Path(sys.executable).parent), str(system), str(system / "WindowsPowerShell/v1.0")]
        ),
        "HOME": scratch,
        "USERPROFILE": scratch,
        "TEMP": scratch,
        "TMP": scratch,
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        **(extra_env or {}),
    }
    argv = [sys.executable, "-I", "-"] if kind == "python" else [str(system / "cmd.exe")]
    payload = json.dumps({"argv": argv, "kind": kind, "source": source, "cwd": host.workdir}).encode("ascii")
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-S",
        "-c",
        _LAUNCH,
        cwd=Path(sys.executable).parent,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        close_fds=True,
        creationflags=hidden_process_creationflags(),
    )
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None

    async def collect(stream, name):
        data = bytearray()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while item := await stream.read(65536):
            data.extend(item)
            if on_output is not None and (value := decoder.decode(item)):
                on_output(name, value)
        if on_output is not None and (value := decoder.decode(b"", final=True)):
            on_output(name, value)
        return bytes(data)

    output = asyncio.gather(collect(child.stdout, "stdout"), collect(child.stderr, "stderr"))
    expired = False
    job = None
    try:
        job = WindowsJob.create(
            process_handle=asyncio_process_handle(child),
            memory_mb=host.max_memory_mb,
            cpu_seconds=host.max_cpu_seconds,
            max_processes=host.windows_job_max_processes,
        )
        await asyncio.to_thread(authorize)
        child.stdin.write(payload)
        await child.stdin.drain()
        child.stdin.close()
        try:
            async with asyncio.timeout(host.timeout):
                # Descendants may hold stdout after the command exits. Release the Job before draining.
                while child.returncode is None:
                    await asyncio.sleep(0.025)
        except TimeoutError:
            expired = True
    finally:
        if job is not None:
            job.close()
        elif child.returncode is None:
            child.kill()
        child.stdin.close()
        await child.wait()
        stdout, stderr = await output
    assert child.returncode is not None
    return child.returncode, stdout, stderr, expired
