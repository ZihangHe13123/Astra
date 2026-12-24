"""Check the private-read exception against an actual committed tree, never the index."""

import os
import subprocess

import pytest

from agent.runtime import approval_policy
from agent.runtime.tools.registry import _PrivateReadState


FUNCTION = "def render_invoice_table(rows, width):\n    return [row.center(width) for row in rows]\n"
PRIVATE = "Marta's biopsy result came back on Tuesday, call the clinic"
DRAFT = "# salary table draft: 148,200 for Marta Quill"
MODULE = "pkg/deep/module/table.py"


def commit_fixture(root, name, content):
    def git(*args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=Example", "-c", "user.email=test@example.invalid",
                        "-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgSign=false", *args],
                       check=True, capture_output=True)

    if not (root / ".git").exists():
        git("init", "-q")
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content if isinstance(content, bytes) else content.encode())
    git("add", "-f", "--", name)
    git("commit", "-qm", "Add fixture")
    return file


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    source = commit_fixture(root, MODULE, FUNCTION)
    source.write_text(FUNCTION + DRAFT + "\n")
    (root / "notes-private.txt").write_text(PRIVATE)
    return root


def windows(text):
    return {text[i:i + 24] for i in range(len(text) - 23)}


@pytest.mark.parametrize("sample,blocked", [
    ("committed", False), ("path", False), ("sqlite-uri", False),
    ("untracked", True), ("uncommitted", True), ("short-lines", True),
    ("mixed", True), ("next-to-path", True), ("invented-path", True), ("below-threshold", False),
])
def test_known_local_samples(repo, sample, blocked):
    from agent.runtime.shared_text import known_local_text

    text = {
        "committed": FUNCTION,
        "path": (repo / MODULE).as_posix(),
        "sqlite-uri": "file:" + (repo / "notes-private.txt").as_posix() + "?mode=ro",
        "untracked": PRIVATE,
        "uncommitted": DRAFT,
        "short-lines": "4821\n7733\n9016\n5524\n1187\n3345\n",
        "mixed": FUNCTION + PRIVATE,
        "next-to-path": (repo / "pkg").as_posix() + " " + PRIVATE,
        "invented-path": "/x/Marta-biopsy-result-Tuesday-clinic",
        "below-threshold": PRIVATE[:23],
    }[sample]
    code = f"sample = '''{text}'''"
    state = _PrivateReadState()
    state.remember(text)
    args = {"code": code}
    shared = state.shared(args)
    assert shared == windows(text)
    exempt = known_local_text(code, shared, repo)
    assert isinstance(exempt, frozenset) and exempt <= shared
    assert state.occurs_in(args, exempt) is blocked
    assert state.occurs_in(args) is (len(text) >= 24)


def test_known_local_every_occurrence_must_be_covered(repo, monkeypatch):
    from agent.runtime.shared_text import known_local_text

    monkeypatch.setenv("HOME", str(repo.parent))
    monkeypatch.setenv("USERPROFILE", str(repo.parent))
    repeated = "a-shared-file-name-of-24"
    assert len(repeated) == 24
    (repo / "pkg" / repeated).touch()
    code = f"p='pkg/{repeated}/new-child'\nq='~/project/pkg/{repeated}'"
    assert known_local_text(code, {repeated}, repo) == {repeated}
    assert not known_local_text(code + f"\nx='{repeated}'", {repeated}, repo)
    assert not known_local_text(code, {PRIVATE[:24]}, repo)


@pytest.mark.parametrize("filename", [".env", "nested/id_test", "nested/fixture.key", "archive.pem"])
def test_known_local_credential_filename_is_excluded(repo, filename):
    from agent.runtime.shared_text import known_local_text

    commit_fixture(repo, filename, PRIVATE)
    assert not known_local_text(PRIVATE, windows(PRIVATE), repo)


@pytest.mark.parametrize("failure", ["no-root", "not-git", "home", "parent-of-home", "timeout", "git-error", "decode"])
def test_known_local_fails_closed(repo, failure, monkeypatch):
    from agent.runtime.shared_text import known_local_text

    code = FUNCTION + f"\nopen('{(repo / MODULE).as_posix()}')"
    root = repo
    if failure == "no-root":
        root = None
    elif failure == "not-git":
        root = repo.parent
    elif failure in {"home", "parent-of-home"}:
        home = repo if failure == "home" else repo / "home"
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
    elif failure == "decode":
        commit_fixture(repo, "bad.txt", FUNCTION.encode() + b"\xff")
    else:
        def fail(argv, **kwargs):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 128, b"")

        monkeypatch.setattr(subprocess, "run", fail)
    assert not known_local_text(code, windows(code), root)


def test_known_local_needs_whole_window_in_one_blob(repo):
    from agent.runtime.shared_text import known_local_text

    left, right = "line-alpha-1", "line-beta-2"
    text = left + "\n" + right
    assert len(text) == 24
    commit_fixture(repo, "first", left + "\nother")
    commit_fixture(repo, "second", right)
    assert not known_local_text(text, {text}, repo)
    commit_fixture(repo, "whole", text)
    assert known_local_text(text, {text}, repo) == {text}


@pytest.fixture
def blob_reads(monkeypatch):
    from agent.runtime import auto_review

    reads = []
    run = auto_review.review_git

    def observe(workspace, *args, **kwargs):
        if args[:2] == ("cat-file", "blob"):
            reads.append(head_blob(workspace, args[2]))
        elif args[:2] == ("cat-file", "--batch"):
            reads.extend(kwargs["patterns"].decode("ascii").splitlines())
        return run(workspace, *args, **kwargs)

    monkeypatch.setattr(auto_review, "review_git", observe)
    return reads


def head_blob(root, ref):
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", ref], text=True).strip()


def test_known_local_common_line_preserves_other_committed_code(repo, blob_reads):
    from agent.runtime.shared_text import known_local_text

    common = "from pathlib import Path"
    for i in range(80):
        (repo / f"common-{i:02}.py").write_text(common + "\n")
    subprocess.run(["git", "-C", str(repo), "add", "--", "common-*.py"], check=True)
    commit_fixture(repo, ".env", PRIVATE)
    code = f"{common}\n\n{FUNCTION}\nmessage = {PRIVATE!r}"
    shared = windows(common) | windows(FUNCTION) | windows(PRIVATE)
    assert known_local_text(code, shared, repo) == windows(common) | windows(FUNCTION)
    assert blob_reads[0] == head_blob(repo, "HEAD:" + MODULE)
    assert head_blob(repo, "HEAD:.env") not in blob_reads


def test_known_local_skips_large_blobs_and_excessive_patterns(repo, blob_reads):
    from agent.runtime.shared_text import known_local_text

    text = PRIVATE + "\n" + DRAFT
    commit_fixture(repo, "large", text + "\n" + "x" * (1024 * 1024))
    assert known_local_text(text, windows(text), repo) == windows(PRIVATE) | windows(DRAFT)
    assert not blob_reads
    lines = "\n".join(f"def synthetic_method_{i}(): pass" for i in range(65))
    commit_fixture(repo, "many.py", lines)
    assert not known_local_text(lines, windows(lines), repo)


def test_known_local_only_head_counts(repo):
    from agent.runtime.shared_text import known_local_text

    subprocess.run(["git", "-C", str(repo), "add", MODULE], check=True)
    assert not known_local_text(DRAFT, windows(DRAFT), repo)
    (repo / MODULE).unlink()
    assert known_local_text(FUNCTION, windows(FUNCTION), repo) == windows(FUNCTION)


def test_known_local_keeps_search_text_out_of_git_arguments(repo, monkeypatch):
    from agent.runtime.shared_text import known_local_text

    commands = []
    run = subprocess.run

    def observe(argv, **kwargs):
        commands.append(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", observe)
    assert not known_local_text(PRIVATE, windows(PRIVATE), repo)
    assert any("grep" in argv for argv in commands)
    assert all(PRIVATE not in str(argv) for argv in commands)


def test_known_local_never_reads_past_the_candidate_limit(repo, blob_reads):
    from agent.runtime.shared_text import known_local_text

    for i in range(64):
        # Both lines match, but even a window ending or starting with LF differs.
        (repo / f"copy-{i:02}").write_text(PRIVATE + f" suffix {i}\nprefix " + DRAFT)
    subprocess.run(["git", "-C", str(repo), "add", "--", "copy-*"], check=True)
    text = PRIVATE + "\n" + DRAFT
    commit_fixture(repo, "zzz-end", text)
    assert known_local_text(text, windows(text), repo) == windows(PRIVATE) | windows(DRAFT)
    assert len(blob_reads) == len(set(blob_reads)) == 64
    assert head_blob(repo, "HEAD:zzz-end") not in blob_reads


def test_known_local_single_line_never_needs_a_blob(repo, blob_reads):
    from agent.runtime.shared_text import known_local_text

    line = FUNCTION.splitlines()[0]
    assert known_local_text(line, windows(line), repo) == windows(line)
    assert not blob_reads


@pytest.mark.parametrize("mode", ["--batch-check", "--batch"])
def test_known_local_partial_file_result_cancels_all_exceptions(repo, monkeypatch, mode):
    from agent.runtime import auto_review
    from agent.runtime.shared_text import known_local_text

    run = auto_review.review_git

    def truncate(workspace, *args, **kwargs):
        result = run(workspace, *args, **kwargs)
        if args[:2] == ("cat-file", mode):
            result.stdout = result.stdout[:10]
        return result

    monkeypatch.setattr(auto_review, "review_git", truncate)
    assert not known_local_text(FUNCTION, windows(FUNCTION), repo)


@pytest.mark.parametrize("bad", [b"no separator\n", b"wrong\0text\n", b"HEAD:x\0truncated", b"HEAD:x\0a\0b\n"])
def test_known_local_rejects_malformed_grep_output(repo, monkeypatch, bad):
    from agent.runtime import auto_review
    from agent.runtime.shared_text import known_local_text

    line = FUNCTION.splitlines()[0]
    original = auto_review.review_git

    def query(workspace, *args, **kwargs):
        if args[0] == "grep":
            data = b"HEAD:table.py\0" + line.encode() + b"\n" + bad
            return subprocess.CompletedProcess(args, 0, data)
        return original(workspace, *args, **kwargs)

    monkeypatch.setattr(auto_review, "review_git", query)
    assert not known_local_text(line, windows(line), repo)


def test_known_local_never_probes_double_slash_paths(repo, monkeypatch):
    from agent.runtime.shared_text import known_local_text

    calls = []
    exists = os.path.lexists

    def record(path):
        spelling = os.fspath(path).replace("\\", "/")
        calls.append(spelling)
        if spelling.startswith("//"):
            return False  # Do not let the baseline touch a remote share either.
        return exists(path)

    url = "https://example.invalid/long-share-name"
    code = f"address = {url!r}\nsource = {MODULE!r}"
    monkeypatch.setattr(os.path, "lexists", record)
    assert known_local_text(code, windows(url) | windows(MODULE), repo) == windows(MODULE)
    assert any(item.endswith(MODULE) for item in calls)
    assert not any(item.startswith("//") for item in calls)


def test_names_network_distinguishes_unknown_and_overflow():
    effects = approval_policy.Effects()
    effects.add("unknown", "domain")
    assert effects.may_use_network() and not effects.names_network()
    effects.add("domain", "example.invalid", False)
    assert effects.names_network()
    overflow = approval_policy.Effects()
    overflow.overflow = True
    assert overflow.names_network()


def test_shared_text_matches_keys_and_nested_arguments():
    state = _PrivateReadState()
    state.remember(PRIVATE)
    first, last = PRIVATE[:24], PRIVATE[-24:]
    args = {"payload": [{first: ("other", last)}]}
    assert state.shared(args) == {first, last}
    assert state.occurs_in(args, frozenset({first}))
    assert not state.occurs_in(args, frozenset({first, last}))
