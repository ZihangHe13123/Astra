"""Live Linux-Docker acceptance through Astra's source launcher, using only a synthetic project."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def source_digest(source: Path) -> str:
    files = [
        (p.name, p.stat().st_mode & 0o777, hashlib.sha256(p.read_bytes()).hexdigest()) for p in sorted(source.iterdir())
    ]
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


def exercise(root: Path, image: str, report: dict) -> None:
    project = root / "project"
    project.mkdir()
    (project / "calc.py").write_text("def answer():\n    return 40\n", encoding="utf-8")
    (project / "test_calc.py").write_text("from calc import answer\n\ndef test_answer():\n    assert answer() == 42\n")
    (project / ".env").write_text("PRIVATE_SYNTHETIC_FIXTURE=not-selected\n")
    clean_env = root / "empty.env"
    clean_env.touch()
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "HOME",
            "PATH",
            "LANG",
            "TMPDIR",
            "SYSTEMROOT",
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_CERT_PATH",
            "DOCKER_TLS_VERIFY",
        }
    }
    env.update(
        ASTRA_HOME=str(root / "state"),
        ASTRA_INSTALL_ROOT=str(ROOT),
        ASTRA_ENV_FILE=str(clean_env),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
    )
    original = source_digest(project)
    report.update(source_digest=original, steps=[], tier="real Docker, human CLI, no model", image=image)

    def command(*args: str, exit_code: int = 0):
        started = time.monotonic()
        p = subprocess.run(
            [sys.executable, "-B", str(ROOT / "astra.py"), "sandbox", *args],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        actual = source_digest(project)
        result = json.loads(p.stdout or p.stderr)
        report["steps"].append(
            {
                "action": list(args),
                "cli_exit": p.returncode,
                "result": result,
                "seconds": round(time.monotonic() - started, 3),
                "observed_source_digest": actual,
            }
        )
        if p.returncode != exit_code or actual != original:
            raise RuntimeError(f"unexpected CLI status or source change at {args[0]}")
        return result

    txn = command("start", "--image", image, "calc.py", "test_calc.py")["id"]
    report["transaction"] = txn
    test = json.dumps({"command": "python -m pytest -q -p no:cacheprovider test_calc.py"})
    try:
        failed = command("call", txn, "execute_shell", test, exit_code=1)
        if failed["execution"]["exit_code"] != 1 or "1 failed" not in failed["error"]:
            raise RuntimeError("the original failing fixture was not observed")
        command("call", txn, "edit_file", json.dumps({"path": "calc.py", "old": "return 40", "new": "return 42"}))
        passed = command("call", txn, "execute_shell", test)
        if passed["execution"]["exit_code"] != 0 or "1 passed" not in passed["output"]:
            raise RuntimeError("candidate pytest did not pass")
        command("status", txn)
        review = command("review", txn)
        if [(c["path"], c["operation"]) for c in review["changes"]] != [("calc.py", "modify")]:
            raise RuntimeError("candidate had unexpected differences")
        if command("review", txn)["candidate_digest"] != review["candidate_digest"]:
            raise RuntimeError("frozen review changed")
    finally:
        terminal = command("discard", txn)
        if terminal["cleanup"] != "verified":
            raise RuntimeError("unverified cleanup")
    command("discard", txn)
    for resource, listing in (("containers", ["ps", "-aq"]), ("volumes", ["volume", "ls", "-q"])):
        remaining = subprocess.check_output(
            ["docker", *listing, "--filter", f"label=org.astra.strict-transaction={txn}"],
            env=env,
            text=True,
            timeout=10,
        ).splitlines()
        report.setdefault("remaining_owned_resources", {})[resource] = remaining
        if remaining:
            raise RuntimeError("owned Docker resources still exist")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--image", default="astra-sandbox:agent-system-dev", help="preinstalled trusted image with pytest")
    p.add_argument("--output", type=Path)
    options = p.parse_args()
    report = {"schema": 1, "status": "failed"}
    try:
        with tempfile.TemporaryDirectory(prefix="astra-strict-acceptance-") as root:
            exercise(Path(root), options.image, report)
        report["status"] = "passed"
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    result = json.dumps(report, ensure_ascii=True, indent=2) + "\n"
    if options.output:
        options.output.parent.mkdir(parents=True, exist_ok=True)
        options.output.write_text(result, encoding="utf-8")
    print(result if not options.output else f"{report['status']} {options.output}")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
