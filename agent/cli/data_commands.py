"""The person's own data: export it as one zip, or wipe it (``astra data``).

``export`` copies what Astra keeps about the person: the two core memory files, saved memories,
conversations and their search index, scheduled jobs, the personal thread's work items with the messages
between sessions, what outside agents were told and answered, learned skills, and the files the personal thread wrote in its own folder. SQLite files go
through SQLite's backup API, so an export is consistent while Astra runs.
Credentials and logins (.env, provider connections, the WeChat login, browser profiles, paired phones) are
never exported, nor is any .env file or file named like a key inside the exported folders.

``wipe`` deletes the same data and every copy made from it (search and vector indexes, task, event and
approval records, the desktop's history cache and pasted images, photos and files sent from a phone, the edit
snapshots and caches in the personal folder, generated handoff documents in recorded projects, speech made for a phone and the phone's audit log). It runs only
while no other Astra and no outside agent runs, and only when the person types 清除. The files the personal thread wrote, its work
like any project's, go only with --personal-files, and browser profiles (logins inside Astra's own browser)
only with --browser-data. Settings, models, credentials and logins (paired phones among them), the mail cache
and activity history stay. In a source checkout, files tracked by git are never deleted.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from agent.launcher.common import LauncherError
from agent.runtime.approval_inbox import approval_db_path, approval_owner_dir
from agent.runtime.handoff_records import HandoffDocument, recorded_handoffs
from agent.runtime.paths import DESKTOP_WORKSPACES_MARKER, desktop_personal_workspace

CONFIRMATION = "清除"
ARCHIVE_ROOT = "astra-export"
_SQLITE_SUFFIXES = (".db", ".sqlite3")
_SQLITE_SIDES = ("-wal", "-shm", "-journal")
# Locks and markers belong to running processes, not to the person.
_SKIP_NAMES = {".writers", "owners", "scheduler.lock", "active", "last-interaction"}
# Never exported, wherever they sit (the personal folder is a workspace): .env files, and files named or
# shaped like credentials, the same ones a channel never sends (agent/channels/tools.py).
_CREDENTIAL_NAMES = {"credentials", "credentials.json", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa", "cookies",
                     "login data"}
_CREDENTIAL_SUFFIXES = {".key", ".pem", ".pfx", ".p12"}
NOT_EXPORTED = (".env 和其他密钥", "模型和服务商连接", "微信登录", "浏览器登录（Astra 浏览器的配置文件）", "配对的手机",
                "设置", "邮件缓存", "活动记录")
PERSONAL_LABEL = "个人对话写的文件"
PERSONAL_KEPT = f"{PERSONAL_LABEL}（选了一起清除才删）"
KEPT = ("设置和模型", ".env 和其他密钥（个人对话文件夹里的也保留）、服务商连接", "微信登录", "配对的手机（在设置里移除）", "邮件缓存（可以重新同步）",
        "活动记录（在活动页单独清除）", "Hindsight 服务器上的记忆（如果用了，要在那边清）")


@dataclass(frozen=True)
class Item:
    key: str
    label: str
    path: Path
    export: bool
    browser: bool = False
    # The personal thread's own work files: wiped only when the person chooses it too.
    personal: bool = False
    # Keys among the files (.env, id_rsa, *.pem, as export leaves out) stay when the rest goes.
    spare_keys: bool = False
    # Folders directly inside ``path`` that are items of their own: export and sizes leave them to those.
    apart: tuple[str, ...] = ()
    # A project folder is never selected recursively. Only verified handoff documents are in scope.
    handoffs: tuple[HandoffDocument, ...] | None = None
    refusal: str = ""

    @property
    def sqlite(self) -> bool:
        # An explicitly configured database may have any filename.
        return self.key.partition(":")[0] in {
            "memory", "recall", "peers", "learning", "feedback", "tasks", "events",
            "approvals", "browser-sessions", "vectors",
        }


def _env_path(name: str, default: Path) -> Path:
    configured = os.environ.get(name, "").strip()
    return Path(configured).expanduser() if configured else default


def items() -> list[Item]:
    """Everything export and wipe act on, resolved the way the runtime resolves each path."""
    from agent.runtime.browser_session import browser_db_path
    from agent.runtime.event_stream import event_db_path
    from agent.runtime.learning import default_learning_path
    from agent.runtime.memory import default_memory_path
    from agent.runtime.paths import sessions_dir, state_dir, state_path
    from agent.runtime.session_recall import configured_session_recall_path
    from agent.runtime.skill_provenance import learning_home
    from agent.runtime.skills import default_skills_path
    from agent.runtime.task_store import task_db_path

    memory = default_memory_path()
    recall = configured_session_recall_path()
    skills = default_skills_path()
    # As configured, before any link in it is resolved away, so a link is seen and not followed.
    browser = _env_path("AGENT_BROWSER_DB", browser_db_path())
    approvals = approval_db_path()
    result = [
        Item("core-user", "核心记忆：关于你（USER.md）", memory.parent / "memory" / "USER.md", True),
        Item("core-memory", "核心记忆：Astra 的笔记（MEMORY.md）", memory.parent / "memory" / "MEMORY.md", True),
        Item("memory", "已保存的记忆", memory, True),
        Item("sessions", "对话记录", _env_path("AGENT_SESSION_DIR", sessions_dir()), True),
        Item("recall", "对话搜索索引", recall, True),
        Item("jobs", "定时任务、跟进事项、结果和过程", state_path("jobs"), True),
        Item("peers", "个人对话的事项和会话之间的消息", _env_path("ASTRA_PEER_DB", state_path("peers.db")), True),
        Item("external-agents", "外部 agent 的任务说明和回复", state_path("external-agents"), True),
        Item("skills", "学到的技能", skills / "learned", True),
        Item("skills-journal", "技能学习记录", learning_home(skills), True),
        Item("learning", "技能学习建议", default_learning_path(), True),
        *_personal_items(state_dir().resolve()),
        # Copies made from conversations: wiped with them, not worth exporting.
        Item("feedback", "对话检索反馈", _env_path("ASTRA_CONTEXT_INDEX_FEEDBACK_DB",
                                               recall.with_name("context-index-feedback.db")), False),
        Item("tasks", "任务和步骤记录", _env_path("AGENT_TASK_DB", task_db_path()), False),
        Item("events", "运行事件", event_db_path(), False),
        Item("approvals", "审批记录", approvals, False),
        Item("approval-owners", "审批后端租约（退出所有后端后清除）", approval_owner_dir(approvals), False),
        Item("channel-chats", "微信和 QQ 的会话对应", state_path("channels", "conversations.json"), False),
        Item("history-cache", "桌面端的历史缓存", _env_path("ASTRA_GUI_HISTORY_CACHE", state_path("gui", "history-index")),
             False),
        Item("attachments", "粘贴过的图片", state_path("gui", "attachments"), False),
        Item("page-snapshots", "页面截图", state_path("gui", "page-snapshots"), False),
        Item("phone-audio", "读给手机听的语音", _env_path("ASTRA_PHONE_AUDIO_DIR", state_path("gui", "phone-audio")), False),
        # Which phone did what, with its commands and the names of the files it sent.
        Item("phone-audit", "手机的操作记录", state_path("gui", "phone-audit.jsonl"), False),
        Item("browser-profiles", "Astra 浏览器的登录和 Cookie", browser.parent / "browser-profiles", False, browser=True),
        Item("browser-sessions", "Astra 浏览器的标签页记录", browser, False, browser=True),
    ]
    vectors = os.environ.get("ASTRA_CONTEXT_INDEX_VECTORS_DB", "").strip()
    for path in [Path(vectors).expanduser()] if vectors else sorted(state_dir().glob("context-vectors*.db")):
        result.append(Item(f"vectors:{path.name}", "对话的向量索引", path, False))
    return result


def _git_files(root: Path, spec: str, *, literal: bool) -> Iterator[Path]:
    mode = "--literal-pathspecs" if literal else "--no-literal-pathspecs"
    try:
        listed = subprocess.run(["git", "-C", str(root), mode, "-c", "core.fsmonitor=false",
                                 "-c", f"core.hooksPath={os.devnull}", "ls-files", "-z", "--", spec],
                                capture_output=True, check=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError("git could not say which files belong to the checkout; nothing here was deleted") from exc
    return (Path(os.fsdecode(name)) for name in listed.split(b"\0") if name)


def _tracked(root: Path, path: Path) -> set[Path]:
    """Files under ``path`` that git tracks in a source checkout; they are never deleted."""
    if not (root / ".git").exists() or not path.resolve().is_relative_to(root.resolve()):
        return set()
    return {(root / name).resolve() for name in _git_files(root, str(path.resolve()), literal=True)}


def _handoff_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not info.st_ino:
        raise OSError(f"无法核对交接记录的文件身份 {path}")
    return info.st_dev, info.st_ino


def _managed_entry(parent: Path, name: str, expected: str) -> bool:
    """Keep separately managed folders out of the enclosing inventory."""
    if name == expected:
        return True
    if name.casefold() != expected.casefold():
        return False
    try:
        return _handoff_identity(parent / name) == _handoff_identity(parent / expected)
    except FileNotFoundError:
        return False  # Distinct spelling on a case-sensitive filesystem.
    except OSError:
        return True  # Never collect an uncertain directory through its parent.


def _tracked_handoffs(root: Path, folder: Path) -> set[tuple[int, int]]:
    # Git matches the index spelling even when the volume accepts several
    # spellings. Use a fixed pathspec, then compare physical directory entries
    # one step at a time, without descending into another checkout or a link.
    tracked = set()
    parts = folder.relative_to(root).parts
    # A user can also version .astra or handoffs as its own repository.
    pattern = ("*", "handoffs/*", "**/.astra/handoffs/*")[min(len(parts), 2)]
    for entry in _git_files(root, ":(top,glob,icase)" + pattern, literal=False):
        if len(entry.parent.parts) != len(parts):
            continue
        current = root
        try:
            for requested, indexed in zip(parts, entry.parent.parts):
                if requested != indexed and _handoff_identity(current / requested) != _handoff_identity(current / indexed):
                    break
                current /= requested
            else:
                tracked.add(_handoff_identity(folder / entry.name))
        except FileNotFoundError:
            continue  # The indexed entry is absent on this volume.
    return tracked


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    if sys.platform == "win32":
        # A junction redirects a folder like a link, and Python 3.11 does not call it one.
        try:
            return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        except OSError:
            return False
    return False


def _system_link(path: Path) -> bool:
    """A link of the system's own layout (macOS /tmp, /var and /etc, Linux /bin and /lib): owned by root, in a
    folder owned by root, so neither the person nor a program of theirs made it or can change it. Windows has
    no such links in the places Astra keeps data, so there none counts."""
    if sys.platform == "win32":
        return False
    try:
        return os.lstat(path).st_uid == 0 and os.lstat(path.parent).st_uid == 0
    except OSError:
        return False


def _sidecars(path: Path) -> tuple[Path, ...]:
    """Never infer ownership of an orphan or follow a link next to a database."""
    found = []
    for suffix in _SQLITE_SIDES:
        side = Path(f"{path}{suffix}")
        try:
            info = side.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or _is_link(side) or not path.is_file():
            raise OSError(f"无法核对数据库附属文件 {side}，已保留")
        found.append(side)
    return tuple(found)


def _reach(item: Item, state: Path) -> None:
    """Refuses an item reached through a link: what lies behind it may be anywhere.

    Inside the state folder (Astra's own, resolved when configured) no step below it may be a link or junction,
    and the real path must stay inside it. A path configured elsewhere is checked as given, every step from the
    top: only the system's own links may lie on the way.
    """
    if item.key == "approval-owners" and _is_link(approval_db_path()):
        raise OSError(f"{approval_db_path()} is a link; its approval lease directory was left alone")
    path = Path(os.path.abspath(item.path))
    home = Path(os.path.abspath(state))
    inside = path != home and path.is_relative_to(home)
    current = home if inside else Path(path.anchor)
    for step in path.relative_to(current).parts:
        current = current / step
        if _is_link(current) and (inside or not _system_link(current)):
            raise OSError(f"{current} is a link; nothing is read or deleted through it")
    # Configured database paths designate individual files, even when
    # somebody accidentally set the variable to a containing directory.
    if (item.sqlite or item.key in {"core-user", "core-memory", "phone-audit", "channel-chats"}) and path.is_dir():
        raise OSError(f"{path} is a directory, expected a single file")
    if inside and not Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(home))):
        raise OSError(f"{item.path} leads outside {home}; nothing is read or deleted there")
    if item.sqlite:
        _sidecars(path)


def _guard(path: Path, root: Path) -> None:
    """A misconfigured path must never take the home folder, a disk or the installation with it."""
    target = path.resolve()
    for protected in (Path.home().resolve(), root.resolve(), Path(target.anchor)):
        if target == protected or protected.is_relative_to(target):
            raise OSError(f"{path} holds {protected}; it was not deleted")


def _raise(error: OSError) -> None:
    raise error


def _walk(path: Path, links: list[Path] | None = None, *, strict: bool = False
          ) -> Iterator[tuple[Path, list[str], list[str]]]:
    """``os.walk`` that never enters or lists a link: on Windows it walks into a directory junction as into any
    folder (Python 3.11 does not call a junction a link). Each link met is left out and added to ``links``.
    ``strict``: a folder that cannot be read is an error, not passed over."""
    for current, folders, names in os.walk(path, onerror=_raise if strict else None):
        here = Path(current)
        met = [name for name in folders + names if _is_link(here / name)]
        if links is not None:
            links.extend(here / name for name in met)
        folders[:] = sorted(name for name in folders if name not in met)
        names[:] = sorted(name for name in names if name not in met)
        yield here, folders, names


def _files(path: Path, apart: tuple[str, ...] = (), links: list[Path] | None = None) -> Iterator[Path]:
    if _is_link(path) or not path.exists():
        return
    if path.is_file():
        yield path
        return
    owners = approval_owner_dir(approval_db_path()).absolute()
    for current, folders, names in _walk(path, links):
        top = current == path
        folders[:] = [name for name in folders if name not in _SKIP_NAMES
                      and not (top and any(_managed_entry(current, name, entry) for entry in apart))
                      and current.absolute() / name != owners]
        for name in names:
            if name in _SKIP_NAMES or name.endswith(".lock") or name.endswith(_SQLITE_SIDES):
                continue
            yield current / name


def _linked(links: list[Path], done: str) -> str:
    more = f" (and {len(links) - 1} more)" if len(links) > 1 else ""
    return f"{links[0]} is a link{more}; nothing was {done} through it"


def _credential(path: Path) -> bool:
    name = path.name.lower()
    return (name == ".env" or name.startswith(".env.") or name in _CREDENTIAL_NAMES
            or path.suffix.lower() in _CREDENTIAL_SUFFIXES)


def _managed_personal(workspace: Path) -> bool:
    marker = workspace.parent / DESKTOP_WORKSPACES_MARKER
    return not _is_link(workspace.parent) and not _is_link(marker) and marker.is_file()


def _personal_items(state: Path) -> list[Item]:
    def for_workspace(path: Path, suffix: str, label_suffix: str) -> list[Item]:
        return [
            Item(f"personal{suffix}", PERSONAL_LABEL + label_suffix, path, True,
                 apart=("uploads", ".astra"), personal=True, spare_keys=True),
            Item(f"phone-uploads{suffix}", "手机发来的照片和文件" + label_suffix, path / "uploads", False),
            Item(f"personal-copies{suffix}", "个人对话改文件前留的副本" + label_suffix,
                 path / ".astra", False, apart=("handoffs",)),
        ]

    legacy = state / "personal"
    workspace = desktop_personal_workspace()
    if not _managed_personal(workspace):
        return for_workspace(legacy, "", "")
    items = for_workspace(workspace, "", "")
    if os.path.lexists(legacy):
        items.extend(for_workspace(legacy, "-legacy", "（旧工作区）"))
    return items


def prepare_personal_workspace() -> Path:
    """Publish a private copy of legacy work files once, preserving historical paths."""
    from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock
    from agent.runtime.paths import sessions_dir, state_dir
    from agent.runtime.protected_files import installation_paths

    state = state_dir().resolve()
    workspace = desktop_personal_workspace()
    try:
        with InstanceLock(state / "desktop-personal.lock"):
            if os.path.lexists(workspace.parent):
                if not _managed_personal(workspace) or _is_link(workspace):
                    raise OSError(f"个人工作区路径已被占用：{workspace.parent}")
                workspace.mkdir(mode=0o700, exist_ok=True)
                return workspace
            legacy = state / "personal"
            if os.path.lexists(legacy) and (_is_link(legacy) or not legacy.is_dir()):
                raise OSError(f"旧个人工作区不是普通目录：{legacy}")
            with tempfile.TemporaryDirectory(prefix=".astra-desktop-workspaces-", dir=workspace.parent.parent) as scratch:
                staged = Path(scratch) / "workspaces"
                staged.mkdir(mode=0o700)
                target = staged / workspace.name
                target.mkdir(mode=0o700)
                if legacy.is_dir():
                    private_paths = {path.resolve() for path in (*installation_paths(), sessions_dir())}
                    shutil.copytree(legacy, target, symlinks=True, dirs_exist_ok=True,
                                    ignore=lambda folder, names: _private_personal_entries(folder, names, private_paths))
                    target.chmod(0o700)
                (staged / DESKTOP_WORKSPACES_MARKER).touch(mode=0o600)
                staged.rename(workspace.parent)
    except InstanceAlreadyRunning as exc:
        raise OSError("另一个 Astra 实例正在准备个人工作区。") from exc
    return workspace


def _private_personal_entries(folder: str | os.PathLike[str], names: list[str], private_paths: set[Path]) -> set[str]:
    skipped = set()
    for name in names:
        path = Path(folder) / name
        info = path.lstat()
        if (path in private_paths or name.startswith(".") or _credential(path) or
                path.suffix.lower() in {".db", ".sqlite", ".sqlite3"} or name.endswith(_SQLITE_SIDES) or
                _is_link(path) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
            skipped.add(name)
    return skipped


def _size(item: Item) -> int:
    total = 0
    for entry in _files(item.path, item.apart):
        try:
            total += entry.stat().st_size
            if item.sqlite or entry.suffix in _SQLITE_SUFFIXES:
                total += sum(side.stat().st_size for side in _sidecars(entry))
        except OSError:
            pass
    return total


def _refusal(item: Item, state: Path) -> str:
    if item.refusal:
        return item.refusal
    try:
        _reach(item, state)
    except OSError as exc:
        return str(exc)
    return ""


def _project_recovery(roots: dict[str, set[str]], selected: list[Item], state: Path) -> Iterator[str]:
    """List retained siblings independently of whether the handoffs folder can be inspected."""
    from agent.runtime.workspace_artifacts import RUNTIME_DIRECTORIES

    personal = {os.path.abspath(item.path) for item in selected if item.key.startswith("personal-copies")}
    directories: dict[tuple[int, int] | str, Path] = {}
    managed: set[tuple[int, int] | str] = set()
    for raw in sorted(roots):
        folder = Path(raw) / ".astra"
        if os.name == "nt" and folder.drive.startswith("\\\\"):
            continue
        try:
            _reach(Item("project", "项目恢复资料", folder, False), state)
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_link(folder):
                continue
        except OSError:
            continue  # Missing, or reported as inaccessible by the handoff inventory.
        identity = (info.st_dev, info.st_ino) if info.st_ino else raw
        directories.setdefault(identity, folder)
        if str(folder) in personal:
            managed.add(identity)

    # These projects can be shared by several installations. A directory
    # name is not ownership evidence. Never walk or delete the contents.
    for identity, folder in directories.items():
        if identity in managed:
            continue
        for name in RUNTIME_DIRECTORIES:
            if name == "handoffs":
                continue
            artifact = folder / name
            try:
                artifact.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                yield f"未能核对项目恢复资料，已保留 {artifact}"
            else:
                yield f"项目恢复资料（可能含文件原文或命令输出）{artifact}"


def _with_project_handoffs(selected: list[Item], *, retained: list[str]) -> list[Item]:
    """Take the inventory before the session headers and recall database disappear."""
    from agent.runtime.conversation_folder import listing_folder_at
    from agent.runtime.paths import state_dir
    from agent.runtime.session_handoff import handoff_documents

    state = state_dir()
    roots: dict[str, set[str]] = {}
    result = list(selected)

    def remember(value: object, session: object = None) -> None:
        if isinstance(value, str) and value and "\0" not in value and Path(value).is_absolute():
            names = roots.setdefault(os.path.abspath(value), set())
            if isinstance(session, str) and session:
                names.add(session)

    def refused(path: Path, reason: str) -> None:
        result.append(Item(f"handoffs:{len(result)}", "项目中的会话交接记录", path, False,
                           refusal=reason, handoffs=()))

    # The launcher sets the current project, including for a conversation
    # without an archive. Do not infer a workspace from this process's cwd.
    if configured := os.getenv("SANDBOX_WORKDIR", "").strip():
        remember(os.path.abspath(os.path.expanduser(configured)))
    for source in selected:
        if source.key.startswith("personal-copies"):
            remember(str(source.path.parent))
        if source.key not in {"sessions", "recall"} or _refusal(source, state):
            continue
        try:
            if source.key == "sessions":
                if source.path.is_dir():
                    for folder, _, names in _walk(source.path, strict=True):
                        for name in names:
                            if name.endswith(".header.json"):
                                session = name.removesuffix(".header.json")
                            elif (name.endswith(".json") and not name.endswith(".snapshot.json")
                                  and folder.relative_to(source.path).parts in ((), ("bar",), ("minimal",))):
                                # Before the journal/header split, the conversation
                                # JSON itself held workspace and guidance_snapshot.
                                session = name.removesuffix(".json")
                            else:
                                continue
                            recorded, _ = listing_folder_at(folder / name, session, recall_folders=lambda: {})
                            remember(recorded, session)
            elif source.path.is_file():
                uri = source.path.absolute().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    columns = {col[1] for col in db.execute("PRAGMA table_info(sessions)")}
                    if "workspace_root" in columns:
                        key = "source_session_key" if "source_session_key" in columns else "NULL"
                        for root, session in db.execute(f"SELECT DISTINCT workspace_root, {key} FROM sessions"):
                            remember(root, session)
        except (sqlite3.Error, OSError, ValueError) as exc:
            refused(source.path, f"无法核对 {source.path} 里的项目目录（{type(exc).__name__}）")

    try:
        records = recorded_handoffs()
        for folder in records:
            remember(str(Path(folder).parent.parent))
    except OSError as exc:
        refused(state, str(exc))
        records = None
    retained.extend(_project_recovery(roots, selected, state))
    if records is None:
        return result  # A damaged receipt never authorizes a handoff deletion.

    groups: dict[tuple[int, int] | str, tuple[Path, set[str], dict[Path, HandoffDocument]]] = {}
    for raw in sorted(roots):
        root = Path(raw)
        folder = root / ".astra" / "handoffs"
        item = Item(f"handoffs:{len(result)}", "项目中的会话交接记录", folder, False)
        try:
            if os.name == "nt" and root.drive.startswith("\\\\"):
                raise OSError(f"未检查网络目录 {root}")
            _reach(item, state)
            if _is_link(folder.parent) or _is_link(folder):
                raise OSError(f"{folder} is reached through a link")
            try:
                identity = _handoff_identity(folder)
            except FileNotFoundError:
                identity = raw  # Retire missing files' receipts under their own spelling.
            representative, sessions, owned = groups.setdefault(identity, (folder, set(), {}))
            sessions.update(roots[raw])
            for doc in records.get(str(folder), {}).values():
                key = representative / doc.path.name
                previous = owned.get(key)
                owned[key] = replace(previous, aliases=(*previous.aliases, doc)) if previous else doc
        except OSError as exc:
            refused(folder, str(exc))

    for folder, sessions, owned in groups.values():
        try:
            documents = handoff_documents(folder, sessions, owned)
            if documents:
                result.append(Item(f"handoffs:{len(result)}", "项目中的会话交接记录", folder, False, handoffs=documents))
        except OSError as exc:
            refused(folder, str(exc))
    return result


def _check_handoffs(item: Item, *, remove: bool = False) -> tuple[int, int, list[Path]]:
    """Check each file again immediately before deletion, independent of any earlier plan."""
    root = next((parent for parent in (item.path, *item.path.parents) if (parent / ".git").exists()), None)
    tracked = _tracked_handoffs(root, item.path) if root else set()
    kept: list[Path] = []
    count = size = 0
    for document in item.handoffs or ():
        path = document.path
        try:
            try:
                info = path.lstat()
            except FileNotFoundError:
                pass  # Already removed. Retire the corresponding receipt during wipe.
            else:
                if not info.st_ino or _is_link(path) or (info.st_dev, info.st_ino) in tracked or not document.matches():
                    raise OSError("unverified handoff")
                if remove:
                    path.unlink()
                count += 1
                size += info.st_size
            if remove:
                for record in (document, *document.aliases):
                    record.receipt.unlink(missing_ok=True)
        except OSError:
            kept.append(path)
            # Remember refused legacy copies before the session index goes away.
            # A missing signature will never authorize a later removal.
            if remove and not document.receipt.exists():
                document.remember()
    return count, size, kept


def _handoff_refusal(kept: list[Path]) -> str:
    return "以下交接记录无法确认归属、已变更、受版本管理或无法删除，将保留 " + "、".join(map(str, kept))


def plan() -> dict:
    """What export and wipe would take, for the person to read before choosing."""
    from agent.runtime.paths import state_dir

    listed = []
    retained = _kept(personal_files=False)
    for item in _with_project_handoffs(items(), retained=retained):
        # Behind a link nothing is measured, exported or deleted; the wipe reports it.
        refused = _refusal(item, state_dir())
        size = 0
        present = not refused and item.path.exists()
        if present and item.handoffs is not None:
            try:
                count, size, kept = _check_handoffs(item)
                present = bool(count)
                if kept:
                    refused = _handoff_refusal(kept)
            except OSError as exc:
                refused, present = str(exc), False
        elif present:
            size = _size(item)
        listed.append({"key": item.key, "label": item.label, "path": str(item.path),
                       "present": present, "bytes": size,
                       "export": item.export, "browser": item.browser, "personal": item.personal,
                       **({"refused": refused} if refused else {})})
    return {"items": listed, "not_exported": list(NOT_EXPORTED), "kept": retained,
            "confirmation": CONFIRMATION}


def _kept(*, personal_files: bool) -> list[str]:
    return list(KEPT) if personal_files else [*KEPT, PERSONAL_KEPT]


def _copy_sqlite(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True, timeout=10)) as src, \
            closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def export(out: Path, *, now: float | None = None) -> dict:
    from agent.runtime.paths import state_dir

    # The folder as it really is; the name itself is not resolved, so a link there is replaced, never written through.
    out = out.expanduser()
    out = Path(os.path.realpath(out.parent)) / out.name
    if out.suffix != ".zip":
        raise ValueError("导出文件要以 .zip 结尾。")
    if not out.parent.is_dir():
        raise ValueError(f"找不到文件夹：{out.parent}")
    when = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    # Written to a new file of its own (created exclusively, readable by this user alone) beside the target,
    # then moved over the target's name in one step.
    handle, partial = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".partial", dir=out.parent)
    exported, skipped = [], []
    try:
        with tempfile.TemporaryDirectory(prefix="astra-export-") as scratch, os.fdopen(handle, "w+b") as file, \
                zipfile.ZipFile(file, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for item in items():
                if not item.export:
                    continue
                if refused := _refusal(item, state_dir()):
                    skipped.append({"key": item.key, "label": item.label, "error": refused})
                    continue
                if not item.path.exists():
                    continue
                count = size = 0
                links: list[Path] = []
                for entry in _files(item.path, item.apart, links):
                    if _credential(entry):
                        continue
                    relative = entry.name if entry == item.path else entry.relative_to(item.path).as_posix()
                    name = f"{ARCHIVE_ROOT}/{item.key}/{relative}"
                    source = entry
                    if item.sqlite or entry.suffix in _SQLITE_SUFFIXES:
                        source = Path(scratch) / f"{count}-{entry.name}"
                        try:
                            _copy_sqlite(entry, source)
                        except sqlite3.DatabaseError:
                            source = entry
                    archive.write(source, name)
                    count += 1
                    size += source.stat().st_size
                exported.append({"key": item.key, "label": item.label, "files": count, "bytes": size})
                if links:
                    skipped.append({"key": item.key, "label": item.label, "error": _linked(links, "read")})
            archive.writestr(f"{ARCHIVE_ROOT}/manifest.json", json.dumps({
                "format": "astra-export", "version": 1, "created_at": when.isoformat(timespec="seconds"),
                "items": exported, "not_included": list(NOT_EXPORTED), "skipped": skipped,
            }, ensure_ascii=False, indent=2))
        os.replace(partial, out)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise
    return {"path": str(out), "bytes": out.stat().st_size, "items": exported, "skipped": skipped}


def _others_running(install, *, desktop: bool) -> list[dict]:
    from agent.launcher.locking import active_instances

    # The desktop closes its own sessions and background host first; only its own lease may remain.
    return [item for item in active_instances(install) if not (desktop and item.get("role") == "desktop")]


def _outside_agent_running() -> bool:
    """Whether an agent outside Astra still works. It and its worker go on when Astra closes, and need the mailbox and
    their records. A worker holds locks beside the mailbox; an agent that outlived its worker is noted in the mailbox."""
    from agent.runtime.external_agents import still_running
    from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock
    from agent.runtime.paths import state_path

    mailbox = _env_path("ASTRA_PEER_DB", state_path("peers.db")).resolve()
    for path in (mailbox.parent / "external-agents").glob("*.lock"):
        lock = InstanceLock(path)
        try:
            lock.acquire(existing=True)
        except InstanceAlreadyRunning:
            return True
        except FileNotFoundError:
            continue
        lock.release()
    if not mailbox.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"{mailbox.as_uri()}?mode=rw", uri=True, timeout=10)) as db:
            noted = [row[0] for row in db.execute("SELECT agent_process FROM peers WHERE agent_process!=''")]
    except sqlite3.DatabaseError as exc:
        if "no such" in str(exc) or "not a database" in str(exc):
            return False  # from before there were such agents, or no mailbox at all
        raise OSError(f"{mailbox} 读不了，无法确认外部 agent 是否还在干活，没有清除：{exc}") from exc
    return any(map(still_running, noted))


def _remove(path: Path, tracked: set[Path], *, sidecars: tuple[Path, ...] = (), spare_keys: bool = False,
            personal_workspace: bool = False) -> tuple[int, list[Path]]:
    """Delete ``path`` (with SQLite's side files), keeping tracked files, and key files when asked. Links inside,
    junctions included, are neither followed nor removed. Returns how many files went and the links left."""
    if _is_link(path):
        return 0, [path]
    if path.is_file():
        if path.resolve() in tracked:
            return 0, []
        path.unlink()
        for side in sidecars:
            side.unlink(missing_ok=True)
        return 1, []
    if not path.is_dir():
        return 0, []
    removed, links, folders = 0, [], []
    for current, children, names in _walk(path, links, strict=True):
        if personal_workspace and _managed_entry(current.parent, current.name, ".astra"):
            # A refused document cannot be deleted indirectly via the personal
            # workspace's .astra or --personal-files.
            children[:] = [name for name in children if not _managed_entry(current, name, "handoffs")]
        folders.append(current)
        for name in names:
            entry = current / name
            if entry.resolve() not in tracked and not (spare_keys and _credential(entry)):
                entry.unlink()
                removed += 1
    # Deepest first; a folder that still holds something (a kept file, a link) stays.
    for folder in reversed(folders):
        if not any(folder.iterdir()):
            folder.rmdir()
    return removed, links


def wipe(confirmation: str, *, browser_data: bool = False, personal_files: bool = False, desktop: bool = False,
         root: Path | None = None) -> dict:
    from agent.launcher.installation import discover
    from agent.launcher.locking import exclusive
    from agent.runtime.paths import state_dir

    if confirmation != CONFIRMATION:
        raise ValueError(f"要清除，请准确输入「{CONFIRMATION}」。")
    install = discover(root)
    removed, failed = [], []
    retained = _kept(personal_files=personal_files)
    # Holding the startup lock: no Astra can start while the data goes.
    with exclusive(install, allow_pending=True):
        running = _others_running(install, desktop=desktop)
        if running:
            roles = "、".join(sorted({str(item.get("role") or "Astra") for item in running}))
            raise ValueError(f"先关掉正在运行的 Astra（{roles}），再清除。")
        if _outside_agent_running():
            raise ValueError("外部 agent 还在干活，它不随 Astra 退出。等它做完，或打开 Astra 撤回它的任务，再清除。")
        # A folder inside another item's folder goes first, so it is counted (or fails) as itself.
        for item in sorted(_with_project_handoffs(items(), retained=retained), key=lambda item: -len(item.path.parts)):
            if (item.browser and not browser_data) or (item.personal and not personal_files):
                continue
            try:
                if item.refusal:
                    raise OSError(item.refusal)
                _reach(item, state_dir())
                _guard(item.path, install.root)
                if item.handoffs is not None:
                    count, _, kept = _check_handoffs(item, remove=True)
                    error = _handoff_refusal(kept) if kept else ""
                else:
                    sidecars = _sidecars(item.path) if item.sqlite else ()
                    for side in sidecars:
                        if _tracked(install.root, side):
                            raise OSError(f"数据库附属文件受版本管理，已保留 {side}")
                    count, links = _remove(item.path, _tracked(install.root, item.path), sidecars=sidecars,
                                           spare_keys=item.spare_keys,
                                           personal_workspace=item.key.startswith("personal"))
                    error = _linked(links, "deleted") if links else ""
            except OSError as exc:
                failed.append({"key": item.key, "label": item.label, "error": str(exc)})
                continue
            if error:
                failed.append({"key": item.key, "label": item.label, "error": error})
            if count:
                removed.append({"key": item.key, "label": item.label, "files": count})
    return {"removed": removed, "failed": failed, "kept": retained}


def _load_data_environment() -> None:
    from agent.cli.environment import load_project_env

    load_project_env(Path(__file__).resolve().parents[2])
    # The backend enters its workspace after loading .env. Anchor relative
    # data paths there too, without changing the CLI's --out or --root paths
    # or resolving away links that _reach must validate.
    configured = os.environ.get("SANDBOX_WORKDIR", "").strip()
    if configured:
        base = Path(configured).expanduser().absolute()
        for name in (
            "AGENT_MEMORY_PATH", "AGENT_SESSION_DIR", "AGENT_LEARNING_PATH", "AGENT_SKILLS_PATH", "AGENT_TASK_DB",
            "AGENT_BROWSER_DB", "ASTRA_SESSION_RECALL_DB", "ASTRA_PEER_DB", "ASTRA_EVENT_DB", "ASTRA_APPROVAL_DB",
            "ASTRA_CONTEXT_INDEX_FEEDBACK_DB", "ASTRA_CONTEXT_INDEX_VECTORS_DB", "ASTRA_GUI_HISTORY_CACHE",
            "ASTRA_PHONE_AUDIO_DIR",
        ):
            value = os.getenv(name, "").strip()
            if value and not Path(value).expanduser().is_absolute():
                os.environ[name] = str(base / Path(value).expanduser())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="astra data", description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare-personal", help=argparse.SUPPRESS)
    commands.add_parser("plan", help="list what export and wipe would take")
    out = commands.add_parser("export", help="save the data as one zip")
    out.add_argument("--out", type=Path, required=True)
    erase = commands.add_parser("wipe", help="delete the data; needs --confirm 清除")
    erase.add_argument("--confirm", default="")
    erase.add_argument("--browser-data", action="store_true", help="also delete Astra's browser profiles")
    erase.add_argument("--personal-files", action="store_true", help="also delete the files the personal thread wrote")
    erase.add_argument("--desktop", action="store_true", help=argparse.SUPPRESS)
    erase.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        _load_data_environment()
        if args.action == "plan":
            value = plan()
        elif args.action == "prepare-personal":
            value = {"workspace": str(prepare_personal_workspace())}
        elif args.action == "export":
            value = export(args.out)
        else:
            value = wipe(args.confirm, browser_data=args.browser_data, personal_files=args.personal_files,
                         desktop=args.desktop, root=args.root)
    except (ValueError, OSError, LauncherError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(value))
    return 1 if value.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
