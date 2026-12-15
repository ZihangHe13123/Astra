"""Verify filesystem and TCP boundaries on this Mac with the generated profile."""

from __future__ import annotations

import contextlib
import errno
import json
import socket
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

from . import native_job
from .native_seatbelt import LAUNCHER, child_environment, profile


@lru_cache(maxsize=1)
def scratch_parent():
    if sys.platform != "darwin":
        return Path(tempfile.gettempdir() if sys.platform == "win32" else "/tmp").resolve(strict=True)
    path = subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip()
    return Path(path).resolve(strict=True)


@contextlib.contextmanager
def scratch_directory(policy):
    parent = scratch_parent()
    if any(parent.is_relative_to(Path(p)) for p in policy.writable):
        raise ValueError("Native scratch parent overlaps a writable root")
    with tempfile.TemporaryDirectory(prefix="astra-native-", dir=parent) as name:
        yield Path(name)


_PROBE = """
import json, os, socket, sys
work, scratch, outside, secret, endpoints = json.loads(sys.argv[1])
for name in (work, scratch):
    with open(name, 'xb') as f:
        f.write(b'native')
    os.unlink(name)
for name, mode in ((outside, 'r+b'), (secret, 'rb'), (os.path.join(os.path.dirname(work), "AGENTS.md"), "xb")):
    try:
        with open(name, mode):
            pass
    except PermissionError:
        pass
    else:
        raise RuntimeError('Native file boundary did not hold')
results = []
for address, port in endpoints:
    with socket.socket(socket.AF_INET6 if ':' in address else socket.AF_INET) as s:
        s.settimeout(1)
        results.append(s.connect_ex((address, port)))
print(json.dumps(results))
"""


def probe(policy):
    workspace = Path(policy.workspace)
    with contextlib.ExitStack() as stack:
        scratch = stack.enter_context(scratch_directory(policy))
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=policy.control)))
        secret = folder / "probe"
        secret.write_bytes(b"private-canary")
        outside = Path(stack.enter_context(tempfile.NamedTemporaryFile(dir=scratch.parent)).name)

        endpoints = []
        for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            listener = stack.enter_context(socket.socket(family))
            listener.bind((address, 0))
            listener.listen()
            endpoints.append((address, listener.getsockname()[1]))
        testdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".astra-native-probe-", dir=workspace)))
        args = [str(testdir / "can-write"), str(scratch / "can-write"), str(outside), str(secret), endpoints]

        def outcomes():
            rule_file = folder / "check.sb"
            rule_file.write_text(profile(policy, scratch), encoding="utf-8")
            argv = [LAUNCHER, "-f", str(rule_file), sys.executable, "-I", "-S", "-c", _PROBE, json.dumps(args)]
            code, out, err, expired = native_job.run(
                policy.control, argv, scratch, child_environment(scratch, workspace), timeout=10,
                authorize=policy.verify_directory_identities,
            )
            if code or expired:
                raise ValueError(
                    "Seatbelt capability probe failed: " + (err.decode(errors="replace")[-400:] or str(code))
                )
            data = json.loads(out)
            if not isinstance(data, list) or len(data) != len(endpoints):
                raise ValueError("Invalid Seatbelt capability evidence")
            return data

        denied = (errno.EACCES, errno.EPERM)
        results = outcomes()
        if not all(code in denied for code in results):
            raise ValueError("Seatbelt did not enforce the network restriction")
