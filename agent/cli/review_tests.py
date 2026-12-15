"""Run one fixed pytest suite against clean, temporary snapshots of local commits.

Invoke from a trusted Astra installation using python -m agent.cli.review_tests.
This isolates files and test state. Code still runs with the caller's sandbox permissions.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import site
import stat
import subprocess
import sys
import tempfile
import time

from agent.launcher.common import release, spawn, stop_tree
from agent.runtime.workspace_file import open_regular_file, relative_file
from agent.sandbox.native_git import local_git_command

Tree = dict[str, tuple[str, str]]
_CHILD = Path(__file__).with_name("_review_pytest.py")
_EXTRA = "_review_cases"


def _read_file(path: Path) -> bytes:
    if os.name == "nt":
        with open_regular_file(path, single_link=True) as src:
            return src.read()
    # Native allows the exact input directory without granting reads of its ancestors.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as src:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError("Expected a single regular file.")
            data = src.read()
            after = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                raise ValueError("File changed while being read.")
            return data
    finally:
        os.close(directory)


class Repository:
    def __init__(self, path: Path):
        self.root = path.resolve(strict=True)
        self.command, self.env = local_git_command(self.root)
        self.env["GIT_NO_REPLACE_OBJECTS"] = "1"
        if os.name == "nt":
            self.env.update({k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ})
        if self.git("rev-parse", "--show-prefix").strip():
            raise ValueError("--repo must name the Git worktree root.")

    def git(self, *args: str, data: bytes = b"", stdout_fd: int | None = None) -> bytes:
        result = subprocess.run([*self.command, *args], env=self.env, cwd=self.root, timeout=120,
                                input=data, stdout=stdout_fd if stdout_fd is not None else subprocess.PIPE,
                                stderr=subprocess.PIPE)
        if result.returncode:
            raise ValueError(result.stderr.decode("utf-8", "replace")[-1000:].strip() or "Git failed.")
        return result.stdout or b""

    def resolve(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode("ascii").strip()

    def tree(self, oid: str) -> Tree:
        tree = {}
        for entry in self.git("ls-tree", "-r", "-z", oid).split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            mode, kind, blob = meta.decode("ascii").split()
            # ls-tree supplies literal names, including route directories such as [id].
            path = relative_file(name.decode("utf-8"), allow_brackets=True)
            if kind != "blob" or mode not in {"100644", "100755"} or ".git" in path.lower().split("/"):
                raise ValueError(f"Cannot export links, submodules or Git metadata: {path}")
            tree[path] = (mode, blob)
        return tree

    def export(self, tree: Tree, root: Path) -> None:
        # Exact Git blobs. No checkout, filters, export-ignore, or files from the working tree.
        with tempfile.TemporaryFile() as objects:
            self.git("cat-file", "--batch", data="".join(oid + "\n" for _, oid in tree.values()).encode(),
                     stdout_fd=objects.fileno())
            objects.seek(0)
            for name, (mode, oid) in tree.items():
                header = objects.readline().split()
                if len(header) != 3 or header[:2] != [oid.encode(), b"blob"]:
                    raise ValueError(f"Missing Git object for {name}")
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                remaining = int(header[2])
                with dest.open("xb") as out:
                    while remaining:
                        chunk = objects.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError(f"Incomplete Git object for {name}")
                        out.write(chunk)
                        remaining -= len(chunk)
                if objects.read(1) != b"\n":
                    raise ValueError(f"Invalid Git object boundary for {name}")
                if mode == "100755":
                    dest.chmod(0o755)


def _inputs(args: argparse.Namespace) -> tuple[list[str], dict[str, bytes]]:
    selectors = []
    for selector in args.tests:
        path = relative_file(selector.partition("::")[0])
        if path != args.test_root and not path.startswith(args.test_root + "/"):
            raise ValueError("Select a path under --test-root, or supply a separate --extra-test file.")
        if selector in selectors:
            raise ValueError("Repeated test selector.")
        selectors.append(selector)
    if args.data and not args.extra_test:
        raise ValueError("--data requires an independent --extra-test.")
    files = {}
    for path in [*args.extra_test, *args.data]:
        name = relative_file(path.name)
        if name in files:
            raise ValueError(f"Duplicate file name: {name}")
        if path in args.extra_test:
            if path.suffix != ".py" or name in {"conftest.py", "__init__.py"}:
                raise ValueError("--extra-test requires a Python test file.")
            selectors.append(f"{_EXTRA}/{name}")
        elif path.suffix not in {".json", ".jsonl", ".csv", ".txt"}:
            raise ValueError("--data accepts .json, .jsonl, .csv or .txt files.")
        # Capture each input once before running either revision.
        files[name] = _read_file(path.parent.resolve(strict=True) / name)
    if not selectors:
        raise ValueError("Choose a committed test path or --extra-test. Use tests to request the entire suite.")
    return selectors, files


def _environment(folder: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ", "SystemRoot", "WINDIR",
                                     "COMSPEC", "PATHEXT", "SystemDrive") if k in os.environ}
    home, state, scratch = (folder / s for s in ("home", "state", "temp"))
    for d in (home, state, scratch):
        d.mkdir()
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ASTRA_HOME=str(state), TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch),
               PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               GIT_TERMINAL_PROMPT="0", GIT_CEILING_DIRECTORIES=str(folder))
    return env


def _matches(node: str, selector: str) -> bool:
    return node == selector or node.startswith((selector + "/", selector + "::", selector + "["))


def _evaluate(report: dict, receipt: Path, selectors: list[str]) -> dict[str, str]:
    """The process and pytest must agree. A missing or partial test set cannot turn green."""
    report["status"] = "incomplete"
    if not receipt.exists():
        report["reason"] = "pytest did not supply a completion record"
        return {}
    evidence = json.loads(_read_file(receipt))
    cases = evidence["cases"]
    counts = dict(Counter(cases.values()))
    missing = [s for s in selectors if not any(_matches(k, s) for k in cases)]
    code = report["exit_code"]
    report.update(counts=counts, collected=evidence["collected"],
                  collection_errors=evidence["collection_errors"][:10],
                  collection_skips=evidence["collection_skips"][:10],
                  failures=[k[:240] for k, v in cases.items() if v in {"error", "failed"}][:6])
    if evidence["exit_code"] != code:
        report["reason"] = "pytest and process exits differ"
    elif evidence["collection_errors"]:
        report["status"] = "collection_error"
    elif code == 5:
        report["status"] = "no_tests"
    elif missing or len(cases) != evidence["collected"] or counts.get("not_run"):
        report.update(reason="Missing, repeated or unfinished tests", unmatched=missing[:10])
    elif evidence["collection_skips"] or set(counts) - {"passed", "failed"}:
        report["reason"] = "Skipped tests, expected failures or fixture errors prevent a complete comparison"
    elif code == 0 and set(counts) == {"passed"}:
        report["status"] = "passed"
    elif code == 1 and counts.get("failed"):
        report["status"] = "failed"
    else:
        report["reason"] = "Check the pytest exit code and recorded outcomes"
    return cases


def _run(repo: Repository, oid: str, tree: Tree, selectors: list[str], files: dict[str, bytes],
         test_root: str, timeout: int) -> tuple[dict, dict[str, str]]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="astra-review-") as temp:
        folder = Path(temp).resolve()
        root = folder / "source"
        root.mkdir()
        repo.export(tree, root)
        if files:
            extra = root / _EXTRA
            extra.mkdir()
            for name, content in files.items():
                with (extra / name).open("xb") as out:
                    out.write(content)
        receipt = folder / "outcomes.json"
        command = [sys.executable, "-I", "-S", "-B", str(_CHILD), str(receipt),
                   json.dumps(site.getsitepackages()), test_root, *selectors]
        report: dict = {"commit": oid, "exit_code": None}
        cases: dict[str, str] = {}
        with tempfile.TemporaryFile() as log:
            proc = spawn(command, own_group=True, cwd=root, env=_environment(folder),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop_tree(proc)
                report["status"] = "timeout"
            except BaseException:
                stop_tree(proc)
                raise
            else:
                release(proc)
                report["exit_code"] = code
                cases = _evaluate(report, receipt, selectors)
            if report["status"] != "passed":
                log.seek(max(0, log.seek(0, os.SEEK_END) - 3000))
                report["output_tail"] = log.read().decode("utf-8", "replace").replace(str(folder), "<temp>")
        report["seconds"] = round(time.monotonic() - started, 3)
        return report, cases


def review(args: argparse.Namespace) -> dict:
    test_root = relative_file(args.test_root)
    if test_root.startswith(("-", "@")) or ".git" in test_root.lower().split("/") or test_root == _EXTRA:
        raise ValueError("Choose a project-relative test directory.")
    if args.timeout <= 0:
        raise ValueError("Set a positive timeout in seconds.")
    selectors, files = _inputs(args)
    repo = Repository(args.repo)
    target = repo.resolve(args.target)
    base = repo.resolve(args.base) if args.base else None
    target_tree = repo.tree(target)
    prefix = test_root + "/"
    suite = {name: entry for name, entry in target_tree.items() if name.startswith(prefix)}
    result = {"suite_commit": target, "test_root": test_root, "selectors": selectors,
              "extra_sha256": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}}
    previous = {}
    if base:
        # Use the same tests, fixtures and independent cases even for an older implementation.
        old = {name: entry for name, entry in repo.tree(base).items() if not name.startswith(prefix)}
        result["base"], previous = _run(repo, base, {**old, **suite}, selectors, files, test_root, args.timeout)
    current, cases = _run(repo, target, target_tree, selectors, files, test_root, args.timeout)
    result["target"] = current
    status = current["status"]
    if base:
        changed = sorted(k for k in cases.keys() & previous.keys() if cases[k] != previous[k])
        removed = sorted(previous.keys() - cases.keys())
        added = sorted(cases.keys() - previous.keys())
        comparable = (not added and not removed and result["base"]["status"] in {"passed", "failed"}
                      and current["status"] in {"passed", "failed"})
        result["comparison"] = {
            "comparable": comparable, "changed_count": len(changed),
            "transitions": dict(Counter(f"{previous[k]} -> {cases[k]}" for k in changed)),
            "changed": [{"test": k[:240], "base": previous[k], "target": cases[k]} for k in changed[:6]],
            "added": added[:10], "missing": removed[:10],
        }
        if not comparable and status == "passed":
            status = "incomplete"
    result["status"] = status
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Local Git worktree root")
    parser.add_argument("--target", default="HEAD", help="Commit supplying the code and the test suite")
    parser.add_argument("--base", help="Optional baseline commit, run with the target's tests")
    parser.add_argument("--test-root", default="tests", help="Directory containing tests only")
    parser.add_argument("--extra-test", type=Path, action="append", default=[], help="Independent pytest file (repeatable)")
    parser.add_argument("--data", type=Path, action="append", default=[], help="Case data copied beside independent tests")
    parser.add_argument("--timeout", type=int, default=180, help="Seconds per pytest run")
    parser.add_argument("tests", nargs="*", help="Paths or node IDs under the test directory")
    args = parser.parse_intermixed_args()
    try:
        result = review(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result = {"status": "error", "error": str(error)[:1200]}
    print(json.dumps(result, ensure_ascii=False))
    return {"passed": 0, "failed": 1}.get(result["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
