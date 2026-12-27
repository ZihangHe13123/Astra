"""`astra data`: the person's own data as one zip, and wiping it. Every case runs the real command in a
temporary Astra home and a stand-in installation, never against a real one."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from agent.cli import data_commands
from agent.launcher.installation import discover
from agent.launcher.locking import RuntimeLease
from agent.runtime.external_agents import process_mark
from agent.runtime.instance_lock import InstanceLock
from agent.runtime.peer_link import PeerLink
from agent.runtime.work_items import WorkItems

ROOT = Path(__file__).resolve().parents[1]

# What the person owns; export and wipe take these.
OWNED = {
    "memory/USER.md": "称呼：小林\n", "memory/MEMORY.md": "用中文回答\n",
    "sessions/session_1.json": '{"messages": []}', "sessions/session_1.appshot-media/a.png": "png",
    "sessions/bar/session_2.json": "{}",
    "jobs/preferences.json": '{"quiet_hours": null}', "jobs/runs/r1/session.json": "{}",
    "external-agents/cc_1/001.task": "修测试", "external-agents/cc_1/001.stdout": '{"result": "修好了"}',
    "skills/learned/lab-notes/SKILL.md": "# Lab notes\n", "skills-learning/journal.json": "{}",
}
# What the personal thread wrote in its own folder, its work like a project's: exported, and wiped only when
# chosen too. Keys a conversation left there are never exported.
PERSONAL = {
    "personal/notes/plan.md": "周末计划\n",
    "personal/.env": "ASTRA_MAIL_PASSWORD=personal-secret\n", "personal/notes/.env.local": "TOKEN=personal-token\n",
    "personal/keys/server.pem": "-----BEGIN PRIVATE KEY-----\n",
}
# Copies made from the person's conversations: wiped, not exported.
DERIVED = {
    "gui/history-index/v1.sqlite3": "x", "gui/attachments/a.png": "png", "channels/conversations.json": "{}",
    # From a paired phone: a photo it sent, speech made for it, and what it did.
    "personal/uploads/2026-11-07/101500-abc123-照片.jpg": "jpg",
    "gui/phone-audio/0123456789abcdef0123456789abcdef.wav": "RIFF",
    "gui/phone-audit.jsonl": '{"device": "d1", "method": "upload", "name": "照片.jpg"}\n',
    "personal/.astra/checkpoints/c1/manifest.json": "{}",
}
# Never exported and never wiped: credentials, logins, settings and other apps' state.
KEPT = {
    ".env": "ASTRA_MAIL_PASSWORD=secret\n", "connections/openai.json": '{"api_key": "sk-test"}',
    "auth/codex.json": '{"token": "t"}', "channels/weixin/account.json": '{"token": "t"}',
    "settings.json": "{}", "gui/preferences.json": "{}", "gui/phone-devices.json": "{}", "gui/phone-push-key.json": "{}",
    "skills/creative/bundled/SKILL.md": "# bundled\n", "activity-history.sqlite3": "x",
    "launcher/marker": "x",
}
BROWSER = {"browser-profiles/default/Cookies": "cookie"}
DATABASES = ("memory.db", "sessions.db", "jobs/jobs.sqlite3", "learning.db", "tasks.db", "events.db", "approvals.db",
             "peers.db", "context-vectors-abc.db", "context-index-feedback.db", "browser.db")


def seed(home: Path) -> sqlite3.Connection:
    for name, text in {**OWNED, **PERSONAL, **DERIVED, **KEPT, **BROWSER}.items():
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(text, newline="\n")
    (home / "sessions" / ".writers").mkdir()
    (home / "sessions" / ".writers" / "abc.lock").write_text("")
    (home / "jobs" / "active").write_text("")
    for name in DATABASES:
        # Closed here, not whenever garbage collection gets to it: closing removes the WAL side files.
        with closing(sqlite3.connect(home / name)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE notes (text TEXT)")
            db.execute("INSERT INTO notes VALUES (?)", (f"committed {name}",))
            db.commit()
    # A running backend's last write still sits in the WAL; an export must include it.
    live = sqlite3.connect(home / "memory.db")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("INSERT INTO notes VALUES ('only in the wal')")
    live.commit()
    return live


def install_root(tmp_path: Path) -> Path:
    root = tmp_path / "install"
    (root / "agent").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "agent-lab-local"\nversion = "0"\n')
    return root


def environment(home: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("AGENT_", "ASTRA_"))}
    return {**env, "ASTRA_HOME": str(home), "ASTRA_ENV_FILE": str(home / ".env"),
            "AGENT_SESSION_DIR": str(home / "sessions")}


def data(env: dict, *args: str) -> tuple[int, dict]:
    done = subprocess.run([sys.executable, "-m", "agent.cli.data_commands", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)
    return done.returncode, json.loads(done.stdout.strip().splitlines()[-1])


def present(home: Path) -> set[str]:
    return {path.relative_to(home).as_posix() for path in home.rglob("*") if path.is_file()}


def test_desktop_personal_workspace_migrates_once_and_data_commands_cover_both_locations(tmp_path):
    home = tmp_path / "state"
    seed(home).close()
    env = environment(home)
    code, prepared = data(env, "prepare-personal")
    workspace = Path(prepared["workspace"])
    assert code == 0 and not workspace.is_relative_to(home.resolve())
    note = workspace / "notes" / "plan.md"
    upload = workspace / "uploads" / "2026-11-07" / "101500-abc123-照片.jpg"
    assert note.read_text() == PERSONAL["personal/notes/plan.md"]
    assert upload.read_text() == "jpg"
    assert not (workspace / ".env").exists() and not (workspace / ".astra").exists()
    assert not (workspace / "keys" / "server.pem").exists()
    assert (home / "personal/notes/plan.md").read_text() == note.read_text()
    assert (home / "personal/.env").read_text() == PERSONAL["personal/.env"]
    note.write_text("edited")
    assert data(env, "prepare-personal") == (0, prepared)
    assert note.read_text() == "edited"

    out = tmp_path / "export.zip"
    assert data(env, "export", "--out", str(out))[0] == 0
    with zipfile.ZipFile(out) as archive:
        assert archive.read("astra-export/personal/notes/plan.md") == b"edited"
    root = install_root(tmp_path)
    assert data(env, "wipe", "--confirm", "清除", "--root", str(root), "--personal-files")[0] == 0
    assert not note.exists() and not (home / "personal/notes/plan.md").exists()
    assert not upload.exists() and not (home / "personal/uploads").exists()
    assert (home / ".env").read_text() == KEPT[".env"]
    assert data(env, "prepare-personal") == (0, prepared) and not note.exists()


def test_desktop_personal_workspace_does_not_take_over_an_existing_folder(tmp_path):
    home = tmp_path / "state"
    home.mkdir()
    sibling = tmp_path / "state-workspaces"
    sibling.mkdir()
    existing = sibling / "notes"
    existing.write_text("existing content")
    code, result = data(environment(home), "prepare-personal")
    assert code == 1 and "已被占用" in result["error"]
    assert list(sibling.iterdir()) == [existing] and existing.read_text() == "existing content"


def test_export_holds_the_persons_data_consistently_and_no_credentials(tmp_path):
    home = tmp_path / "home"
    live = seed(home)
    out = tmp_path / "out" / "astra.zip"
    out.parent.mkdir()
    code, result = data(environment(home), "export", "--out", str(out))
    live.close()
    assert code == 0 and result["path"] == str(out.resolve())
    assert not list(out.parent.glob("*.partial"))
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(out) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("astra-export/manifest.json"))
        archive.extract("astra-export/memory/memory.db", tmp_path / "x")
        assert archive.read("astra-export/core-user/USER.md").decode() == "称呼：小林\n"
    expected = {"astra-export/core-user/USER.md", "astra-export/core-memory/MEMORY.md", "astra-export/memory/memory.db",
                "astra-export/recall/sessions.db", "astra-export/learning/learning.db", "astra-export/peers/peers.db",
                "astra-export/sessions/session_1.json", "astra-export/sessions/session_1.appshot-media/a.png",
                "astra-export/sessions/bar/session_2.json", "astra-export/jobs/jobs.sqlite3",
                "astra-export/jobs/preferences.json", "astra-export/jobs/runs/r1/session.json",
                "astra-export/external-agents/cc_1/001.task", "astra-export/external-agents/cc_1/001.stdout",
                "astra-export/skills/lab-notes/SKILL.md", "astra-export/skills-journal/journal.json",
                "astra-export/personal/notes/plan.md", "astra-export/manifest.json"}
    assert names == expected
    with sqlite3.connect(tmp_path / "x" / "astra-export" / "memory" / "memory.db") as copy:
        assert {row[0] for row in copy.execute("SELECT text FROM notes")} == {"committed memory.db", "only in the wal"}
    assert [item["key"] for item in manifest["items"]][:3] == ["core-user", "core-memory", "memory"]
    assert "微信登录" in manifest["not_included"]
    assert not any(secret in out.read_bytes() for secret in (b"sk-test", b"ASTRA_MAIL_PASSWORD", b"cookie",
                                                             b"personal-secret", b"personal-token", b"PRIVATE KEY"))


def test_an_export_holds_the_work_items_with_what_was_asked_and_answered(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    thread, worker = (PeerLink(home / "peers.db", site="mac") for _ in range(2))
    thread.join("personal", "个人对话")
    worker.join("session_w", "查文档", conversation="session_w")
    items = WorkItems(home / "peers.db")
    done = items.save(title="查文档遗漏", goal="列出遗漏", deliverables=["docs/gui.md"])["item_id"]
    task = thread.send("只读检查文档", to="查文档", item_id=done)["task_id"]
    worker.claim_inbox()
    worker.update(task, "completed", "有四处遗漏")
    # Astra is running: a connection is open and the last writes are still in the WAL.
    with closing(sqlite3.connect(home / "peers.db")) as held:
        held.execute("PRAGMA wal_autocheckpoint=0")
        held.execute("SELECT count(*) FROM work_items").fetchone()
        thread.update(task, "accepted", "对过原文")
        items.close(done, "done", "四处都属实")
        running = items.save(title="手册定稿", waiting="你选一版")["item_id"]
        code, result = data(environment(home), "export", "--out", str(tmp_path / "astra.zip"))
    assert code == 0 and "peers" in {item["key"] for item in result["items"]} and not result["skipped"]
    with zipfile.ZipFile(tmp_path / "astra.zip") as archive:
        archive.extract("astra-export/peers/peers.db", tmp_path / "x")
    copy = tmp_path / "x" / "astra-export" / "peers" / "peers.db"
    overview = WorkItems(copy).overview(thread.peer_id)
    assert [(item["item_id"], item["waiting"]) for item in overview["items"]] == [(running, "你选一版")]
    kept = WorkItems(copy).get(done)
    assert (kept["goal"], kept["progress"], kept["deliverables"]) == ("列出遗漏", "四处都属实", ["docs/gui.md"])
    assert [(item["state"], item["review"]) for item in kept["tasks"]] == [("accepted", "对过原文")]
    with closing(sqlite3.connect(copy)) as db:
        assert [body for body, in db.execute("SELECT body FROM peer_messages ORDER BY seq")][:2] == ["只读检查文档", "有四处遗漏"]


@pytest.mark.skipif(os.name == "nt", reason="making links needs extra rights on Windows")
def test_an_export_never_writes_through_a_link_at_its_name(tmp_path):
    home = tmp_path / "home"
    seed(home).close()
    outside = {name: tmp_path / name for name in ("notes.txt", "old.zip")}
    for path in outside.values():
        path.write_text("someone else's file")
    folder = tmp_path / "out"
    folder.mkdir()
    # A link where the half-written archive used to go, and one at the chosen name itself.
    (folder / "astra.zip.partial").symlink_to(outside["notes.txt"])
    (folder / "linked.zip").symlink_to(outside["old.zip"])
    for name in ("astra.zip", "linked.zip"):
        code, result = data(environment(home), "export", "--out", str(folder / name))
        assert code == 0, result
        assert not (folder / name).is_symlink() and zipfile.is_zipfile(folder / name)
    assert all(path.read_text() == "someone else's file" for path in outside.values())
    assert sorted(path.name for path in folder.iterdir()) == ["astra.zip", "astra.zip.partial", "linked.zip"]


def test_plan_names_what_each_choice_takes(tmp_path):
    home = tmp_path / "home"
    seed(home).close()
    code, result = data(environment(home), "plan")
    by_key = {item["key"]: item for item in result["items"]}
    assert code == 0 and result["confirmation"] == "清除"
    assert by_key["memory"]["export"] and by_key["memory"]["present"] and by_key["memory"]["bytes"] > 0
    assert by_key["peers"]["export"] and not by_key["tasks"]["export"] and by_key["browser-profiles"]["browser"]
    assert by_key["vectors:context-vectors-abc.db"]["present"]
    # The phone's uploads and the edit snapshots sit inside the personal folder but are counted once, as themselves.
    own = sum(len(text.encode()) for text in PERSONAL.values())
    assert by_key["personal"]["export"] and by_key["personal"]["personal"] and by_key["personal"]["bytes"] == own
    assert not by_key["phone-uploads"]["personal"] and "个人对话写的文件（选了一起清除才删）" in result["kept"]
    assert by_key["phone-uploads"]["present"] and not by_key["phone-uploads"]["export"]
    assert by_key["phone-audit"]["present"] and by_key["phone-audio"]["present"]
    listed = {Path(item["path"]).resolve() for item in result["items"]}
    assert not {(home / name).resolve() for name in KEPT} & listed


@pytest.mark.parametrize("relative", ["approvals.db", "sessions/custom.sqlite"])
def test_approval_owner_leases_are_listed_for_wipe_only(tmp_path, relative):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    db = home / relative
    owners = db.with_name(f".{db.name}.owners")
    owners.mkdir()
    (owners / "old.lock").write_text("retired lease")
    (owners / "owner-marker").write_text("local owner metadata")
    env = {**environment(home), "ASTRA_APPROVAL_DB": str(db)}
    code, plan = data(env, "plan")
    item, = [item for item in plan["items"] if item["key"] == "approval-owners"]
    assert code == 0 and item["path"] == str(owners) and item["present"] and not item["export"]
    archive = tmp_path / "export.zip"
    assert data(env, "export", "--out", str(archive))[0] == 0
    with zipfile.ZipFile(archive) as zipped:
        assert not any(owners.name in name or "owner-marker" in name for name in zipped.namelist())
    assert data(env, "wipe", "--root", str(root), "--confirm", "清除")[0] == 0
    assert not owners.exists()


@pytest.mark.skipif(os.name == "nt", reason="creating file symlinks requires additional privileges")
def test_wipe_leaves_lease_directories_alone_for_a_linked_approval_db(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    remote = tmp_path / "elsewhere"
    remote.mkdir()
    (remote / "actual.db").touch()
    alias = home / "alias.db"
    alias.symlink_to(remote / "actual.db")
    markers = []
    for parent in (home, remote):
        lease = parent / ".alias.db.owners"
        lease.mkdir()
        marker = lease / "owner.lock"
        marker.write_text("unverified owner")
        markers.append(marker)
    code, reply = data({**environment(home), "ASTRA_APPROVAL_DB": str(alias)},
                       "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and "approval-owners" in {item["key"] for item in reply["failed"]}
    assert all(marker.is_file() for marker in markers)


def test_wipe_needs_the_word_and_takes_the_data_and_its_copies_but_not_logins(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = environment(home)
    before = present(home)
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清楚")
    assert code == 1 and "清除" in result["error"] and present(home) == before
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0 and not result["failed"]
    left = present(home)
    assert set(KEPT) | set(BROWSER) | set(PERSONAL) | {"browser.db"} <= left
    assert not (set(OWNED) | set(DERIVED)) & left
    assert "个人对话写的文件（选了一起清除才删）" in result["kept"]
    assert not {name for name in left if name.endswith(("-wal", "-shm"))} - {"browser.db-wal", "browser.db-shm"}
    assert {item["key"] for item in result["removed"]} >= {"memory", "sessions", "recall", "jobs", "skills", "tasks", "peers",
                                                           "vectors:context-vectors-abc.db", "history-cache"}
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除", "--browser-data")
    assert code == 0 and not set(BROWSER) & present(home) and not (home / "browser.db").exists()
    assert set(KEPT) | set(PERSONAL) <= present(home)
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除", "--personal-files")
    # The work files go; keys left among them stay, and the answer says so.
    keys = {"personal/.env", "personal/notes/.env.local", "personal/keys/server.pem"}
    assert code == 0 and set(PERSONAL) & present(home) == keys
    assert [item["key"] for item in result["removed"]] == ["personal"]
    assert "个人对话写的文件（选了一起清除才删）" not in result["kept"]
    assert any(".env" in entry and "个人对话文件夹里的也保留" in entry for entry in result["kept"])
    assert set(KEPT) <= present(home)


def test_wipe_waits_for_every_other_astra_to_close(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = environment(home)
    before = present(home)
    with RuntimeLease(discover(root), "backend"):
        code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除", "--desktop")
    assert code == 1 and "backend" in result["error"] and present(home) == before
    # The desktop's own lease may stay: it closed its sessions and background host before asking.
    with RuntimeLease(discover(root), "desktop"):
        assert data(env, "wipe", "--root", str(root), "--confirm", "清除")[0] == 1
        code, _ = data(env, "wipe", "--root", str(root), "--confirm", "清除", "--desktop")
    assert code == 0 and not (home / "memory.db").exists()


def test_wipe_waits_for_an_outside_agent_and_its_worker(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = environment(home)
    (home / "peers.db").unlink()
    link = PeerLink(home / "peers.db", site="mac")
    link.agent = "cc"
    link.join("cc_1", "cc")

    def wipe():
        return data(env, "wipe", "--root", str(root), "--confirm", "清除", "--desktop")

    worker = InstanceLock(home / "external-agents" / "0a1b.lock")
    worker.acquire()
    code, result = wipe()
    worker.release()
    assert code == 1 and "外部 agent 还在干活" in result["error"]
    if os.name == "nt":
        return  # Outside agents are refused there, so no agent's process is ever noted.
    # Its worker was killed and the agent goes on: this test's own process stands in for it.
    link.save_agent(process=process_mark(os.getpid()))
    code, result = wipe()
    assert code == 1 and "外部 agent 还在干活" in result["error"]
    assert (home / "external-agents/cc_1/001.task").exists() and link.agents()
    link.save_agent(process=f"{os.getpid()} another:1")  # the pid is another program's by now
    code, result = wipe()
    assert code == 0 and "external-agents" in {item["key"] for item in result["removed"]}
    assert not (home / "external-agents").exists() and not (home / "peers.db").exists()


def test_a_source_checkout_keeps_what_git_tracks(tmp_path):
    root = install_root(tmp_path)
    home = root / ".astra"
    seed(home).close()
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    (home / "skills" / "learned" / "shared-skill").mkdir(parents=True)
    (home / "skills" / "learned" / "shared-skill" / "SKILL.md").write_text("# shared\n")
    subprocess.run([*git, "add", ".astra/skills/learned/shared-skill/SKILL.md"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "skill"], check=True)
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0 and not result["failed"]
    assert (home / "skills" / "learned" / "shared-skill" / "SKILL.md").exists()
    assert not (home / "skills" / "learned" / "lab-notes").exists()


@pytest.mark.skipif(os.name == "nt", reason="making links needs extra rights on Windows")
def test_a_link_in_the_astra_folder_is_never_followed_by_export_or_wipe(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = environment(home)
    # The personal folder and the pasted images lead elsewhere: a parent folder and an item that are links.
    elsewhere, pictures = tmp_path / "elsewhere", tmp_path / "pictures"
    shutil.move(home / "personal", elsewhere)
    (home / "personal").symlink_to(elsewhere, target_is_directory=True)
    shutil.move(home / "gui" / "attachments", pictures)
    (home / "gui" / "attachments").symlink_to(pictures, target_is_directory=True)
    kept = present(elsewhere) | {f"pictures/{name}" for name in present(pictures)}

    code, result = data(env, "plan")
    by_key = {item["key"]: item for item in result["items"]}
    assert "is a link" in by_key["phone-uploads"]["refused"] and not by_key["phone-uploads"]["present"]
    out = tmp_path / "astra.zip"
    code, result = data(env, "export", "--out", str(out))
    assert code == 0 and [item["key"] for item in result["skipped"]] == ["personal"]
    with zipfile.ZipFile(out) as archive:
        assert not [name for name in archive.namelist() if name.startswith("astra-export/personal/")]

    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    failed = {item["key"]: item["error"] for item in result["failed"]}
    assert code == 1 and {"phone-uploads", "personal-copies", "attachments"} <= set(failed)
    assert all("is a link" in error for error in failed.values())
    assert present(elsewhere) | {f"pictures/{name}" for name in present(pictures)} == kept
    assert (home / "personal").is_symlink() and (home / "gui" / "attachments").is_symlink()
    # Everything not behind a link went as usual.
    assert not (home / "memory.db").exists() and not (home / "sessions").exists()


def test_a_link_deep_inside_a_folder_is_left_out_of_every_walk(tmp_path, monkeypatch):
    """On Windows os.walk enters a directory junction like any folder; here a real folder plays one."""
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    for name in [name for name in os.environ if name.startswith(("AGENT_", "ASTRA_"))]:
        monkeypatch.delenv(name)
    # Every path set for this run, the recall index too (its default is fixed when the runtime is first imported).
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SESSION_DIR", str(home / "sessions"))
    monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(home / "sessions.db"))
    linked = home / "personal" / "notes" / "linked"
    linked.mkdir()
    (linked / "elsewhere.md").write_text("someone else's file")
    real = data_commands._is_link
    monkeypatch.setattr(data_commands, "_is_link", lambda path: Path(path) == linked or real(path))

    plan = data_commands.plan()
    assert all(item["path"].startswith(str(home)) for item in plan["items"])
    by_key = {item["key"]: item for item in plan["items"]}
    assert by_key["personal"]["bytes"] == sum(len(text.encode()) for text in PERSONAL.values())
    exported = data_commands.export(tmp_path / "astra.zip")
    with zipfile.ZipFile(tmp_path / "astra.zip") as archive:
        assert "astra-export/personal/notes/plan.md" in archive.namelist()
        assert not [name for name in archive.namelist() if "elsewhere.md" in name]
    assert [item["key"] for item in exported["skipped"]] == ["personal"] and "is a link" in exported["skipped"][0]["error"]

    result = data_commands.wipe("清除", personal_files=True, root=root)
    failed = {item["key"]: item["error"] for item in result["failed"]}
    assert set(failed) == {"personal"} and f"{linked} is a link" in failed["personal"]
    assert (linked / "elsewhere.md").read_text() == "someone else's file"
    assert not (home / "personal" / "notes" / "plan.md").exists() and not (home / "memory.db").exists()


def junction(link: Path, target: Path) -> None:
    """A directory junction: Windows makes one without extra rights, and Python 3.11 does not call it a link."""
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def is_junction(path: Path) -> bool:
    if sys.platform != "win32":
        return False
    import stat
    return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT


@pytest.mark.skipif(os.name != "nt", reason="directory junctions exist only on Windows")
def test_a_junction_in_the_astra_folder_is_never_followed_by_export_or_wipe(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = environment(home)
    # The personal folder and the pasted images lead elsewhere through junctions, a parent folder and an item.
    elsewhere, pictures = tmp_path / "elsewhere", tmp_path / "pictures"
    shutil.move(home / "personal", elsewhere)
    junction(home / "personal", elsewhere)
    shutil.move(home / "gui" / "attachments", pictures)
    junction(home / "gui" / "attachments", pictures)
    assert is_junction(home / "personal") and not (home / "personal").is_symlink()
    kept = present(elsewhere) | {f"pictures/{name}" for name in present(pictures)}

    code, result = data(env, "plan")
    by_key = {item["key"]: item for item in result["items"]}
    assert "is a link" in by_key["phone-uploads"]["refused"] and not by_key["phone-uploads"]["present"]
    out = tmp_path / "astra.zip"
    code, result = data(env, "export", "--out", str(out))
    assert code == 0 and [item["key"] for item in result["skipped"]] == ["personal"]
    with zipfile.ZipFile(out) as archive:
        assert not [name for name in archive.namelist() if name.startswith("astra-export/personal/")]

    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除", "--personal-files")
    failed = {item["key"]: item["error"] for item in result["failed"]}
    assert code == 1 and {"personal", "phone-uploads", "personal-copies", "attachments"} <= set(failed)
    assert all("is a link" in error for error in failed.values())
    assert present(elsewhere) | {f"pictures/{name}" for name in present(pictures)} == kept
    assert is_junction(home / "personal") and is_junction(home / "gui" / "attachments")
    # Everything not behind a junction went as usual.
    assert not (home / "memory.db").exists() and not (home / "sessions").exists()


@pytest.mark.skipif(os.name != "nt", reason="directory junctions exist only on Windows")
def test_a_junction_deep_inside_an_ordinary_folder_is_never_entered(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = environment(home)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "theirs.md").write_text("someone else's file")
    # personal and personal/notes are ordinary folders; only personal/notes/linked is a junction.
    junction(home / "personal" / "notes" / "linked", elsewhere)
    assert is_junction(home / "personal" / "notes" / "linked") and not is_junction(home / "personal")

    out = tmp_path / "astra.zip"
    code, result = data(env, "export", "--out", str(out))
    assert code == 0 and [item["key"] for item in result["skipped"]] == ["personal"]
    with zipfile.ZipFile(out) as archive:
        assert "astra-export/personal/notes/plan.md" in archive.namelist()
        assert not [name for name in archive.namelist() if "theirs.md" in name]
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除", "--personal-files")
    failed = {item["key"]: item["error"] for item in result["failed"]}
    assert code == 1 and set(failed) == {"personal"} and "is a link" in failed["personal"]
    assert (elsewhere / "theirs.md").read_text() == "someone else's file"
    assert is_junction(home / "personal" / "notes" / "linked")
    assert not (home / "personal" / "notes" / "plan.md").exists() and not (home / "memory.db").exists()


@pytest.mark.skipif(os.name == "nt", reason="making links needs extra rights on Windows")
def test_a_path_configured_elsewhere_is_checked_from_the_top(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    real = tmp_path / "real"
    real.mkdir()
    shutil.move(home / "sessions", real / "sessions")
    (tmp_path / "linkdir").symlink_to(real, target_is_directory=True)
    before = present(real)
    # The conversations are configured outside the state folder, below a folder that is a link.
    env = {**environment(home), "AGENT_SESSION_DIR": str(tmp_path / "linkdir" / "sessions")}
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    failed = {item["key"]: item["error"] for item in result["failed"]}
    assert code == 1 and f"{tmp_path / 'linkdir'} is a link" in failed["sessions"]
    assert present(real) == before
    # The system's own links on the way do not count: macOS reaches its temporary folders through /var.
    through_var = Path(str(real).replace("/private/var/", "/var/", 1))
    if through_var != real and Path("/var").is_symlink():
        env["AGENT_SESSION_DIR"] = str(through_var / "sessions")
        code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
        assert code == 0 and not result["failed"] and not (real / "sessions").exists()


def test_a_misconfigured_path_never_takes_the_installation_with_it(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    seed(home).close()
    env = {**environment(home), "AGENT_SESSION_DIR": str(root)}
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and [item["key"] for item in result["failed"]] == ["sessions"]
    assert (root / "pyproject.toml").exists() and not (home / "memory.db").exists()


def test_the_astra_command_runs_the_same_data_commands(tmp_path):
    home = tmp_path / "home"
    seed(home).close()
    done = subprocess.run([sys.executable, str(ROOT / "astra.py"), "data", "plan"], cwd=tmp_path, env=environment(home),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1])["confirmation"] == "清除"
    helped = subprocess.run([sys.executable, str(ROOT / "astra.py"), "data", "--help"], cwd=tmp_path,
                            env=environment(home), capture_output=True, text=True, timeout=120)
    assert helped.returncode == 0 and "wipe" in helped.stdout


def test_versioned_mailbox_at_an_explicit_path_is_exported_and_wiped(tmp_path):
    from agent.runtime.peer_deliveries import Attempt

    home, root = tmp_path / "home", install_root(tmp_path)
    home.mkdir()
    path = tmp_path / "mail" / "test.sqlite3"
    env = dict(environment(home), ASTRA_PEER_DB=str(path))
    personal = home / "sessions/personal.json"
    m, w = PeerLink(path), PeerLink(path)
    m.join("personal", "Lyra", path=personal)
    w.join("worker", "other")
    task = m.send("draft", to=w.peer_id)["task_id"]
    w.claim_inbox()
    run = Attempt(w.begin_attempt(task, "test-run", "new"), 4.0, 0.2, ())
    w.update(task, "completed", "first", attempt=run)
    version = m.claim_inbox()[0]["version"]
    m.update(task, "accepted", "read it", version=version)
    m.leave()
    w.leave()
    code, result = data(env, "export", "--out", str(tmp_path / "all.zip"))
    assert code == 0, result
    with zipfile.ZipFile(tmp_path / "all.zip") as archive:
        [mail] = [p for p in archive.namelist() if "/peers/" in p]
        archive.extract(mail, tmp_path / "unpacked")
    with closing(sqlite3.connect(tmp_path / "unpacked" / mail)) as db:
        assert db.execute("SELECT m.body, a.cost, d.reason FROM peer_deliveries v JOIN peer_messages m "
                          "ON m.message_id=v.delivery_id JOIN peer_attempts a ON a.delivery_id=v.delivery_id "
                          "JOIN peer_decisions d ON d.delivery_id=v.delivery_id WHERE v.task_id=?", (task,)).fetchone() == (
                              "first", 0.2, "read it")
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0 and not result["failed"] and not list(path.parent.glob("test.sqlite3*"))


def test_env_selects_the_same_external_files_for_planning_export_and_wipe(tmp_path):
    home, root = tmp_path / "state", install_root(tmp_path)
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    paths = {"AGENT_MEMORY_PATH": outside / "facts.db", "ASTRA_SESSION_RECALL_DB": outside / "search.db",
             "AGENT_LEARNING_PATH": outside / "learn.db", "AGENT_TASK_DB": outside / "tasks.db"}
    for path in paths.values():
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE example(value)")
            db.execute("INSERT INTO example VALUES ('fixture')")
            db.commit()
    env = environment(home)
    (home / ".env").write_text("".join(f"{key}={path}\n" for key, path in paths.items()) +
                               "ASTRA_EVENT_DB=.astra/custom_events.db\n", encoding="utf-8")
    (home / "custom_events.db").touch()
    (home / "memory.db").write_bytes(b"unrelated default")
    code, result = data(env, "plan")
    assert code == 0
    listed = {Path(it["path"]) for it in result["items"] if it["present"]}
    assert set(paths.values()) | {home / "custom_events.db"} <= listed
    code, result = data(env, "export", "--out", str(tmp_path / "all.zip"))
    assert code == 0, result
    with zipfile.ZipFile(tmp_path / "all.zip") as archive:
        assert {"facts.db", "search.db", "learn.db"} <= {Path(p).name for p in archive.namelist()}
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0 and not result["failed"]
    assert not any(outside.iterdir()) and not (home / "custom_events.db").exists()
    assert (home / "memory.db").read_bytes() == b"unrelated default"
    assert (home / ".env").exists()


def _handoffs(project: Path, session="chat"):
    """A pre-ownership-record snapshot, as written by the older exit hook."""
    from agent.runtime.session_handoff import generate_handoff

    folder = project / ".astra" / "handoffs"
    folder.mkdir(parents=True, exist_ok=True)
    text = generate_handoff(session_id=session, task_store=None, extra_notes="unique-handoff-record")
    generated = folder / f"{session}_20261226-130001.md"
    generated.write_text(text, encoding="utf-8")
    (folder / "latest.md").write_text(text, encoding="utf-8")
    (folder / "my-notes.md").write_text("mine")
    (folder.parent / "skills").mkdir(exist_ok=True)
    (folder.parent / "skills" / "personal.md").write_text("mine")
    return generated, folder / "latest.md"


def test_plan_and_wipe_identify_recovery_files_remaining_in_shared_projects(tmp_path):
    home, root, project = tmp_path / "state", install_root(tmp_path), tmp_path / "shared"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/chat.header.json").write_text(json.dumps({"workspace": str(project)}))
    recovery = ["tool-results", "checkpoints", "turn-changes", "processes", "process-output",
                "file-transactions", "delegate-worktrees"]
    for name in [*recovery, "skills"]:
        folder = project / ".astra" / name
        folder.mkdir(parents=True)
        (folder / "example").write_text("from another installation")
    for args in (["plan"], ["wipe", "--root", str(root), "--confirm", "清除"]):
        code, result = data(environment(home), *args)
        assert code == 0
        retained = " ".join(result["kept"])
        for name in recovery:
            assert str(project / ".astra" / name) in retained
        assert str(project / ".astra/skills") not in retained
        assert "from another installation" not in retained
    assert not (home / "sessions/chat.header.json").exists()
    for name in [*recovery, "skills"]:
        assert (project / ".astra" / name / "example").read_text() == "from another installation"


@pytest.mark.skipif(os.name == "nt", reason="creating links needs separate rights on Windows")
@pytest.mark.parametrize("refusal", ["linked", "invalid-receipt"])
def test_a_refused_handoff_does_not_hide_shared_recovery_beside_it(tmp_path, refusal):
    home, root, project = tmp_path / "home", install_root(tmp_path), tmp_path / "shared"
    home.mkdir()
    recovery = project / ".astra/tool-results"
    recovery.mkdir(parents=True)
    (recovery / "output").write_text("keep this")
    if refusal == "linked":
        generated, latest = _handoffs(tmp_path / "other")
        refused = project / ".astra/handoffs"
        refused.symlink_to(generated.parent, target_is_directory=True)
    else:
        generated, latest = _handoffs(project)
        refused = home / "handoff-receipts" / ("0" * 64 + ".json")
        refused.parent.mkdir()
        refused.write_text("incomplete")
    env = dict(environment(home), SANDBOX_WORKDIR=str(project))
    for args in (["plan"], ["wipe", "--root", str(root), "--confirm", "清除"]):
        code, result = data(env, *args)
        assert str(recovery) in " ".join(result["kept"])
        if args[0] == "plan":
            assert code == 0 and any(str(refused) in row.get("refused", "") for row in result["items"])
        else:
            assert code == 1 and any(str(refused) in row["error"] for row in result["failed"])
    assert (recovery / "output").read_text() == "keep this"
    assert generated.exists() and latest.exists()


def test_personal_recovery_is_not_reported_as_retained_through_a_case_alias(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    recovery = home / "personal/.astra/tool-results"
    recovery.mkdir(parents=True)
    (recovery / "output").write_text("personal copy")
    alias = home / "Personal"
    if not alias.exists() or not alias.samefile(home / "personal"):
        pytest.skip("these project names are distinct on this volume")
    env = dict(environment(home), SANDBOX_WORKDIR=str(alias))
    for args in (["plan"], ["wipe", "--root", str(root), "--confirm", "清除"]):
        code, result = data(env, *args)
        assert code == 0 and "tool-results" not in " ".join(result["kept"])
    assert not (recovery / "output").exists()


def test_wipe_finds_project_copies_before_discarding_session_and_archive_indexes(tmp_path):
    home, root = tmp_path / "state", install_root(tmp_path)
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    projects = [tmp_path / name for name in ("archived", "open", "guided", "from-env", "unrelated")]
    archives = [_handoffs(project) for project in projects]
    with closing(sqlite3.connect(home / "sessions.db")) as db:
        db.execute("CREATE TABLE sessions (source_session_key, workspace_root)")
        db.execute("INSERT INTO sessions VALUES ('chat', ?)", (str(projects[0]),))
        db.commit()
    (sessions / "chat.header.json").write_text(json.dumps({"workspace": str(projects[1])}))
    (sessions / "prior.header.json").write_text(json.dumps({"guidance_snapshot": {
        "scope": {"workdir": str(projects[2])}}}))
    env = dict(environment(home), SANDBOX_WORKDIR=str(projects[3]))
    code, result = data(env, "plan")
    assert code == 0
    listed = {Path(it["path"]) for it in result["items"] if it["present"] and not it["export"]}
    assert all(any(p in listed for p in (path, path.parent)) for path, _ in archives[:-1])
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0, result
    for path, latest in archives[:-1]:
        assert not path.exists() and not latest.exists()
        assert (path.parent / "my-notes.md").read_text() == "mine"
        assert (path.parent.parent / "skills/personal.md").read_text() == "mine"
        assert not any(b"unique-handoff-record" in f.read_bytes() for f in path.parent.rglob("*") if f.is_file())
    assert all(path.exists() for path in archives[-1])


@pytest.mark.skipif(os.name == "nt", reason="creating links needs separate rights on Windows")
def test_wipe_reports_linked_project_copies_without_following_them(tmp_path):
    home, root = tmp_path / "state", install_root(tmp_path)
    home.mkdir()
    project, destination = tmp_path / "project", tmp_path / "destination"
    project.mkdir()
    left = _handoffs(destination)
    (project / ".astra").symlink_to(destination / ".astra", target_is_directory=True)
    env = dict(environment(home), SANDBOX_WORKDIR=str(project))
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(str(project / ".astra") in row["error"] for row in result["failed"])
    assert all(path.exists() for path in left)


def test_wipe_reports_tracked_copies_in_a_recorded_project_without_removing_them(tmp_path):
    home, root = tmp_path / "state", install_root(tmp_path)
    home.mkdir()
    project = tmp_path / "project"
    generated, latest = _handoffs(project)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "-C", str(project), "add", "-f", "--", str(generated)], check=True)
    env = dict(environment(home), SANDBOX_WORKDIR=str(project))
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and result["failed"]
    assert generated.exists() and not latest.exists()


def test_env_pointing_a_database_at_a_folder_never_selects_the_folder_for_removal(tmp_path):
    home, root, docs = tmp_path / "home", install_root(tmp_path), tmp_path / "docs"
    docs.mkdir()
    home.mkdir()
    (home / ".env").write_text(f"AGENT_TASK_DB={docs}\n")
    (docs / "irreplaceable.txt").write_text("mine")
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(it["key"] == "tasks" for it in result["failed"])
    assert (docs / "irreplaceable.txt").read_text() == "mine"


def test_previous_prepared_handoffs_are_wiped_without_removing_unrelated_dated_files(tmp_path):
    home, root, project = tmp_path / "home", install_root(tmp_path), tmp_path / "project"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions" / "chat.header.json").write_text(json.dumps({"workspace": str(project)}))
    folder = project / ".astra" / "handoffs"
    auto, latest = _handoffs(project)
    prepared = folder / "chat-prepared_20261226-125959.md"
    prepared.write_text("A private draft")
    latest.write_text("a handmade note", encoding="utf-8")
    other = folder / "notes-prepared_20261226-130000.md"
    other.write_text("handwritten")
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(other.name in item["error"] for item in result["failed"]), result
    assert not prepared.exists() and not auto.exists()
    assert latest.read_text() == "a handmade note" and other.read_text() == "handwritten"


@pytest.mark.parametrize("change", ["renamed", "deleted"])
def test_prepared_handoff_outlives_the_session_inventory_only_until_wipe(tmp_path, monkeypatch, change):
    from agent.cli import sessions
    from agent.runtime.session_handoff import save_handoff
    from agent.runtime.session_store import SessionStore

    home, root, project = tmp_path / "state", install_root(tmp_path), tmp_path / "project"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setattr(sessions, "SESSION_DIR", home / "sessions")
    project.mkdir()
    monkeypatch.chdir(project)
    SessionStore(sessions.session_path("old")).save({
        "messages": [{"role": "user", "content": "test"}], "workspace": str(project)})
    draft = save_handoff("secret-draft-content", session_id="old-prepared").absolute()
    if change == "renamed":
        sessions.rename_session("old", "new")
    else:
        sessions.delete_session("old")
    final = save_handoff("secret-final-content", session_id="new")
    latest = draft.parent / "latest.md"
    assert draft.read_text() != latest.read_text()
    for f in home.rglob("*"):
        if f.is_file():
            assert b"secret-draft-content" not in f.read_bytes() and b"secret-final-content" not in f.read_bytes()
    env = environment(home)
    code, plan = data(env, "plan")
    assert code == 0 and any(Path(row["path"]) in (draft, draft.parent) and row["present"]
                             and not row["export"] for row in plan["items"])
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0 and not result["failed"]
    assert not any(p.exists() for p in (draft, final, latest))
    assert all(os.fsencode(project) not in f.read_bytes() for f in home.rglob("*") if f.is_file())


def test_legacy_conversation_with_only_a_json_workspace_still_owns_handoffs(tmp_path):
    home, root, project = tmp_path / "home", install_root(tmp_path), tmp_path / "project"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/old.json").write_text(json.dumps({"messages": [], "workspace": str(project)}))
    auto, latest = _handoffs(project, "old")
    draft = auto.parent / "old-prepared_20261226-125959.md"
    draft.write_text("earlier draft")
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0, result
    assert not any(p.exists() for p in (auto, latest, draft))
    assert (auto.parent / "my-notes.md").read_text() == "mine"


@pytest.mark.parametrize("change", ["edited", "replaced", "tracked", "link"])
def test_changed_handoff_is_kept_and_reported_again_until_resolved(tmp_path, monkeypatch, change):
    from agent.runtime.session_handoff import generate_handoff, save_handoff

    home, root, project = tmp_path / "home", install_root(tmp_path), tmp_path / "project"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/chat.header.json").write_text(json.dumps({"workspace": str(project)}))
    doc = save_handoff(generate_handoff(session_id="chat", task_store=None),
                       session_id="chat", base_dir=project / ".astra/handoffs")
    latest = doc.parent / "latest.md"
    if change == "edited":
        doc.write_bytes(doc.read_bytes() + b"handwritten addition")
    elif change == "replaced":
        replacement = project / "replacement.md"
        replacement.write_bytes(doc.read_bytes())
        os.replace(replacement, doc)
    elif change == "link":
        if os.name == "nt":
            pytest.skip("creating links requires separate rights on Windows")
        doc.rename(project / "my.md")
        doc.symlink_to(project / "my.md")
    else:
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        subprocess.run(["git", "-C", str(project), "add", "-f", "--", str(doc)], check=True)
    expected = doc.read_bytes()

    def wipe():
        return data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")

    for _ in range(2):
        code, result = wipe()
        assert code == 1 and any(doc.name in item["error"] for item in result["failed"]), result
        assert doc.read_bytes() == expected and not latest.exists()
    if change == "tracked":
        subprocess.run(["git", "-C", str(project), "rm", "--cached", "--", str(doc)], check=True)
    else:
        doc.unlink()
    assert wipe()[0] == 0 and not doc.exists()
    if change == "link":
        assert (project / "my.md").read_bytes() == expected


def test_shared_workspace_wipe_does_not_take_another_installations_handoff(tmp_path, monkeypatch):
    from agent.runtime.session_handoff import generate_handoff, save_handoff

    home, root, project = tmp_path / "home", install_root(tmp_path), tmp_path / "project"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/chat.header.json").write_text(json.dumps({"workspace": str(project)}))
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "other"))
    text = generate_handoff(session_id="chat", task_store=None)
    doc = save_handoff(text, session_id="chat", base_dir=project / ".astra/handoffs")
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and result["failed"]
    assert doc.read_text() == (doc.parent / "latest.md").read_text() == text


@pytest.mark.parametrize("tracked", ["dated", "latest"])
def test_tracked_project_handoff_stays_tracked_under_another_directory_spelling(tmp_path, monkeypatch, tracked):
    from agent.runtime.session_handoff import save_handoff

    home, root, repo = tmp_path / "home", install_root(tmp_path), tmp_path / "repo"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    project, alternate = repo / "CaseProject", repo / "caseproject"
    project.mkdir(parents=True)
    if not alternate.exists():
        alternate.mkdir()
    alias = project.samefile(alternate)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    doc = save_handoff("generated", session_id="chat", base_dir=alternate / ".astra/handoffs")
    latest = doc.parent / "latest.md"
    keep = project / ".astra/handoffs" / (doc.name if tracked == "dated" else latest.name)
    if not alias:
        keep.parent.mkdir(parents=True)
        keep.write_text("separate project")
    before = keep.read_bytes()
    git = ["git", "-C", str(repo), "--literal-pathspecs"]
    subprocess.run([*git, "add", "-f", "--", keep.relative_to(repo).as_posix()], check=True)
    listing = subprocess.check_output([*git, "ls-files", "-z"])
    assert listing == os.fsencode(keep.relative_to(repo).as_posix()) + b"\0"
    code, plan = data(environment(home), "plan")
    assert code == 0
    rows = [row for row in plan["items"] if row["key"].startswith("handoffs:")]
    assert len(rows) == 1 and rows[0]["bytes"] == len("generated") * (1 if alias else 2)
    assert (keep.name in rows[0].get("refused", "")) == alias
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == int(alias) and bool(result["failed"]) == alias
    assert keep.read_bytes() == before
    assert subprocess.check_output([*git, "ls-files", "-z"]) == listing
    assert doc.exists() == (alias and tracked == "dated")
    assert latest.exists() == (alias and tracked == "latest")


@pytest.mark.parametrize("nested", [".astra", ".astra/handoffs"])
def test_tracked_handoff_is_protected_in_a_nested_checkout(tmp_path, monkeypatch, nested):
    from agent.runtime.session_handoff import save_handoff

    home, root, project = tmp_path / "home", install_root(tmp_path), tmp_path / "project"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    doc = save_handoff("original", session_id="chat", base_dir=project / ".astra/handoffs")
    latest = doc.parent / "latest.md"
    repo = project / nested
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-f", "--", str(doc)], check=True)
    code, plan = data(environment(home), "plan")
    assert code == 0 and any(doc.name in row.get("refused", "") for row in plan["items"])
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(doc.name in row["error"] for row in result["failed"])
    assert doc.read_text() == "original" and not latest.exists()


@pytest.mark.parametrize("second", ["session", "publish", "edited"])
def test_case_variants_share_one_inventory_only_for_the_same_project(tmp_path, monkeypatch, second):
    from agent.runtime.session_handoff import save_handoff

    home, root = tmp_path / "home", install_root(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(home))
    project, alternate = tmp_path / "CaseProject", tmp_path / "caseproject"
    project.mkdir()
    if not alternate.exists():
        alternate.mkdir()
    alias = project.samefile(alternate)
    first = save_handoff("first", session_id="chat", base_dir=alternate / ".astra/handoffs")
    note = first.parent / "my-note.md"
    note.write_text("keep handwritten")
    (home / "sessions").mkdir()
    (home / "sessions/chat.header.json").write_text(json.dumps({"workspace": str(project)}))
    other = project / ".astra/handoffs"
    if second == "session" and not alias:
        other.mkdir(parents=True)
        (other / "latest.md").write_text("handwritten elsewhere")
    elif second != "session":
        save_handoff("second", session_id="chat", base_dir=other)
    edited = second == "edited"
    if edited:
        (other / "latest.md").write_text("hand edited")
    code, plan = data(environment(home), "plan")
    assert code == 0
    rows = [r for r in plan["items"] if r["key"].startswith("handoffs:")]
    assert len(rows) == (1 if alias else 2)
    refused = edited or not alias and second == "session"
    assert any(row.get("refused") for row in rows) == refused
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == int(refused) and bool(result["failed"]) == refused
    assert not first.exists() and note.read_text() == "keep handwritten"
    if refused:
        assert (other / "latest.md").read_text() == ("hand edited" if edited else "handwritten elsewhere")
    else:
        assert not any((home / "handoff-receipts").glob("*.json"))
    for folder in (other, first.parent):
        expected = {note} if note.parent.samefile(folder) else set()
        if refused and other.samefile(folder):
            expected.add(folder / "latest.md")
        assert {p.name for p in folder.glob("*.md")} == {p.name for p in expected}


@pytest.mark.parametrize("personal", [False, True])
@pytest.mark.parametrize("variant", [False, True])
def test_refused_latest_is_not_removed_through_its_parent_workspace(tmp_path, monkeypatch, personal, variant):
    from agent.runtime.session_handoff import save_handoff

    home, root = tmp_path / "home", install_root(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(home))
    folder = home / "personal/.astra/handoffs"
    if variant:
        alternate = home / "personal/.Astra/Handoffs"
        alternate.mkdir(parents=True)
        if not folder.exists():
            pytest.skip("these directory spellings are independent on this volume")
        assert alternate.samefile(folder)
    saved = save_handoff("old content", session_id="chat-prepared", base_dir=folder)
    latest = folder / "latest.md"
    latest.write_text("handwritten")
    separate = folder / "notes.md"
    separate.write_text("keep too")
    export = save_handoff("do not wipe", session_id="chat-prepared", base_dir=tmp_path / "docs")
    args = ["--personal-files"] if personal else []
    code, plan = data(environment(home), "plan")
    assert code == 0 and any(latest.name in row.get("refused", "") for row in plan["items"])
    assert not any(row["bytes"] for row in plan["items"] if row["key"] in {"personal", "personal-copies"})
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除", *args)
    assert code == 1 and any(latest.name in row["error"] for row in result["failed"]), result
    assert not saved.exists()
    assert latest.read_text() == "handwritten" and separate.read_text() == "keep too"
    assert export.read_text() == "do not wipe"


def test_legacy_task_snapshot_and_unrelated_dated_note_are_distinct(tmp_path):
    from agent.runtime.session_handoff import generate_handoff
    from agent.runtime.task_store import TaskStore

    home, root, project = tmp_path / "state", install_root(tmp_path), tmp_path / "project"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions/chat.json").write_text(json.dumps({"messages": [], "guidance_snapshot": {
        "scope": {"workdir": str(project)}}}))
    folder = project / ".astra/handoffs"
    folder.mkdir(parents=True)
    doc = folder / "chat_20261226-090000.md"
    doc.write_text(generate_handoff(session_id="chat", task_store=TaskStore(home / "tasks.db")), encoding="utf-8")
    note = folder / "notes_20261226-090000.md"
    note.write_text("my notes")
    latest = folder / "latest.md"
    latest.write_bytes(note.read_bytes())
    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(latest.name in row["error"] for row in result["failed"]), result
    assert not doc.exists()
    assert latest.read_text() == note.read_text() == "my notes"


def test_relative_env_database_is_resolved_under_the_configured_workspace(tmp_path):
    home, root = tmp_path / "home", install_root(tmp_path)
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / "my-events.db").write_bytes(b"event log")
    (home / ".env").write_text(f"SANDBOX_WORKDIR={project}\nASTRA_EVENT_DB=my-events.db\n")
    env = environment(home)
    code, result = data(env, "plan")
    assert code == 0
    event = next(it for it in result["items"] if it["key"] == "events")
    assert event["present"] and Path(event["path"]) == project / "my-events.db"
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0, result
    assert not (project / "my-events.db").exists()


@pytest.mark.parametrize("side", ["-wal", "-shm", "-journal"])
def test_missing_configured_database_with_leftover_files_is_reported(tmp_path, side):
    home, root = tmp_path / "state", install_root(tmp_path)
    home.mkdir()
    target = tmp_path / "external.db"
    (home / ".env").write_text(f"AGENT_TASK_DB={target}\n")
    other = Path(str(target) + side)
    other.write_bytes(b"leftover")
    env = environment(home)
    code, plan = data(env, "plan")
    assert code == 0
    task = next(it for it in plan["items"] if it["key"] == "tasks")
    assert other.name in task.get("refused", "")
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(r["key"] == "tasks" and other.name in r["error"] for r in result["failed"])
    assert other.read_bytes() == b"leftover"


def test_plain_core_file_does_not_own_a_personal_journal_with_a_similar_name(tmp_path):
    home, root = tmp_path / "state", install_root(tmp_path)
    core = home / "memory"
    core.mkdir(parents=True)
    note = core / "USER.md"
    note.write_bytes(b"personal")
    other = core / "USER.md-journal"
    other.write_bytes(b"separate journal")
    env = environment(home)
    code, plan = data(env, "plan")
    assert code == 0
    assert next(it for it in plan["items"] if it["key"] == "core-user")["bytes"] == note.stat().st_size
    code, result = data(env, "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 0 and not result["failed"]
    assert not note.exists() and other.read_bytes() == b"separate journal"


@pytest.mark.parametrize("filename", ["facts.sqlite", "personal data", "facts #1.db"])
def test_external_memory_database_keeps_committed_wal_even_with_a_custom_name(tmp_path, filename):
    home = tmp_path / "state"
    home.mkdir()
    target = tmp_path / filename
    # A double-quoted dotenv value treats Windows separators such as \t and \f as escapes.
    (home / ".env").write_text(f'AGENT_MEMORY_PATH="{target.as_posix()}"\n', encoding="utf-8")
    out = tmp_path / "all.zip"
    with closing(sqlite3.connect(target)) as db:
        db.execute("CREATE TABLE notes(value)")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO notes VALUES ('committed')")
        db.commit()
        code, result = data(environment(home), "export", "--out", str(out))
        assert code == 0, result
        with zipfile.ZipFile(out) as archive:
            snapshot = tmp_path / "snapshot.db"
            snapshot.write_bytes(archive.read(f"astra-export/memory/{filename}"))
        with closing(sqlite3.connect(snapshot)) as exported:
            assert exported.execute("SELECT value FROM notes").fetchall() == [("committed",)]
    # Reserved URI characters must not redirect even a read to another file.
    assert not (tmp_path / "facts ").exists()


@pytest.mark.parametrize("exception", ["tracked", "symlink", "folder"])
def test_wipe_refuses_an_unowned_database_companion_before_deleting_the_database(tmp_path, exception):
    root = install_root(tmp_path)
    home = root / ".astra"
    home.mkdir()
    target = home / "tasks.db"
    target.write_bytes(b"owned")
    side = home / "tasks.db-wal"
    if exception == "tracked":
        side.write_bytes(b"keep")
        subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(root), "add", "--force", ".astra/tasks.db-wal"], check=True)
    elif exception == "folder":
        side.mkdir()
    else:
        if os.name == "nt":
            pytest.skip("creating symlinks requires elevated privileges on some Windows configurations")
        other = tmp_path / "external"
        other.write_bytes(b"keep")
        side.symlink_to(other)

    code, result = data(environment(home), "wipe", "--root", str(root), "--confirm", "清除")
    assert code == 1 and any(item["key"] == "tasks" for item in result["failed"])
    assert target.read_bytes() == b"owned"
    if exception == "folder":
        assert side.is_dir()
    else:
        assert side.read_bytes() == b"keep"
