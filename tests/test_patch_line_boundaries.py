"""A patch must target complete, unambiguous lines and preserve untouched bytes."""
import asyncio
import json

import pytest

from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolRegistry


def _patch(root, hunk, *, dry_run=False, extra=""):
    registry = ToolRegistry()
    register_file_tools(registry, str(root))
    patch = f"*** Begin Patch\n{extra}*** Update File: case.txt\n@@\n{hunk}\n*** End Patch"
    return asyncio.run(registry.execute("apply_patch", {"patch": patch, "dry_run": dry_run}))


@pytest.mark.parametrize("original,hunk", [
    ("    return 10\n", "-    return 1\n+    return 2"),
    ("subtotal = 5\n", "-total = 5\n+total = 6"),
    ("prea\nb\n", " a\n-b\n+B"),
    ("a\nb-tail\n", " a\n-b\n+B"),
    ("a\u2028b\n", "-b\n+B"),
])
def test_patch_substrings_never_modify_any_file(tmp_path, original, hunk):
    target = tmp_path / "case.txt"
    target.write_bytes(original.encode())
    extra = "*** Add File: extra.txt\n+unrelated\n"
    for dry_run in (True, False):
        result = _patch(tmp_path, hunk, dry_run=dry_run, extra=extra)
        assert result.get("code") == "patch_precondition_failed", result
        assert "did not match" in result["error"]
        assert not (tmp_path / "extra.txt").exists()
        assert target.read_bytes() == original.encode()


@pytest.mark.parametrize("original,hunk,expected", [
    (b"subtotal = 5\ntotal = 5\n", "-total = 5\n+total = 6", b"subtotal = 5\ntotal = 6\n"),
    (b"a\nb\nc\n", "-b", b"a\nc\n"),
    (b"a\nb  \nc\n", "-b", b"a\nc\n"),
    (b"a\nb\n", "-a", b"b\n"),
    (b"a\nb", "-b", b"a\n"),
    (b"a\r\n", "-a", b""),
    (b"a\nb", "-b\n+B\n+C", b"a\nB\nC"),
    (b"a\r\nb", " b\n+c", b"a\r\nb\r\nc"),
    (b"a\r\nb", " b\n+c\n+d", b"a\r\nb\r\nc\r\nd"),
    (b"a\r\nb", " a\n-b", b"a\r\n"),
    (b"a\r\nb", "-b\n+B\n+C", b"a\r\nB\r\nC"),
    (b"a\r\nb\nc\r\nd\n", "-b\n+B", b"a\r\nB\nc\r\nd\n"),
    (b"a\r\nb\nc\r\nd\n", " a\n-b\n c", b"a\r\nc\r\nd\n"),
    (b"a\r\nb\nc\r\nd", " a\n+b2\n b\n@@\n-c\n+C", b"a\r\nb2\r\nb\nC\r\nd"),
    (b"\xef\xbb\xbfa\r\nb\r\nc\n", "-b\n+B\n+extra", b"\xef\xbb\xbfa\r\nB\r\nextra\r\nc\n"),
    (b"a \na\n", "-a\n+A", b"a \nA\n"),
])
def test_patch_keeps_line_endings_and_only_changes_complete_matches(tmp_path, original, hunk, expected):
    target = tmp_path / "case.txt"
    target.write_bytes(original)
    result = _patch(tmp_path, hunk, dry_run=True)
    assert not result["error"], result
    assert target.read_bytes() == original
    result = _patch(tmp_path, hunk)
    assert not result["error"], result
    assert json.loads(result["output"])["status"] == "applied"
    assert target.read_bytes() == expected


@pytest.mark.parametrize("original,hunk", [
    (b"x\nx\nx\n", " x\n-x\n+y"),
    (b"x \nx  \n", "-x\n+y"),
    (b"x\nx\n", "-x\n+y"),
])
def test_patch_refuses_overlapping_and_whitespace_ambiguous_matches(tmp_path, original, hunk):
    target = tmp_path / "case.txt"
    target.write_bytes(original)
    result = _patch(tmp_path, hunk)
    assert "matched 2 places" in result["error"]
    assert target.read_bytes() == original
