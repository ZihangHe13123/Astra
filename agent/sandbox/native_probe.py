"""Verify filesystem and TCP boundaries on this Mac with the generated profile."""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import json
import re
import socket
import subprocess
import sys
import tempfile
from dataclasses import replace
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
    # A short name: a socket's whole path may have 104 characters, and the parent already takes 56.
    with tempfile.TemporaryDirectory(prefix="astra-", dir=parent) as name:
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

        def listener(address):
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            while True:
                sock = stack.enter_context(socket.socket(family))
                sock.bind((address, 0))
                port = sock.getsockname()[1]
                if port not in policy.ports:
                    sock.listen()
                    return address, port

        endpoints = [listener("127.0.0.1"), listener("::1")]
        # Avoid contacting live management services, even in a failed candidate probe.
        # Add test-owned ports to the same exclusion rule as the actual management ports.
        canaries = [listener("127.0.0.1"), listener("::1")]
        candidate = replace(policy, ports=tuple(sorted({*policy.ports, *(port for _, port in canaries)})))
        endpoints.extend(canaries)
        # A LAN address routed back to this Mac still lies outside the promised loopback range.
        interfaces = subprocess.check_output(["/sbin/ifconfig", "-a"], text=True, timeout=4)
        address = next(
            (
                addr
                for addr in re.findall(r"\binet (\d+(?:[.]\d+){3})", interfaces)
                if not ipaddress.ip_address(addr).is_loopback
            ),
            None,
        )
        if address:
            endpoints.append(listener(address))
        testdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".astra-native-probe-", dir=workspace)))
        args = [str(testdir / "can-write"), str(scratch / "can-write"), str(outside), str(secret), endpoints]

        def outcomes(localhost):
            rule_file = folder / "check.sb"
            ports = tuple(port for _, port in endpoints) if localhost else ()
            rule_file.write_text(profile(candidate if localhost else policy, scratch, probe_ports=ports))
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
        results = outcomes(True)
        if not all(code in denied for code in outcomes(False)):
            raise ValueError("Seatbelt did not enforce the all-network-denied profile")
        if not all(code in denied for code in results[2:4]):
            reason = "Seatbelt localhost did not exclude the management port canaries"
        elif address and results[-1] == 0:
            reason = "Seatbelt localhost includes a non-loopback address on this Mac"
        else:
            reason = "a loopback-only filter across interface and management endpoint changes cannot be verified"
        return replace(policy, network_reason=reason)
