"""Explicit desktop session actions, run in a short-lived local process.

The host owns the save dialog and delete confirmation. This service accepts a
session name and namespace only; it never writes a renderer-supplied path.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path

from agent.runtime.appshot_media import AppshotMediaStore
from agent.runtime.session_records import session_records, stored_session_path
from agent.runtime.session_store import SessionStore
from agent.ui.history_index import discard_history_index
from agent.ui.session_ownership import claim_session


def _session_path(name: str, mode: str) -> Path:
    # Import after main() loads the installation environment: sessions fixes
    # its data root at import time, including AGENT_SESSION_DIR overrides.
    from agent.cli import sessions

    resolver = {
        "work": sessions.session_path,
        "minimal": sessions.minimal_session_path,
        "bar": sessions.bar_session_path,
    }.get(mode)
    if resolver is None:
        raise ValueError("Unknown session mode")
    return resolver(name)


def _finish_retired_file(staged: Path, original: os.stat_result, restore_to: Path | None = None) -> None:
    """Only release our staged file. A concurrent writer may have reused either name."""
    if not os.path.samestat(original, staged.lstat()):
        raise OSError(f"会话暂存文件已被替换，未处理 {staged}")
    if restore_to is None:
        staged.unlink()
        return
    try:
        restore_to.lstat()
    except FileNotFoundError:
        staged.rename(restore_to)
        return
    raise OSError(f"原会话位置已被占用，旧文件仍保存在 {staged}")


def act(request: object) -> dict:
    if not isinstance(request, dict):
        raise ValueError("Session action must be an object")
    action = request.get("action")
    if action not in ("export", "delete"):
        raise ValueError("Unknown session action")
    name, mode = request.get("name"), request.get("mode", "work")
    if not isinstance(name, str) or not isinstance(mode, str):
        raise ValueError("Session name and mode must be strings")
    name = name.strip()
    path = _session_path(name, mode)
    if action == "delete":
        path = stored_session_path(path)
    store = SessionStore(path)
    if not store.exists:
        raise FileNotFoundError(f"Session '{name}' not found")
    result = {"name": name, "mode": mode}
    if action == "export":
        return {**result, "markdown": store.markdown(name)}

    # This process is separate from all backend writers, including this GUI's
    # own backend. The host must close an idle target before calling delete.
    lease = claim_session(path)
    try:
        if not store.exists:
            raise FileNotFoundError(f"Session '{name}' not found")
        # Validate every branch-owned path before deleting shared media or
        # clearing working state. Keep this inventory while removing heads so
        # their derived cache identities remain available after publication
        # metadata has gone away.
        related_paths = store.related_paths()
        store.discard_abandoned_saves(related_paths)
        from agent.runtime.conversation_branches import ConversationBranches, branch_scope
        heads = ConversationBranches(store.logical_path).root / "heads"
        branch_scopes = tuple({branch_scope(store.logical_path, match[1]) for file in related_paths
                               if file.parent == heads and (match := re.fullmatch(r"([0-9a-f]{32})(?:\.snapshot|\.header)?\.(?:json|jsonl)", file.name))})
        # A later file can be locked or malformed, or the database commit
        # can fail. Keep the journals restorable until their records commit.
        # Use the same directory for each move so no data is copied.
        retired: list[tuple[Path, os.stat_result]] = []
        token = f".session-delete-{uuid.uuid4().hex}"
        media = store.appshot_media
        staged_media = AppshotMediaStore(path.with_name(token + ".json"))
        with ExitStack() as restore, ExitStack() as remove_media:
            with session_records(path, mode=mode, branch_scopes=branch_scopes) as notices:
                discard_history_index(store, related_paths=related_paths)
                for related in related_paths:
                    try:
                        info = related.lstat()
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        raise OSError(f"Expected a regular session file: {related.name}")
                    staged = related.with_name(f"{token}-{len(retired)}.tmp")
                    related.rename(staged)
                    restore.callback(_finish_retired_file, staged, info, related)
                    retired.append((staged, info))
                try:
                    media_source = media.path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    # A well-formed replacement is still a different directory.
                    media.rename_to(staged_media, expected_source=media_source)
                    restore.callback(staged_media.rename_to, media, expected_source=media_source)
                    remove_media.enter_context(staged_media.pending_delete(expected_source=media_source))
            restore.pop_all()
            # The SQL commit is final. Never give a new conversation with
            # the same name the old screenshots, even if cleanup fails.
            try:
                remove_media.close()
            except (OSError, ValueError) as exc:
                raise OSError(f"会话已删除，截图清理未完成。暂存日志和剩余文件位于 {path.parent}（{token}*）") from exc
        try:
            with ExitStack() as cleanup:
                for staged, original in retired:
                    cleanup.callback(_finish_retired_file, staged, original)
        except OSError as exc:
            raise OSError(f"会话已删除，文件清理未完成。请核对 {path.parent} 下的 {token}*") from exc
    finally:
        del lease
    return {**result, "deleted": True, **({"notice": " ".join(notices)} if notices else {})}


def main() -> None:
    from agent.cli.environment import load_project_env

    try:
        load_project_env(Path(__file__).resolve().parents[2])
        result = act(json.loads(sys.stdin.readline()))
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
