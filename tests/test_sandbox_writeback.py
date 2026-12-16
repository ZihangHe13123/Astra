"""Host writeback tests use synthetic files, frozen candidates and private authority directories."""

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest

from agent.cli import strict_sandbox
from agent.sandbox import writeback
from agent.sandbox.strict_files import capture_selected
from agent.sandbox.transaction import Transaction


def test_undeclared_host_file_is_never_a_new_destination(tmp_path):
    if os.name != "posix":
        pytest.skip("strict source admission uses POSIX directory handles")
    source = tmp_path / "project"
    source.mkdir()
    (source / "chosen.txt").write_text("chosen")
    (source / "other.txt").write_text("editor's file")
    identities = {}
    capture_selected(source, ["chosen.txt"], identities=identities)
    with pytest.raises(ValueError):
        writeback.admission(source, identities, ["other.txt"])
    assert (source / "other.txt").read_text() == "editor's file"


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    """Exercise real admission/review; only Docker's private volume is substituted."""
    import copy
    from agent.sandbox import transaction as runtime
    from agent.sandbox.strict_docker import StrictDocker

    if os.name != "posix":
        pytest.skip("strict host filesystem admission requires POSIX")
    source = tmp_path / "project"
    source.mkdir()
    home = tmp_path / "control"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    for name in ("AGENT_TOOL_POLICY", "AGENT_TOOL_ALLOW", "AGENT_TOOL_DENY"):
        monkeypatch.delenv(name, raising=False)
    workspace = {}

    async def engine(_source=None):
        return "unix:///fixture-docker.sock", "fixture-engine"

    async def image(_name, _endpoint, _source=None):
        return "fixture-image"

    async def setup(self, files):
        workspace[self.prefix] = copy.deepcopy(files)
        return {"id": "fixture"}

    async def ready(self, holder):
        pass

    async def clean(self, **kwargs):
        pass

    async def snapshot(self, holder, action, data=None):
        assert action == "snapshot"
        return json.dumps(workspace[self.prefix]).encode()

    monkeypatch.setattr(runtime, "engine_id", engine)
    monkeypatch.setattr(runtime, "local_image", image)
    monkeypatch.setattr(StrictDocker, "setup", setup)
    monkeypatch.setattr(StrictDocker, "ready", ready)
    monkeypatch.setattr(StrictDocker, "clean", clean)
    monkeypatch.setattr(StrictDocker, "helper", snapshot)

    def make(changes, *, inputs=None, new=(), opt=True):
        import base64

        picked = inputs or ["a.txt", "b.txt"]
        for name in picked:
            path = source / name
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("base " + name)
                path.chmod(0o644)

        async def run():
            txn = await Transaction.start(source, picked, owner="local-cli", allow_writeback=opt, new_paths=list(new))
            files = workspace[txn.backend(txn.status()).prefix]
            for path, data in changes.items():
                if data is None:
                    files.pop(path)
                else:
                    blob, mode = data if isinstance(data, tuple) else (data, 0o644)
                    files[path] = {"data": base64.b64encode(blob).decode(), "mode": mode}
            await txn.review()
            return txn

        return asyncio.run(run())

    return source, make


def test_approval_binds_selection_bytes_modes_and_operator_not_model(frozen):
    from agent.sandbox.transaction import TOOLS

    source, make = frozen
    txn = make({"a.txt": (b"changed", 0o600), "b.txt": None, "new.txt": b"output"}, new=["new.txt"])
    p = writeback.plan(txn, ["a.txt", "new.txt"])
    assert {r["path"] for r in p["changes"]} == {"a.txt", "new.txt"}
    assert not {"apply", "plan", "reconcile", "restore-missing"}.intersection(TOOLS)

    def confirm(action, view):
        assert action == "apply" and view == p
        assert (source / "a.txt").read_text() == "base a.txt" and not (source / "new.txt").exists()
        return True

    result = writeback.apply(txn, p["approval_digest"], confirm)
    assert result["state"] == "applied" and set(result["observations"]) == {"a.txt", "new.txt"}
    assert (source / "a.txt").read_bytes() == b"changed" and ((source / "a.txt").stat().st_mode & 0o777) == 0o600
    assert (source / "b.txt").read_text() == "base b.txt" and (source / "new.txt").read_bytes() == b"output"
    assert (Path(result["recovery_directory"]) / "original-000").read_text() == "base a.txt"
    (source / "a.txt").write_text("later editor work")

    def unexpected(*args):
        pytest.fail("a completed approval must not run again")

    assert writeback.apply(txn, p["approval_digest"], unexpected) == result
    assert writeback.reconcile(txn) == result
    assert asyncio.run(txn.discard())["state"] == "applied"
    assert (source / "a.txt").read_text() == "later editor work"


def test_exact_delete_and_mode_only(frozen):
    source, make = frozen
    txn = make({"a.txt": None, "b.txt": (b"base b.txt", 0o700)})
    p = writeback.plan(txn, ["a.txt", "b.txt"])
    assert [r["operation"] for r in p["changes"]] == ["delete", "mode"]
    result = writeback.apply(txn, p["approval_digest"], lambda *_: True)
    assert result["state"] == "applied" and not (source / "a.txt").exists()
    assert (source / "b.txt").read_text() == "base b.txt" and (source / "b.txt").stat().st_mode & 0o777 == 0o700


def _purge_attempt(source, txn, monkeypatch, capsys, *options):
    monkeypatch.setenv("ASTRA_WORKSPACE", str(source))
    code = strict_sandbox.main(["purge", txn.id, *options])
    output = capsys.readouterr()
    return code, json.loads(output.out if code == 0 else output.err)


def test_purge_discarded_removes_all_host_evidence(frozen, monkeypatch, capsys):
    from agent.sandbox.transaction import TOOLS

    source, make = frozen
    txn = make({"a.txt": b"change"})
    assert asyncio.run(txn.discard())["state"] == "discarded"
    (txn.root / "call-001.json").write_text("private receipts", encoding="utf-8")
    turns = txn.root / "conversations"
    turns.mkdir()
    (turns / "turn.jsonl").write_text("private turns", encoding="utf-8")
    assert "purge" not in TOOLS
    assert Transaction.list_owned(source, "local-cli") == [{"id": txn.id, "state": "discarded"}]
    assert _purge_attempt(source, txn, monkeypatch, capsys) == (
        0, {"id": txn.id, "state": "discarded", "result": "deleted"},
    )
    assert not txn.root.exists() and not Transaction.list_owned(source, "local-cli")
    with pytest.raises(FileNotFoundError):
        Transaction.open(source, txn.id, owner="local-cli")


@pytest.mark.parametrize("state", ["reviewed", "active", "unknown"])
def test_purge_refuses_unresolved_task_without_changing_evidence(frozen, monkeypatch, capsys, state):
    source, make = frozen
    txn = make({"a.txt": b"change"})
    record = txn.status()
    record["state"] = state
    txn.save(record)
    before = {path.name: path.read_bytes() for path in txn.root.iterdir()}
    code, error = _purge_attempt(source, txn, monkeypatch, capsys, "--include-originals")
    assert code == 1 and "discard" in error["error"] and "reconcile" in error["error"]
    assert {path.name: path.read_bytes() for path in txn.root.iterdir()} == before


def test_purge_applied_requires_explicit_originals_opt_in(frozen, monkeypatch, capsys):
    source, make = frozen
    txn = make({"a.txt": b"published"})
    plan = writeback.plan(txn, ["a.txt"])
    applied = writeback.apply(txn, plan["approval_digest"], lambda *_: True)
    original = Path(applied["recovery_directory"]) / "original-000"

    code, error = _purge_attempt(source, txn, monkeypatch, capsys)
    assert code == 1 and error["error"] == (
        "the writeback kept the originals for rollback; add --include-originals once they are no longer needed"
    )
    assert original.read_bytes() == b"base a.txt"
    assert _purge_attempt(source, txn, monkeypatch, capsys, "--include-originals") == (
        0, {"id": txn.id, "state": "applied", "result": "deleted"},
    )
    assert not txn.root.exists() and not original.exists()
    assert (source / "a.txt").read_bytes() == b"published"


@pytest.mark.parametrize("mismatch", ["owner", "source"])
def test_purge_requires_matching_workspace_and_owner(frozen, tmp_path, mismatch):
    source, make = frozen
    txn = make({"a.txt": b"change"})
    asyncio.run(txn.discard())
    other = tmp_path / "other-project"
    other.mkdir()
    args = strict_sandbox.parser().parse_args(["purge", txn.id])
    with pytest.raises(PermissionError):
        asyncio.run(strict_sandbox.dispatch(
            args, other if mismatch == "source" else source,
            "other-owner" if mismatch == "owner" else "local-cli",
        ))
    assert txn.status()["state"] == "discarded"


def test_purge_refuses_symlinked_task_directory(frozen, monkeypatch, capsys):
    source, make = frozen
    txn = make({"a.txt": b"change"})
    asyncio.run(txn.discard())
    saved = txn.root.with_name("saved-original")
    txn.root.rename(saved)
    txn.root.symlink_to(saved, target_is_directory=True)
    before = (saved / "state.json").read_bytes()
    code, _ = _purge_attempt(source, txn, monkeypatch, capsys)
    assert code == 1 and txn.root.is_symlink() and (saved / "state.json").read_bytes() == before


def test_purge_refuses_task_with_a_live_owner_lock(frozen, monkeypatch, capsys):
    source, make = frozen
    txn = make({"a.txt": b"change"})
    asyncio.run(txn.discard())
    with txn.lock():
        code, error = _purge_attempt(source, txn, monkeypatch, capsys)
        assert code == 1 and "discard" in error["error"] and "reconcile" in error["error"]
    assert txn.status()["state"] == "discarded"


def test_purge_reports_renamed_path_on_removal_failure(frozen, monkeypatch, capsys):
    source, make = frozen
    txn = make({"a.txt": b"change"})
    asyncio.run(txn.discard())
    attempted = []

    def fail_removal(path, *_args, **_kwargs):
        attempted.append(Path(path))
        raise PermissionError("fixture prevents recursive removal")

    monkeypatch.setenv("ASTRA_WORKSPACE", str(source))
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", fail_removal)
        code, error = _purge_attempt(source, txn, monkeypatch, capsys)
    renamed, = attempted
    assert code == 1 and str(renamed) in error["error"] and renamed.is_dir()
    assert renamed.parent == txn.root.parent and renamed.name.startswith(f".{txn.id}.purging-")
    assert not txn.root.exists() and not Transaction.list_owned(source, "local-cli")


def test_discard_only_legacy_task_never_acquires_writeback(frozen):
    source, make = frozen
    txn = make({"a.txt": b"changed"}, opt=False)
    with pytest.raises(ValueError, match="discard-only"):
        writeback.plan(txn, ["a.txt"])
    assert (source / "a.txt").read_text() == "base a.txt"


def test_decline_replan_and_cross_transaction_tokens(frozen):
    source, make = frozen
    a = make({"a.txt": b"candidate", "b.txt": b"second"})
    b = make({"a.txt": b"candidate", "b.txt": b"second"})
    p = writeback.plan(a, ["a.txt"])
    q = writeback.plan(b, ["a.txt"])
    assert p["candidate_digest"] == q["candidate_digest"] and p["approval_digest"] != q["approval_digest"]
    with pytest.raises(ValueError):
        writeback.apply(b, p["approval_digest"], lambda *_: True)
    later = writeback.plan(a, ["b.txt"])
    with pytest.raises(ValueError):
        writeback.apply(a, p["approval_digest"], lambda *_: True)
    with pytest.raises(PermissionError):
        writeback.apply(a, later["approval_digest"], lambda *_: False)
    with pytest.raises(ValueError):
        writeback.apply(a, later["approval_digest"], lambda *_: True)
    assert (source / "a.txt").read_text() == "base a.txt" and (source / "b.txt").read_text() == "base b.txt"


@pytest.mark.parametrize(
    "change",
    [
        "contents",
        "same-bytes-replacement",
        "parent",
        "root",
        "symlink",
        "hardlink",
        "mode",
        "policy",
        "candidate",
        "review",
    ],
)
def test_changes_during_confirmation_prevent_all_writes(frozen, tmp_path, monkeypatch, change):
    source, make = frozen
    a = source / "dir/a.txt"
    txn = make({"dir/a.txt": b"after", "b.txt": b"also after"}, inputs=["dir/a.txt", "b.txt"])
    p = writeback.plan(txn, ["b.txt", "dir/a.txt"])
    kept = tmp_path / "user-version"

    def during(*_):
        if change == "contents":
            a.write_text("manual edit")
        elif change == "same-bytes-replacement":
            kept.write_bytes(a.read_bytes())
            os.replace(kept, a)
        elif change == "parent":
            a.parent.rename(kept)
            a.parent.mkdir()
            a.write_text("other directory")
        elif change == "root":
            source.rename(kept)
            source.mkdir()
            (source / "b.txt").write_text("replacement workspace")
        elif change == "symlink":
            kept.write_text("unrelated")
            a.unlink()
            a.symlink_to(kept)
        elif change == "hardlink":
            os.link(a, kept)
        elif change == "mode":
            a.chmod(0o600)
        elif change == "policy":
            monkeypatch.setenv("AGENT_TOOL_POLICY", "locked")
        elif change == "candidate":
            c = json.loads((txn.root / "candidate.json").read_text())
            c["dir/a.txt"]["data"] = "eA=="
            (txn.root / "candidate.json").write_text(json.dumps(c))
        else:
            r = json.loads((txn.root / "review.json").read_text())
            r["changes"] = []
            (txn.root / "review.json").write_text(json.dumps(r))
        return True

    with pytest.raises((ValueError, OSError)):
        writeback.apply(txn, p["approval_digest"], during)
    assert (source / "b.txt").read_text() in {"base b.txt", "replacement workspace"}
    if change == "symlink":
        assert kept.read_text() == "unrelated"
    assert txn.status().get("writeback") is None


def test_new_name_collision_and_ignored_paths(frozen):
    source, make = frozen
    (source / "outside.txt").write_text("never admitted")
    txn = make({"outside.txt": b"candidate", "new.txt": b"candidate", "a.txt": b"candidate"}, new=["new.txt"])
    with pytest.raises(ValueError, match="not admitted"):
        writeback.plan(txn, ["outside.txt"])
    p = writeback.plan(txn, ["a.txt", "new.txt"])

    def editor(*_):
        (source / "new.txt").write_text("editor created this")
        return True

    with pytest.raises(ValueError, match="already exists"):
        writeback.apply(txn, p["approval_digest"], editor)
    assert (source / "outside.txt").read_text() == "never admitted" and (source / "a.txt").read_text() == "base a.txt"
    assert (source / "new.txt").read_text() == "editor created this"
    (source / ".gitignore").write_text("a.txt\n")
    with pytest.raises(ValueError, match="ignored"):
        writeback.plan(txn, ["a.txt"])


def test_summary_only_review_expands_complete_binary_bytes(frozen):
    source, make = frozen
    data = b"\x00\xffpayload" * 8192
    txn = make({"a.txt": data})
    bounded = writeback.plan(txn, ["a.txt"])
    assert bounded["state"] == "full_review_required" and bounded["approval_digest"] is None
    assert "after_bytes" not in bounded["changes"][0]
    p = writeback.plan(txn, ["a.txt"], full=True)
    import base64

    assert not p["changes"][0]["preview_complete"]
    assert base64.b64decode(p["changes"][0]["after_bytes"]) == data

    def confirm(action, review):
        assert action == "apply" and review == p
        return True

    assert writeback.apply(txn, p["approval_digest"], confirm)["state"] == "applied"
    assert (source / "a.txt").read_bytes() == data


def crash_publish(txn, source, token, stop, *, before=False):
    """Terminate a separate operator process at a real namespace operation. No product fault switch."""
    import subprocess, sys

    code = """
import os,sys
from pathlib import Path
from agent.sandbox import writeback as wb
from agent.sandbox.transaction import Transaction
txn=Transaction.open(Path(sys.argv[1]),sys.argv[2],owner='local-cli')
real=wb.sync_move
def interrupted(a,src,b,dst):
    if dst==sys.argv[4] and sys.argv[5]=='before': os._exit(76)
    real(a,src,b,dst)
    if dst==sys.argv[4]: os._exit(76)
wb.sync_move=interrupted
wb.apply(txn,sys.argv[3],lambda *_:True)
"""
    p = subprocess.run(
        [sys.executable, "-c", code, str(source), txn.id, token, stop, "before" if before else "after"],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=18,
    )
    assert p.returncode == 76, (p.stdout, p.stderr)


@pytest.mark.parametrize(
    "stop,before,expected",
    [
        ("original-000", True, "writeback_not_applied"),
        ("original-000", False, "writeback_unknown"),
        ("a.txt", False, "writeback_partial"),
        ("b.txt", False, "applied"),
    ],
)
def test_interruption_observes_each_member_without_replay(frozen, stop, before, expected):
    source, make = frozen
    txn = make({"a.txt": b"A", "b.txt": b"B"})
    p = writeback.plan(txn, ["a.txt", "b.txt"])
    token = p["approval_digest"]
    crash_publish(txn, source, token, stop, before=before)
    snapshot = lambda: {q.name: q.read_bytes() for q in source.iterdir()}
    observed = snapshot()
    assert txn.status()["state"] == "writeback_unknown"
    rec = writeback.reconcile(txn)
    assert rec["state"] == expected and snapshot() == observed
    assert writeback.reconcile(txn) == rec and snapshot() == observed
    if expected != "applied":
        with pytest.raises(ValueError):
            writeback.apply(txn, token, lambda *_: True)
    if expected in {"writeback_unknown", "writeback_partial"}:
        with pytest.raises(ValueError):
            asyncio.run(txn.discard())
    if stop == "original-000" and not before:
        assert rec["observations"] == {"a.txt": "reserved", "b.txt": "untouched"}
        with pytest.raises(PermissionError):
            writeback.restore_missing(txn, token, lambda *_: False)
        assert not (source / "a.txt").exists()
        final = writeback.restore_missing(txn, token, lambda *_: True)
        assert final["state"] == "writeback_not_applied" and (source / "a.txt").read_text() == "base a.txt"
    if expected == "writeback_partial":
        assert observed == {"a.txt": b"A", "b.txt": b"base b.txt"}


def test_new_editor_file_wins_at_publication_and_during_recovery(frozen, monkeypatch):
    source, make = frozen
    txn = make({"a.txt": b"candidate"})
    p = writeback.plan(txn, ["a.txt"])
    token = p["approval_digest"]
    real = writeback.sync_move

    def editor_arrives(src_fd, src, dst_fd, dst):
        if dst == "a.txt":
            (source / "a.txt").write_text("new editor file")
        real(src_fd, src, dst_fd, dst)

    monkeypatch.setattr(writeback, "sync_move", editor_arrives)
    with pytest.raises(FileExistsError):
        writeback.apply(txn, token, lambda *_: True)
    rec = writeback.reconcile(txn)
    assert rec["state"] == "writeback_unknown" and (source / "a.txt").read_text() == "new editor file"
    with pytest.raises(ValueError):
        writeback.restore_missing(txn, token, lambda *_: True)
    assert (Path(rec["recovery_directory"]) / "original-000").read_text() == "base a.txt"


def test_reconcile_never_attributes_identical_foreign_bytes(frozen):
    source, make = frozen
    txn = make({"new.txt": b"identical"}, new=["new.txt"])
    p = writeback.plan(txn, ["new.txt"])
    crash_publish(txn, source, p["approval_digest"], "new.txt", before=True)
    (source / "new.txt").write_bytes(b"identical")
    assert writeback.reconcile(txn)["state"] == "writeback_unknown"
    assert (source / "new.txt").read_bytes() == b"identical"


@pytest.mark.parametrize("action", ["ask", "deny"])
@pytest.mark.parametrize("tool", ["sandbox_writeback", "write_file", "apply_patch"])
def test_writeback_refuses_a_restricted_second_path_before_confirmation(frozen, monkeypatch, tool, action):
    from agent.runtime.tools.policy import ToolPolicy
    from agent.sandbox.writeback_fs import Conflict

    source, make = frozen
    txn = make({"a.txt": b"first", "b.txt": b"second"})
    token = writeback.plan(txn, ["a.txt", "b.txt"])["approval_digest"]

    # Supply a live path rule without changing the mode or the admission allow/deny sets.
    policy = ToolPolicy.from_env()
    policy.add_rule_shortcut(tool, action, path="b.txt")
    monkeypatch.setattr(ToolPolicy, "from_env", classmethod(lambda cls: policy))

    with pytest.raises(Conflict, match=r"b\.txt"):
        writeback.apply(txn, token, lambda *_: pytest.fail("policy must block before operator confirmation"))
    assert (source / "a.txt").read_bytes() == b"base a.txt"
    assert (source / "b.txt").read_bytes() == b"base b.txt"
    assert txn.status()["revoked_approval"]["digest"] == token
    assert writeback.plan(txn, ["a.txt"])["approval_digest"]


def test_policy_and_ignored_files_are_rechecked_in_real_git_worktree(frozen, monkeypatch):
    import subprocess

    source, make = frozen
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    txn = make({"a.txt": b"candidate"})
    p = writeback.plan(txn, ["a.txt"])

    def change_ignore(*_):
        (source / ".gitignore").write_text("a.txt\n")
        return True

    with pytest.raises(ValueError, match="ignored"):
        writeback.apply(txn, p["approval_digest"], change_ignore)
    (source / ".gitignore").unlink()
    with pytest.raises(ValueError, match="superseded"):
        writeback.apply(txn, p["approval_digest"], lambda *_: True)
    p = writeback.plan(txn, ["a.txt"])
    monkeypatch.setenv("AGENT_TOOL_DENY", "write_file")
    with pytest.raises(ValueError, match="policy"):
        writeback.apply(txn, p["approval_digest"], lambda *_: True)
    assert (source / "a.txt").read_text() == "base a.txt"


def test_editor_save_just_before_reservation_is_returned(frozen, monkeypatch):
    source, make = frozen
    txn = make({"a.txt": b"candidate"})
    p = writeback.plan(txn, ["a.txt"])
    real = writeback.sync_move

    def with_save(a, src, b, dst):
        if dst == "original-000":
            other = source / "editor-save"
            other.write_text("editor won")
            os.replace(other, source / "a.txt")
        real(a, src, b, dst)

    monkeypatch.setattr(writeback, "sync_move", with_save)
    with pytest.raises(ValueError, match="during reservation"):
        writeback.apply(txn, p["approval_digest"], lambda *_: True)
    assert (source / "a.txt").read_text() == "editor won"


def test_missing_original_restoration_cannot_overwrite_intervening_editor(frozen):
    source, make = frozen
    txn = make({"a.txt": b"candidate"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000")
    rec = writeback.reconcile(txn)
    assert rec["observations"] == {"a.txt": "reserved"}

    def save(*_):
        (source / "a.txt").write_text("intervening editor")
        return True

    with pytest.raises(ValueError, match="changed"):
        writeback.restore_missing(txn, token, save)
    assert (source / "a.txt").read_text() == "intervening editor"
    assert (Path(rec["recovery_directory"]) / "original-000").read_text() == "base a.txt"


def test_after_publication_external_removal_is_not_reported_as_untouched(frozen):
    source, make = frozen
    txn = make({"new.txt": b"new"}, new=["new.txt"])
    token = writeback.plan(txn, ["new.txt"])["approval_digest"]
    crash_publish(txn, source, token, "new.txt")
    (source / "new.txt").unlink()
    rec = writeback.reconcile(txn)
    assert rec["state"] == "writeback_unknown" and rec["observations"]["new.txt"] == "diverged"


def test_source_lease_excludes_concurrent_transactions(frozen):
    from agent.runtime.instance_lock import InstanceAlreadyRunning

    source, make = frozen
    first = make({"a.txt": b"one"})
    second = make({"a.txt": b"two"})
    p = writeback.plan(second, ["a.txt"])
    with writeback._source_lock(first, first.status()), pytest.raises(InstanceAlreadyRunning):
        writeback.apply(second, p["approval_digest"], lambda *_: True)
    assert (source / "a.txt").read_text() == "base a.txt"
    writeback.apply(first, writeback.plan(first, ["a.txt"])["approval_digest"], lambda *_: True)
    with pytest.raises(ValueError):
        writeback.apply(second, p["approval_digest"], lambda *_: True)
    assert (source / "a.txt").read_bytes() == b"one"


def test_existing_user_extended_attribute_survives(frozen):
    import subprocess, sys

    source, make = frozen
    path = source / "a.txt"
    path.write_text("base a.txt")
    if sys.platform == "darwin":
        subprocess.run(["xattr", "-w", "com.example.astra-fixture", "important", str(path)], check=True)

        def get():
            return subprocess.check_output(["xattr", "-p", "com.example.astra-fixture", str(path)], text=True).strip()
    else:
        os.setxattr(path, "user.astra-fixture", b"important")

        def get():
            return os.getxattr(path, "user.astra-fixture").decode()

    txn = make({"a.txt": b"update"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    assert writeback.apply(txn, token, lambda *_: True)["state"] == "applied"
    assert get() == "important"


def change_editor_attribute(path):
    import subprocess, sys

    if sys.platform == "darwin":
        subprocess.run(["xattr", "-w", "com.example.astra-editor", "updated", str(path)], check=True)
    else:
        os.setxattr(path, "user.astra-editor", b"updated")


def test_editor_metadata_save_during_reservation_keeps_the_edited_original(frozen, monkeypatch):
    source, make = frozen
    path = source / "a.txt"
    txn = make({"a.txt": b"candidate"})
    original = path.stat()
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    move = writeback.sync_move

    def editor_save(src, old, dst, new):
        if new == "original-000":
            change_editor_attribute(path)
        move(src, old, dst, new)

    monkeypatch.setattr(writeback, "sync_move", editor_save)
    with pytest.raises(ValueError, match="changed during reservation"):
        writeback.apply(txn, token, lambda *_: True)
    assert os.path.samestat(original, path.stat()) and path.read_text() == "base a.txt"
    assert writeback.reconcile(txn)["observations"] == {"a.txt": "diverged"}


def test_recovery_checks_saved_metadata_and_current_ignore_rules(frozen):
    source, make = frozen
    txn = make({"a.txt": b"after"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000")
    observed = writeback.reconcile(txn)
    assert observed["observations"] == {"a.txt": "reserved"}
    original = Path(observed["recovery_directory"]) / "original-000"
    ignore = source / ".gitignore"
    ignore.write_text("a.txt\n")
    with pytest.raises(ValueError, match="ignored"):
        writeback.restore_missing(txn, token, lambda *_: True)
    assert original.read_text() == "base a.txt" and not (source / "a.txt").exists()
    ignore.unlink()
    change_editor_attribute(original)
    assert writeback.reconcile(txn)["observations"] == {"a.txt": "changed_recovery_copy"}
    with pytest.raises(ValueError, match="no matching reserved originals"):
        writeback.restore_missing(txn, token, lambda *_: True)
    assert original.exists() and not (source / "a.txt").exists()


def test_not_applied_may_be_discarded_without_reopening_reconciliation(frozen):
    source, make = frozen
    txn = make({"a.txt": b"candidate"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000", before=True)
    assert writeback.reconcile(txn)["state"] == "writeback_not_applied"
    assert asyncio.run(txn.discard())["state"] == "discarded"
    with pytest.raises(ValueError, match="discarded"):
        writeback.reconcile(txn)
    assert txn.status()["state"] == "discarded"


@pytest.mark.parametrize("edit_remaining", [False, True])
def test_second_interruption_during_discard_checks_remaining_private_files(frozen, edit_remaining):
    import subprocess, sys

    source, make = frozen
    txn = make({"a.txt": b"new A", "b.txt": b"new B"})
    token = writeback.plan(txn, ["a.txt", "b.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000", before=True)
    observation = writeback.reconcile(txn)
    assert observation["state"] == "writeback_not_applied"
    script = """
import asyncio, os, sys
from pathlib import Path
from agent.sandbox.transaction import Transaction
txn = Transaction.open(Path(sys.argv[1]), sys.argv[2], owner="local-cli")
unlink = os.unlink
def stop_after_first_release(path, *args, **kwargs):
    unlink(path, *args, **kwargs)
    if path == "candidate-000":
        os._exit(79)
os.unlink = stop_after_first_release
asyncio.run(txn.discard())
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(source), txn.id],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 79, (proc.stdout, proc.stderr)
    storage = Path(observation["recovery_directory"])
    remaining = storage / "candidate-001"
    assert not (storage / "candidate-000").exists() and remaining.read_bytes() == b"new B"
    if edit_remaining:
        remaining.write_text("operator's retained evidence")
        with pytest.raises(ValueError, match="remaining staged file changed"):
            asyncio.run(txn.discard())
        assert remaining.read_text() == "operator's retained evidence"
    else:
        assert asyncio.run(txn.discard())["state"] == "discarded" and not storage.exists()
    assert (source / "a.txt").read_text() == "base a.txt" and (source / "b.txt").read_text() == "base b.txt"


def test_existing_version_one_prepared_journal_can_restore_its_original(frozen):
    from agent.sandbox.strict_files import digest

    source, make = frozen
    txn = make({"a.txt": b"after"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000")
    record = txn.status()
    journal = record["writeback"]
    journal["version"] = 1
    staged = []
    for entry in journal["entries"]:
        entry.pop("original_metadata", None)
        entry.pop("staged_metadata", None)
        staged.append([entry["path"], entry["original_id"], entry.get("staged_id"), entry.get("staged_gid")])
    journal["prepared_digest"] = digest([token, journal["storage_identity"], staged])
    txn.save(record)
    assert writeback.reconcile(txn)["observations"] == {"a.txt": "reserved"}
    assert writeback.restore_missing(txn, token, lambda *_: True)["state"] == "writeback_not_applied"
    assert (source / "a.txt").read_text() == "base a.txt"


def test_unavailable_exclusive_publish_fails_before_source_mutation(frozen, monkeypatch):
    import errno
    from agent.sandbox import writeback_fs

    source, make = frozen
    txn = make({"a.txt": b"candidate"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]

    def unsupported(*_):
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable on this fixture")

    monkeypatch.setattr(writeback_fs, "move_exclusive", unsupported)
    with pytest.raises(OSError):
        writeback.apply(txn, token, lambda *_: True)
    rec = writeback.reconcile(txn)
    assert rec["state"] == "writeback_not_applied" and rec["observations"] == {"a.txt": "not_started"}
    assert (source / "a.txt").read_text() == "base a.txt"
    asyncio.run(txn.discard())
    assert not Path(rec["recovery_directory"]).exists()


def test_damaged_staging_file_never_reaches_the_source(frozen, monkeypatch):
    source, make = frozen
    txn = make({"a.txt": b"approved"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    mark = writeback._mark

    def change_private_bytes(tx, record, entry, step):
        mark(tx, record, entry, step)
        if step == "publishing":
            (writeback._slots(tx, record["writeback"]) / entry["candidate_slot"]).write_bytes(b"damaged")

    monkeypatch.setattr(writeback, "_mark", change_private_bytes)
    with pytest.raises(ValueError, match="candidate changed"):
        writeback.apply(txn, token, lambda *_: True)
    assert (source / "a.txt").read_text() == "base a.txt"
    assert writeback.reconcile(txn)["state"] != "applied"


def test_parent_only_access_control_does_not_prevent_new_file(frozen):
    import subprocess, sys

    if sys.platform != "darwin":
        pytest.skip("macOS ACL fixture")
    source, make = frozen
    evidence = source / "dir"
    evidence.mkdir()
    subprocess.run(["chmod", "+a", "everyone allow readattr", str(evidence)], check=True)
    try:
        txn = make({"dir/note.txt": b"allowed"}, new=["dir/note.txt"])
        p = writeback.plan(txn, ["dir/note.txt"])
        assert writeback.apply(txn, p["approval_digest"], lambda *_: True)["state"] == "applied"
        assert (evidence / "note.txt").read_bytes() == b"allowed"
    finally:
        subprocess.run(["chmod", "-N", str(evidence)], check=True)


@pytest.mark.parametrize("scope", ["above project", "target parent"])
def test_other_accounts_cannot_control_a_writeback_parent(frozen, scope):
    import stat

    source, make = frozen
    txn = make({"a.txt": b"first", "sub/b.txt": b"second"}, inputs=["a.txt", "sub/b.txt"])
    token = writeback.plan(txn, ["a.txt", "sub/b.txt"])["approval_digest"]
    parent = source.parent if scope == "above project" else source / "sub"
    original_mode = stat.S_IMODE(parent.stat().st_mode)

    def share_parent(*_):
        parent.chmod(0o777)
        return True

    try:
        with pytest.raises((ValueError, PermissionError), match="untrusted"):
            writeback.apply(txn, token, share_parent)
    finally:
        parent.chmod(original_mode)
    assert (source / "a.txt").read_text() == "base a.txt" and (source / "sub/b.txt").read_text() == "base sub/b.txt"
    assert txn.status().get("writeback") is None


def test_trusted_owned_child_of_sticky_shared_directory_can_be_applied(frozen):
    source, make = frozen
    shared = source / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    txn = make({"shared/mine/a.txt": b"approved"}, inputs=["shared/mine/a.txt"])
    token = writeback.plan(txn, ["shared/mine/a.txt"])["approval_digest"]
    assert writeback.apply(txn, token, lambda *_: True)["state"] == "applied"
    assert (shared / "mine/a.txt").read_bytes() == b"approved"


def test_darwin_writeable_parent_acl_invalidates_approval(frozen):
    import subprocess, sys

    if sys.platform != "darwin":
        pytest.skip("macOS ACL fixture")
    source, make = frozen
    txn = make({"sub/a.txt": b"approved"}, inputs=["sub/a.txt"])
    token = writeback.plan(txn, ["sub/a.txt"])["approval_digest"]
    directory = source / "sub"

    def share_directory(*_):
        subprocess.run(["chmod", "+a", "everyone allow delete_child", str(directory)], check=True)
        return True

    try:
        with pytest.raises(ValueError, match="untrusted source parent"):
            writeback.apply(txn, token, share_directory)
    finally:
        subprocess.run(["chmod", "-N", str(directory)], check=True)
    assert (directory / "a.txt").read_text() == "base sub/a.txt"


def test_inheritable_directory_acl_is_not_silently_dropped(frozen):
    import subprocess, sys

    if sys.platform != "darwin":
        pytest.skip("macOS ACL fixture")
    source, make = frozen
    parent = source / "dir"
    parent.mkdir()
    subprocess.run(["chmod", "+a", "everyone allow readattr,file_inherit", str(parent)], check=True)
    try:
        txn = make({"dir/note.txt": b"candidate"}, new=["dir/note.txt"])
        with pytest.raises(ValueError, match="inherited access rules"):
            writeback.plan(txn, ["dir/note.txt"])
        assert not (parent / "note.txt").exists()
    finally:
        subprocess.run(["chmod", "-N", str(parent)], check=True)


def test_cross_filesystem_storage_refuses_writeback(frozen, monkeypatch):
    import sys, tempfile

    source, make = frozen
    if (
        not sys.platform.startswith("linux")
        or not os.path.isdir("/dev/shm")
        or os.stat("/dev/shm").st_dev == source.stat().st_dev
    ):
        pytest.skip("requires two writable host filesystems")
    with tempfile.TemporaryDirectory(dir="/dev/shm") as control:
        monkeypatch.setenv("ASTRA_HOME", control)
        txn = make({"a.txt": b"candidate"})
        with pytest.raises(ValueError, match="destination filesystem"):
            writeback.plan(txn, ["a.txt"])
        assert (source / "a.txt").read_text() == "base a.txt"


def test_same_device_different_mount_is_rejected_before_the_first_write(frozen, monkeypatch):
    source, make = frozen
    txn = make({"a.txt": b"first", "sub/b.txt": b"second"}, inputs=["a.txt", "sub/b.txt"])
    token = writeback.plan(txn, ["a.txt", "sub/b.txt"])["approval_digest"]
    sub = (source / "sub").stat()

    def remount_during_confirmation(*_):
        # Keep the underlying inode and device while modelling a second Linux mount of the directory.
        def mount_of(fd):
            info = os.fstat(fd)
            return info.st_dev, 2 if os.path.samestat(info, sub) else 1

        monkeypatch.setattr(writeback, "mount_identity", mount_of)
        return True

    with pytest.raises(ValueError, match="destination filesystem"):
        writeback.apply(txn, token, remount_during_confirmation)
    assert (source / "a.txt").read_text() == "base a.txt"
    assert (source / "sub/b.txt").read_text() == "base sub/b.txt"
    assert txn.status().get("writeback") is None


def test_linux_nodump_file_is_not_replaced_with_an_unflagged_candidate(frozen):
    import sys

    if sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64"):
        pytest.skip("requires a Linux filesystem with user-settable inode flags")
    import errno, fcntl, struct

    source, make = frozen
    flagged = source / "b.txt"
    flagged.write_text("baseline with nodump")
    with flagged.open("rb") as stream:
        flags = fcntl.ioctl(stream, 0x80086601, bytes(8))
        nodump = struct.unpack_from("=I", flags)[0] | 0x40
        try:
            fcntl.ioctl(stream, 0x40086602, struct.pack("=II", nodump, 0))
        except OSError as exc:
            if exc.errno in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EPERM):
                pytest.skip("inode flag is unavailable on this fixture")
            raise
    txn = make({"a.txt": b"first", "b.txt": b"second"})
    token = writeback.plan(txn, ["a.txt", "b.txt"])["approval_digest"]
    with pytest.raises(ValueError, match="special Linux inode flags"):
        writeback.apply(txn, token, lambda *_: True)
    assert writeback.reconcile(txn)["state"] == "writeback_not_applied"
    assert (source / "a.txt").read_text() == "base a.txt" and flagged.read_text() == "baseline with nodump"


def test_open_editor_descriptor_retains_its_inode_after_publication(frozen):
    source, make = frozen
    txn = make({"a.txt": b"approved"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    with (source / "a.txt").open("r+b", buffering=0) as editor:
        receipt = writeback.apply(txn, token, lambda *_: True)
        editor.seek(0)
        editor.write(b"later open-descriptor save")
        editor.truncate()
    assert (source / "a.txt").read_bytes() == b"approved"
    assert (
        Path(receipt["recovery_directory"]) / receipt["original_slots"]["a.txt"]
    ).read_bytes() == b"later open-descriptor save"


def require_live_image(image):
    import shutil, subprocess

    if os.name != "posix" or not shutil.which("docker"):
        pytest.skip("requires local Linux Docker and POSIX filesystem")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip("missing engine or preinstalled live test image")


def test_live_docker_launcher_and_operator_terminal(tmp_path):
    from agent.evals.sandbox_writeback import exercise

    image = "astra-sandbox:agent-system-dev"
    require_live_image(image)
    report = {}
    exercise(tmp_path, image, report)
    assert report["original_source_digest"] != report["source_after_approval"]
    assert report["remaining_owned_resources"] == {"containers": [], "volumes": []}


def test_live_docker_partial_publication_is_visible_to_fresh_cli(tmp_path, monkeypatch):
    import subprocess, sys

    image = "python:3.12-slim"
    require_live_image(image)
    source = tmp_path / "source"
    source.mkdir()
    for p in ("a.txt", "b.txt"):
        (source / p).write_text("original " + p)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "authority"))

    async def freeze():
        txn = await Transaction.start(source, ["a.txt", "b.txt"], owner="local-cli", image=image, allow_writeback=True)
        try:
            result = await txn.registry().execute(
                "execute_shell", {"command": "printf first >a.txt; printf second >b.txt"}
            )
            assert not result["error"]
            await txn.review()
        except BaseException:
            await txn.discard()
            raise
        return txn

    txn = asyncio.run(freeze())
    p = writeback.plan(txn, ["a.txt", "b.txt"])
    crash_publish(txn, source, p["approval_digest"], "a.txt")
    launcher = Path(__file__).resolve().parents[1] / "astra.py"
    for _ in range(2):
        cmd = subprocess.run(
            [sys.executable, "-B", str(launcher), "sandbox", "reconcile", txn.id],
            cwd=source,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert cmd.returncode == 3 and json.loads(cmd.stdout)["observations"] == {
            "a.txt": "applied",
            "b.txt": "untouched",
        }
    assert (source / "a.txt").read_bytes() == b"first" and (source / "b.txt").read_bytes() == b"original b.txt"


def test_new_plan_while_operator_is_reading_revokes_old_selection(frozen):
    source, make = frozen
    txn = make({"a.txt": b"first", "b.txt": b"second"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]

    def replace_plan(*_):
        writeback.plan(txn, ["b.txt"])
        return True

    with pytest.raises(ValueError, match="superseded"):
        writeback.apply(txn, token, replace_plan)
    assert (source / "a.txt").read_text() == "base a.txt" and (source / "b.txt").read_text() == "base b.txt"


def test_existing_file_acl_is_preserved(frozen):
    import subprocess, sys

    if sys.platform != "darwin":
        pytest.skip("macOS ACL fixture")
    source, make = frozen
    path = source / "a.txt"
    path.write_text("base a.txt")
    subprocess.run(["chmod", "+a", "everyone allow readattr", str(path)], check=True)
    acl = lambda: subprocess.check_output(["ls", "-le", str(path)], text=True).splitlines()[1:]
    initial = acl()
    assert initial and "readattr" in " ".join(initial)
    txn = make({"a.txt": b"modified"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    assert writeback.apply(txn, token, lambda *_: True)["state"] == "applied"
    assert acl() == initial


def test_interrupted_restoration_reconciles_without_replaying(frozen):
    import subprocess, sys

    source, make = frozen
    txn = make({"a.txt": b"candidate"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000")
    script = """
import os,sys
from pathlib import Path
from agent.sandbox import writeback
from agent.sandbox.transaction import Transaction
txn=Transaction.open(Path(sys.argv[1]),sys.argv[2],owner='local-cli')
move=writeback.sync_move
def interrupted(*args):
    move(*args)
    os._exit(77)
writeback.sync_move=interrupted
writeback.restore_missing(txn,sys.argv[3],lambda *_: True)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(source), txn.id, token],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 77, (proc.stdout, proc.stderr)
    assert txn.status()["state"] == "writeback_unknown"
    assert writeback.reconcile(txn)["state"] == "writeback_not_applied"
    with pytest.raises(ValueError):
        writeback.restore_missing(txn, token, lambda *_: True)
    assert (source / "a.txt").read_text() == "base a.txt"


@pytest.mark.parametrize("field,value", [("original_slot", "other-slot"), ("staged_id", [1, 123]), ("path", "b.txt")])
def test_malformed_recovery_journal_is_never_used_for_restoration(frozen, field, value):
    source, make = frozen
    txn = make({"a.txt": b"updated"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000")
    state = txn.status()
    state["writeback"]["entries"][0][field] = value
    txn.save(state)
    with pytest.raises(ValueError, match="journal"):
        writeback.restore_missing(txn, token, lambda *_: True)
    assert not (source / "a.txt").exists() and (source / "b.txt").read_text() == "base b.txt"
    assert (txn.root / ("writeback-" + token) / "original-000").read_text() == "base a.txt"


def test_crash_between_kernel_rename_and_directory_sync_is_observed(frozen):
    import subprocess, sys

    source, make = frozen
    txn = make({"new.txt": b"output"}, new=["new.txt"])
    token = writeback.plan(txn, ["new.txt"])["approval_digest"]
    script = """
import os,sys
from pathlib import Path
from agent.sandbox import writeback,writeback_fs
from agent.sandbox.transaction import Transaction
txn=Transaction.open(Path(sys.argv[1]),sys.argv[2],owner='local-cli')
rename=writeback_fs.move_exclusive
def interrupted(src,old,dst,new):
    rename(src,old,dst,new)
    if new=='new.txt': os._exit(78)
writeback_fs.move_exclusive=interrupted
writeback.apply(txn,sys.argv[3],lambda *_:True)
"""
    p = subprocess.run(
        [sys.executable, "-c", script, str(source), txn.id, token],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert p.returncode == 78, (p.stdout, p.stderr)
    assert txn.status()["state"] == "writeback_unknown"
    assert writeback.reconcile(txn)["observations"] == {"new.txt": "applied"}
    assert (source / "new.txt").read_bytes() == b"output"


def test_live_docker_interrupted_reservation_and_operator_restore(tmp_path, monkeypatch):
    import sys
    from agent.evals.sandbox_writeback import _operator

    image = "python:3.12-slim"
    require_live_image(image)
    source = tmp_path / "source"
    source.mkdir()
    path = source / "a.txt"
    path.write_bytes(b"original editor bytes")
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "authority"))

    async def freeze():
        txn = await Transaction.start(source, ["a.txt"], owner="local-cli", image=image, allow_writeback=True)
        try:
            assert not (await txn.registry().execute("write_file", {"path": "a.txt", "content": "candidate"}))["error"]
            await txn.review()
        except BaseException:
            await txn.discard()
            raise
        return txn

    txn = asyncio.run(freeze())
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    crash_publish(txn, source, token, "original-000")
    assert not path.exists() and writeback.reconcile(txn)["observations"] == {"a.txt": "reserved"}
    argv = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve().parents[1] / "astra.py"),
        "sandbox",
        "restore-missing",
        txn.id,
        token,
    ]
    rc, _ = _operator(argv, os.environ.copy(), source, False)
    assert rc and not path.exists()
    rc, transcript = _operator(argv, os.environ.copy(), source, True)
    assert rc == 0 and "RESTORE " in transcript and path.read_bytes() == b"original editor bytes"
    assert writeback.reconcile(txn)["state"] == "writeback_not_applied"
    assert asyncio.run(txn.discard())["state"] == "discarded"


@pytest.mark.skipif(os.name != "posix", reason="the operator terminal is a POSIX pseudo-terminal")
@pytest.mark.parametrize("approve, expected_exit", [(True, 0), (False, 3)])
def test_operator_terminal_answers_past_select_descriptor_limit(tmp_path, approve, expected_exit):
    # A long-lived process can hold more than FD_SETSIZE (1024) descriptors, and select() refuses any
    # descriptor numbered past it. The operator terminal must still read its challenge and answer there.
    import resource
    import sys

    from agent.evals.sandbox_writeback import _operator

    floor = 1100
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = floor + 256
    if hard != resource.RLIM_INFINITY and hard < wanted:
        pytest.skip("the descriptor limit cannot reach past FD_SETSIZE")
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    script = (
        "import sys\n"
        "print('To apply exactly these files, type APPLY 0123abcd', flush=True)\n"
        "sys.exit(0 if sys.stdin.readline().strip() == 'APPLY 0123abcd' else 3)\n"
    )
    placeholder = os.open(os.devnull, os.O_RDONLY)
    filled = []
    try:
        # Descriptors are allocated lowest first, so the terminal opened next is numbered past the floor.
        while not filled or filled[-1] < floor:
            filled.append(os.dup(placeholder))
        code, transcript = _operator([sys.executable, "-c", script], {"PATH": os.defpath}, tmp_path, approve)
    finally:
        for descriptor in filled:
            os.close(descriptor)
        os.close(placeholder)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert "type APPLY 0123abcd" in transcript and code == expected_exit


@pytest.mark.parametrize("recomputed_checksum", [False, True])
def test_historical_receipt_corruption_does_not_trigger_reexecution(frozen, recomputed_checksum):
    from agent.sandbox.strict_files import digest

    source, make = frozen
    txn = make({"a.txt": b"approved"})
    token = writeback.plan(txn, ["a.txt"])["approval_digest"]
    writeback.apply(txn, token, lambda *_: True)
    (source / "a.txt").write_text("user save")
    record = txn.status()
    record["writeback"]["receipt"]["observations"] = {"b.txt": "applied"}
    if recomputed_checksum:
        record["writeback"]["receipt_digest"] = digest(record["writeback"]["receipt"])
    txn.save(record)
    with pytest.raises(ValueError, match="journal"):
        writeback.apply(txn, token, lambda *_: True)
    assert (source / "a.txt").read_text() == "user save"


def test_completed_journal_cannot_reopen_an_approval_if_state_is_inconsistent(frozen):
    source, make = frozen
    txn = make({"output.txt": b"approved"}, new=["output.txt"])
    token = writeback.plan(txn, ["output.txt"])["approval_digest"]
    receipt = writeback.apply(txn, token, lambda *_: True)
    (source / "output.txt").unlink()
    record = txn.status()
    record["state"] = "reviewed"
    txn.save(record)
    with pytest.raises(ValueError):
        writeback.apply(txn, token, lambda *_: pytest.fail("an existing journal cannot ask for approval again"))
    with pytest.raises(ValueError, match="journal"):
        writeback.reconcile(txn)
    assert txn.status()["writeback"]["receipt"] == receipt and not (source / "output.txt").exists()
