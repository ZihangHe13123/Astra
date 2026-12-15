"""Real NTFS witnesses, without launching WSL or changing installation settings."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from threading import Event

import pytest

from agent.sandbox import native_policy, native_windows_inventory as win
from agent.sandbox.native import _inventory_changed

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS change notifications")


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "project"
    for name in ("one", "two"):
        for index in range(10):
            leaf = root / name / str(index)
            leaf.mkdir(parents=True)
            (leaf / "文件🌱.txt").write_bytes(b"ordinary")
    cache = win.WindowsInventory()
    if not win._local_ntfs(root):
        pytest.skip("test directory is not on local NTFS")
    try:
        yield root, cache
    finally:
        cache.clear()


def scan(root, cache=None, watched=None):
    if watched is None:
        watched = win.WindowsStamps()
    if cache:
        assert cache.begin(root, {root}, set(), ("distro", "profile"))
    result = native_policy._project_boundaries({root}, set(), lambda _: ((), ()), root, watched, cache)
    return result, watched


def test_only_unchanged_groups_skip_enumeration(workspace, monkeypatch):
    root, cache = workspace
    expected = scan(root)
    assert scan(root, cache) == expected
    seen = []
    original = os.scandir

    def observe(path):
        seen.append(path)
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", observe)
        assert scan(root, cache) == expected
        assert seen == [root]
        seen.clear()
        protected = root / "one/8/AgEnTs.md"
        original_stamp = protected.parent.stat()
        protected.write_bytes(b"instructions")
        os.utime(protected.parent, ns=(original_stamp.st_atime_ns, original_stamp.st_mtime_ns))
        actual = scan(root, cache)
        assert protected.parent in seen
        assert root / "two/8" not in seen
    assert actual == scan(root)
    assert protected in actual[0][0]
    protected.unlink()
    assert scan(root, cache) == scan(root)
    (protected.parent / ".git").mkdir()
    with pytest.raises(ValueError, match="cannot verify .git metadata"):
        scan(root, cache)


def test_external_hardlink_never_reuses_file_verdict(workspace, tmp_path, monkeypatch):
    root, cache = workspace
    path = root / "two/3/文件🌱.txt"
    scan(root, cache)
    assert scan(root, cache)[0][1] == set()
    os.link(path, tmp_path / "outside")
    assert scan(root, cache)[0][1] == {path}
    assert scan(root)[0][1] == {path}
    monkeypatch.setattr(win.FileMetadata, "read", lambda *_: None)
    assert scan(root, cache)[0][1] == {path}


def test_read_only_inspection_overlaps_every_file_check_without_publishing_early(workspace, monkeypatch):
    root, cache = workspace
    expected, stamps = scan(root, cache)
    watched = win.WindowsStamps()
    checking, inspecting = Event(), Event()
    seen = []
    direct = win.FileMetadata.single_links

    def verify(metadata, paths):
        seen.extend(paths)
        checking.set()
        assert inspecting.wait(5)
        return direct(metadata, paths)

    def inspect(candidate):
        assert checking.wait(5)
        assert not watched and not watched.leaves
        inspecting.set()
        return "checked"

    monkeypatch.setattr(win.FileMetadata, "single_links", verify)
    result = win.inspect_with_files(lambda w: scan(root, cache, w)[0], inspect, watched)
    assert result == (expected, "checked")
    assert watched == stamps and watched.leaves == stamps.leaves
    assert sorted(seen) == sorted(str(p) for p in root.glob("*/*/*.txt"))


@pytest.mark.parametrize("change", ["hardlink", "watch", "missing"])
def test_invalid_live_checks_discard_both_candidate_and_evidence(workspace, tmp_path, monkeypatch, change):
    root, cache = workspace
    scan(root, cache)
    path = root / "two/3/文件🌱.txt"
    watched = win.WindowsStamps()
    inspected = []
    if change == "hardlink":
        direct = win.FileMetadata.single_links
        linked = Event()

        def verify(metadata, paths):
            assert linked.wait(5)
            return direct(metadata, paths)

        monkeypatch.setattr(win.FileMetadata, "single_links", verify)
    elif change == "missing":
        read = win.FileMetadata.read

        def missing(metadata, name):
            return None if name == str(path) else read(metadata, name)

        monkeypatch.setattr(win.FileMetadata, "read", missing)

    def inspect(candidate):
        inspected.append(candidate)
        if len(inspected) == 1 and change == "hardlink":
            os.link(path, tmp_path / "outside")
            linked.set()
        if len(inspected) == 1 and change == "watch":
            cache.branches[root / "one"].close()
            (root / "one/2/AGENTS.md").touch()
        return len(inspected)

    policy, evidence = win.inspect_with_files(lambda w: scan(root, cache, w)[0], inspect, watched)
    assert evidence == len(inspected) == 2
    assert (policy, watched) == scan(root)
    if change == "hardlink":
        assert path in policy[1] and path not in inspected[0][1]
    elif change == "watch":
        assert root / "one/2/AGENTS.md" in policy[0]


def test_file_worker_failure_cannot_publish_witnesses(workspace, monkeypatch):
    root, cache = workspace
    scan(root, cache)
    watched = win.WindowsStamps()

    def fail(*args):
        raise OSError("link count failed")

    monkeypatch.setattr(win.FileMetadata, "single_links", fail)
    with pytest.raises(OSError, match="link count failed"):
        win.inspect_with_files(lambda w: scan(root, cache, w)[0], lambda _: "unused", watched)
    assert not watched and not watched.leaves


def test_live_directory_checks_overlap_git_and_stay_invocation_local(workspace, monkeypatch):
    root, cache = workspace
    monkeypatch.setattr(win, "_PARALLEL_DIRECTORIES", 1)
    expected, _ = scan(root, cache)
    ready, git = Event(), Event()
    direct = win.FileMetadata.same_directory
    calls = []

    def check(metadata, folder, listing):
        calls.append(folder)
        ready.set()
        assert git.wait(5)
        return direct(metadata, folder, listing)

    def query():
        git.set()
        assert ready.wait(5)
        return "git checked"

    def build(watched):
        assert cache.during_git(root, {root}, ("distro", "profile"), watched, query) == "git checked"
        return scan(root, cache, watched)[0]

    monkeypatch.setattr(win.FileMetadata, "same_directory", check)
    watched = win.WindowsStamps()
    for _ in range(2):
        calls.clear()
        ready.clear()
        git.clear()
        assert win.inspect_with_files(build, lambda _: True, watched) == (expected, True)
        assert len(calls) == len(set(calls)) == len(watched) - 1
    assert not hasattr(watched, "directories")

    # The worker cannot publish even an already checked folder across a lost watch.
    def invalidate(witness):
        assert cache.during_git(root, {root}, ("distro", "profile"), witness, query) == "git checked"
        cache.branches[root / "one"].close()
        (root / "one/3/AGENTS.md").touch()
        return scan(root, cache, witness)[0]

    actual, _ = win.inspect_with_files(invalidate, lambda _: True, win.WindowsStamps())
    assert root / "one/3/AGENTS.md" in actual[0]


def test_no_early_directory_reads_outside_matching_scope(workspace, monkeypatch):
    root, cache = workspace
    monkeypatch.setattr(win, "_PARALLEL_DIRECTORIES", 1)
    scan(root, cache)
    monkeypatch.setattr(cache, "_check_directories", lambda: pytest.fail("read unrelated directories"))
    for roots, scope in (({root}, ("other", "profile")), ({root, root.parent}, ("distro", "profile"))):
        assert cache.during_git(root, roots, scope, win._InspectionStamps(), lambda: "normal") == "normal"


def test_notifications_lost_during_replay_force_full_rescan(workspace, monkeypatch):
    root, cache = workspace
    scan(root, cache)
    original = win._Branch.lookup
    protected = root / "one/6/CLAUDE.md"

    def lose_watcher(branch, folder, metadata):
        result = original(branch, folder, metadata)
        if folder == protected.parent and result is not None:
            branch.close()
            protected.write_bytes(b"new instructions")
        return result

    monkeypatch.setattr(win._Branch, "lookup", lose_watcher)
    assert protected in scan(root, cache)[0][0]
    assert not cache.branches


def test_watcher_creation_failure_does_not_skip_protected_entries(workspace, monkeypatch):
    root, cache = workspace
    protected = root / "one/5/.claude/settings.local.json"
    protected.parent.mkdir()
    protected.write_bytes(b"{}")

    def unavailable(*_):
        raise OSError("notifications unavailable")

    monkeypatch.setattr(win, "_Branch", unavailable)
    actual = scan(root, cache)
    assert actual == scan(root)
    assert protected in actual[0][0] and not cache.branches


def test_watches_are_scoped_and_bounded(workspace, monkeypatch):
    root, cache = workspace
    monkeypatch.setattr(win, "_MAX_WATCHES", 1)
    assert scan(root, cache) == scan(root)
    assert len(cache.branches) == 1
    branch = next(iter(cache.branches.values()))
    assert cache.begin(root, {root}, set(), ("distro", "different inputs"))
    assert not branch.close.alive and not cache.branches
    assert not cache.begin(root, {root, root.parent}, set(), ())
    assert not win._local_ntfs(Path(r"\\wsl.localhost\example\home"))
    scan(root, cache)
    monkeypatch.setattr(native_policy, "_INVENTORY_LIMIT", 13)
    with pytest.raises(ValueError, match="inventory budget exceeded"):
        scan(root, cache)


def test_leaf_recheck_requires_same_names_identity_and_single_links(workspace, tmp_path):
    root, cache = workspace
    scan(root, cache)
    _, watched = scan(root, cache)
    folder = root / "two/2"
    transient = folder / "transient"
    transient.touch()
    transient.unlink()
    os.utime(folder, ns=(folder.stat().st_atime_ns, watched[folder][2] + 1_000_000_000))
    assert native_policy.path_stamp(folder) != watched[folder]
    assert not _inventory_changed(watched)
    outside = tmp_path / "outside"
    os.link(folder / "文件🌱.txt", outside)
    assert _inventory_changed(watched)
    outside.unlink()
    (folder / "extra").mkdir()
    assert _inventory_changed(watched)
    folder.rename(tmp_path / "old")
    folder.mkdir()
    (folder / "文件🌱.txt").touch()
    assert _inventory_changed(watched)
    assert scan(root, cache) == scan(root)


def test_never_cache_descendants_of_junctions(workspace, tmp_path):
    import _winapi

    root, cache = workspace
    target = tmp_path / "outside"
    target.mkdir()
    link = root / "one/junction"
    _winapi.CreateJunction(str(target), str(link))
    scan(root, cache)
    assert link not in cache.branches[root / "one"].listings
    (target / "AGENTS.md").touch()
    actual = scan(root, cache)
    assert actual == scan(root)
    assert target / "AGENTS.md" in actual[0][0]
