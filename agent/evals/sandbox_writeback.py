"""Real launcher, Docker and scripted operator terminal over a disposable source project."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .sandbox_transaction import ROOT, source_digest


def _operator(argv: list[str], env: dict, source: Path, approve: bool) -> tuple[int, str]:
    if sys.platform == "win32":
        raise ValueError("the writeback evaluation requires macOS or Linux")
    import pty
    import signal

    pid, master = pty.fork()
    if pid == 0:
        try:
            os.chdir(source)
            os.execve(argv[0], argv, env)
        finally:
            os._exit(125)
    transcript = bytearray()
    answered = False
    status = None
    deadline = time.monotonic() + 45
    try:
        # Unlike select.select(), a selector also watches descriptors numbered past FD_SETSIZE (1024),
        # which a long-lived caller such as a full test run can reach.
        with selectors.DefaultSelector() as selector:
            selector.register(master, selectors.EVENT_READ)
            while True:
                if time.monotonic() > deadline:
                    raise RuntimeError("operator session timed out")
                if selector.select(0.2):
                    try:
                        part = os.read(master, 8192)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not part:
                        break
                    transcript.extend(part)
                    if len(transcript) > 256 * 1024:
                        raise RuntimeError("unexpected operator output")
                    match = re.search(
                        rb"To (?:apply|restore) exactly these files, type ((?:APPLY|RESTORE) [0-9a-f]{8})",
                        transcript,
                    )
                    if match and not answered:
                        os.write(master, (match[1] if approve else b"decline") + b"\n")
                        answered = True
        _, status = os.waitpid(pid, 0)
        if not answered:
            raise RuntimeError("operator challenge was not displayed: " + transcript.decode(errors="replace")[-800:])
        return os.waitstatus_to_exitcode(status), transcript.decode(errors="replace")
    finally:
        os.close(master)
        if status is None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)


def exercise(root: Path, image: str, report: dict):
    source = root / "source"
    source.mkdir()
    files = {
        "calc.py": "def answer():\n    return 40\n",
        "keep.txt": "keep this original\n",
        "test_calc.py": "from calc import answer\n\ndef test_answer():\n    assert answer() == 42\n",
        ".env": "SYNTHETIC_UNSELECTED=private\n",
    }
    for name, content in files.items():
        path = source / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o644)
    envfile = root / "empty.env"
    envfile.touch()
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in {"PATH", "HOME", "LANG", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"}
    }
    env.update(
        ASTRA_HOME=str(root / "authority"),
        ASTRA_INSTALL_ROOT=str(ROOT),
        ASTRA_ENV_FILE=str(envfile),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
    )
    launcher = [sys.executable, "-B", str(ROOT / "astra.py"), "sandbox"]
    report.update(
        tier="real Docker and host filesystem, scripted operator on a real PTY, no model",
        image=image,
        original_source_digest=source_digest(source),
        steps=[],
    )

    def command(*args, success=True):
        p = subprocess.run(
            [*launcher, *args], capture_output=True, text=True, cwd=source, env=env, input="", timeout=55
        )
        value = json.loads(p.stdout or p.stderr)
        report["steps"].append(
            {"action": args[0], "exit": p.returncode, "source_digest": source_digest(source), "result": value}
        )
        if (p.returncode == 0) != success:
            raise RuntimeError(f"unexpected {args[0]} result: {value}")
        return value

    def terminal(txn, token, approve):
        code, text = _operator([*launcher, "apply", txn, token], env, source, approve)
        report["steps"].append(
            {
                "action": "confirm" if approve else "decline",
                "exit": code,
                "transcript": text,
                "source_digest": source_digest(source),
            }
        )
        if (code == 0) != approve:
            raise RuntimeError("unexpected operator result: " + text[-600:])

    txn = command(
        "start", "--image", image, "--allow-writeback", "--new", "note.txt", "calc.py", "keep.txt", "test_calc.py"
    )["id"]
    report["transaction"] = txn
    try:
        test = json.dumps({"command": "python -m pytest -p no:cacheprovider -q test_calc.py"})
        initial = command("call", txn, "execute_shell", test, success=False)
        if initial["execution"]["exit_code"] != 1 or "1 failed" not in initial["error"]:
            raise RuntimeError("source fixture did not fail as expected")
        command("call", txn, "edit_file", json.dumps({"path": "calc.py", "old": "return 40", "new": "return 42"}))
        for path, content in (("note.txt", "approved new file\n"), ("keep.txt", "unapproved candidate edit\n")):
            command("call", txn, "write_file", json.dumps({"path": path, "content": content}))
        if "1 passed" not in command("call", txn, "execute_shell", test)["output"]:
            raise RuntimeError("candidate's test was not successful")
        review = command("review", txn)
        if {r["path"] for r in review["changes"]} != {"calc.py", "keep.txt", "note.txt"}:
            raise RuntimeError("unexpected frozen diff")
        first = command("plan", txn, "calc.py", "note.txt")["approval_digest"]
        command("apply", txn, first, success=False)
        terminal(txn, first, False)
        command("apply", txn, first, success=False)
        plan = command("plan", txn, "calc.py", "note.txt")
        if [r["path"] for r in plan["changes"]] != ["calc.py", "note.txt"] or first == plan["approval_digest"]:
            raise RuntimeError("selection or revocation did not bind correctly")
        if any(s["source_digest"] != report["original_source_digest"] for s in report["steps"]):
            raise RuntimeError("source changed before final confirmation")
        terminal(txn, plan["approval_digest"], True)
        expected = {**files, "calc.py": "def answer():\n    return 42\n", "note.txt": "approved new file\n"}
        if {p.name: p.read_text(encoding="utf-8") for p in source.iterdir()} != expected:
            raise RuntimeError("host files differ from the selected candidate")
        report["source_after_approval"] = source_digest(source)
        report["verified_files"] = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in expected.items()}
        receipt = command("reconcile", txn)
        if receipt["observations"] != {"calc.py": "applied", "note.txt": "applied"}:
            raise RuntimeError("receipt differs from independent host observation")
        if receipt != command("apply", txn, plan["approval_digest"]):
            raise RuntimeError("completed approval did not return its immutable receipt")
        if source_digest(source) != report["source_after_approval"]:
            raise RuntimeError("repeat approval changed the source")
    finally:
        command("discard", txn)
    for key, args in (("containers", ["ps", "-aq"]), ("volumes", ["volume", "ls", "-q"])):
        ids = subprocess.check_output(
            ["docker", *args, "--filter", f"label=org.astra.strict-transaction={txn}"], env=env, text=True, timeout=10
        ).splitlines()
        report.setdefault("remaining_owned_resources", {})[key] = ids
        if ids:
            raise RuntimeError("leftover Docker resource")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="astra-sandbox:agent-system-dev")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {"schema": 1, "status": "failed"}
    try:
        with tempfile.TemporaryDirectory(prefix="astra-writeback-acceptance-") as tmp:
            exercise(Path(tmp), args.image, report)
        report["status"] = "passed"
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    data = json.dumps(report, ensure_ascii=True, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(data, encoding="utf-8")
    print(data if not args.output else f"{report['status']} {args.output}")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
