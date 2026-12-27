"""Local read models used by both desktop and terminal adapters. No inference."""

from __future__ import annotations

import json
import difflib
from dataclasses import asdict
from functools import lru_cache, partial
from pathlib import Path

from agent.cli import sessions
from agent.runtime.conversation_branches import branch_state_absent
from agent.runtime.conversation_folder import listing_folder_lookup
from agent.runtime.session_store import SessionStore
from agent.ui.history_index import check_query_branch, history_page
from agent.ui.delegates import delegate_history
from agent.ui.json_lines import encode_frame


@lru_cache(maxsize=1)
def command_catalog() -> list[dict]:
    return json.loads(Path(__file__).with_name("commands.json").read_text(encoding="utf-8"))


def _session_path(name: str, mode: str = "work") -> Path:
    if mode == "job":  # A background run, read by its own id (agent/ui/background_runs.py).
        from agent.runtime.jobs.transcripts import session_file
        from agent.runtime.paths import state_dir
        return session_file(state_dir(), name)
    resolver = {"work": sessions.session_path, "bar": sessions.bar_session_path,
                "minimal": sessions.minimal_session_path}.get(mode)
    if resolver is None:
        raise ValueError("Unknown session mode")
    return resolver(name)


def _listing_folder(name: str, path_resolver, stores: dict[str, SessionStore], find_folder) -> tuple[str, str]:
    store = stores.get(name)
    if store is None:
        path = path_resolver(name)
        if branch_state_absent(path):
            # SessionStore would open the main head, the logical path itself.
            return find_folder(SessionStore.header_path_for(path), path.stem)
        store = SessionStore(path)
    return find_folder(store.header_path, store.logical_path.stem)


def list_sessions() -> list[dict]:
    result = []
    resolve_root = lru_cache(maxsize=4)(Path.resolve)
    find_folder = listing_folder_lookup()

    def session_file(name: str, *, root: Path) -> Path:
        return sessions._session_file(resolve_root(root), sessions.validate_session_name(name))

    for mode, root in (
        ("work", sessions.SESSION_DIR),
        ("bar", sessions.SESSION_DIR / "bar"),
        ("minimal", sessions.SESSION_DIR / "minimal"),
    ):
        path_resolver = partial(session_file, root=root)
        stores: dict[str, SessionStore] = {}
        mtimes = sessions._scan_session_mtimes(
            root,
            include_header=False,
            include_artifacts=False,
            path_for_branch=path_resolver,
            stores=stores,
        )
        if mode == "work" and "default" not in mtimes and sessions.SESSION_DEFAULT.exists():
            store = stores["default"] = SessionStore(path_resolver("default"))
            files = [p for p in (store.jsonl_path, store.legacy_path, store.snapshot_path) if p.exists()]
            mtimes["default"] = max((p.stat().st_mtime for p in files), default=0.0)
        for name, modified in mtimes.items():
            try:
                folder, source = _listing_folder(name, path_resolver, stores, find_folder)
            except (OSError, ValueError):
                folder, source = "", ""
            result.append({"name": name, "mode": mode, "modified": modified,
                           "workspace": folder or None, "workspace_source": source})
    return sorted(result, key=lambda s: s["modified"], reverse=True)


def history(name: str, mode: str = "work", *, before: int | None = None, limit: int = 200, source_ref: dict | None = None,
            branch_id: str | None = None) -> dict:
    from agent.runtime.conversation_branches import ConversationBranches

    store = SessionStore(_session_path(name, mode))
    run: dict = {}
    if mode == "job":
        from agent.runtime.paths import state_dir
        from agent.ui.background_runs import run_details
        run = {"run": run_details(state_dir(), name)}
        limit = 1000  # A run is short, and its tools are placed among all of its messages.
    elif not store.exists:
        raise FileNotFoundError("Session does not exist")
    result = history_page(store, before=before, limit=limit, source_ref=source_ref, branch_id=branch_id)
    for message in result["messages"]:
        message["id"] = f"{mode}:{name}:{message.pop('position')}"
    if run:
        from agent.ui.background_runs import run_tools
        run["tool_results"] = run_tools(store, result["messages"])
    if "target_position" in result:
        target_position = result.pop("target_position")
        result["target_id"] = f"{mode}:{name}:{target_position}" if target_position is not None else None
    # Browsing history can navigate durable groups, including compacted ones,
    # but cannot regenerate replies until a backend owns the conversation.
    # Avoid loading the entire source solely to derive regeneration targets.
    versions = ConversationBranches(store.logical_path).state(store.branch_id, messages=[])
    delegates = delegate_history(store)
    check_query_branch(store, branch_id)
    return {"session_id": name, "mode": mode, **result, **run, "delegates": delegates, "response_versions": versions}


def changes(agent, turn: int = 1, index: int | None = None, *, source: dict | None = None) -> dict:
    if source is not None and (
        not isinstance(source, dict) or set(source) != {"session_id", "request_id", "turn_seq"}
        or not isinstance(source["session_id"], str) or not source["session_id"]
        or not isinstance(source["request_id"], str)
        or type(source["turn_seq"]) is not int or source["turn_seq"] < 1
    ):
        raise ValueError("Invalid change source")
    store = agent.turn_change_store()
    if source is not None and (store is None or source["session_id"] != store.session_id):
        raise ValueError("指定回合的改动记录不属于当前会话或已不可用。")
    if store is None:
        return {"turns": [], "files": [], "available": False}
    listing = store.completed_turns()
    if not listing.ok:
        raise OSError("Change index unavailable")
    records = list(listing.records)
    if source is not None:
        matches = [i for i, record in enumerate(records)
                   if record.turn_seq == source["turn_seq"] and record.request_id == source["request_id"]]
        if len(matches) != 1:
            raise ValueError("指定回合的改动记录已变化或不可用；未切换到其他回合。")
        turn = matches[0] + 1
    if not records:
        return {"turns": [], "files": [], "available": True}
    if turn < 1 or turn > len(records):
        raise ValueError("Turn index out of range")
    record = records[turn - 1]
    manifest = store.manifest_for(record.turn_seq) if record.available and not record.empty else None
    entries = [*manifest.files, *manifest.unknown] if manifest else []
    confirmed_count = len(manifest.files) if manifest else 0
    result = {"turns": [asdict(r) for r in records], "turn": turn,
              "source": {"session_id": store.session_id, "request_id": record.request_id, "turn_seq": record.turn_seq},
              "files": [{**asdict(e), "confirmed": i < confirmed_count} for i, e in enumerate(entries)],
              "available": bool(manifest), "record": asdict(record)}
    if index is not None:
        if index < 0 or index >= len(entries):
            raise ValueError("File index out of range")
        sides = store.load_sides_for(record.turn_seq, index)
        result["sides"] = preview_sides(sides, entries[index].compare)
    return result


def preview_sides(sides, compare: str) -> dict:
    """Bounded presentation of held snapshots; never read the live target."""
    maximum = 128 * 1024
    binary = any(value is not None and b"\x00" in value[:8192] for value in (sides.before, sides.after))
    try:
        text = [value.decode("utf-8") if value is not None else None for value in (sides.before, sides.after)]
    except UnicodeDecodeError:
        binary = True
        text = [None, None]
    truncated = any(value is not None and len(value) > maximum for value in (sides.before, sides.after))
    unified = None
    if not binary and not truncated and compare == "full" and "uncaptured" not in (sides.before_state, sides.after_state):
        before, after = [(value or "").splitlines() for value in text]
        if max(len(before), len(after)) <= 2000:
            unified = "\n".join(difflib.unified_diff(before, after, fromfile="before", tofile="after", n=3, lineterm=""))
            if all(value is not None for value in text) and (text[0] or "").endswith("\n") != (text[1] or "").endswith("\n"):
                unified += "\n末尾换行状态不同。"
    return {"before": None if binary or text[0] is None else text[0][:maximum],
            "after": None if binary or text[1] is None else text[1][:maximum],
            "before_state": sides.before_state, "after_state": sides.after_state,
            "binary": binary, "truncated": truncated, "unified": unified}


def query(request: dict, *, agent=None) -> object:
    method = request.get("method")
    params = request.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("Query params must be an object")
    if method == "commands":
        return command_catalog()
    if method == "sessions":
        return list_sessions()
    if method == "request_timeline":
        from agent.ui.request_timeline import request_timeline
        return request_timeline(_session_path(str(params.get("name", "")), str(params.get("mode", "work"))),
                                limit=params.get("limit", 100))
    if method == "session_log":
        from agent.ui.session_log import session_log
        store = SessionStore(_session_path(str(params.get("name", "")), str(params.get("mode", "work"))))
        return session_log(store, before=params.get("before"), limit=params.get("limit", 25),
                           source_ref=params.get("source_ref"), call_id=params.get("call_id"), branch_id=params.get("branch_id"))
    if method == "history":
        return history(str(params.get("name", "")), str(params.get("mode", "work")),
                       before=params.get("before"), limit=int(params.get("limit", 200)), source_ref=params.get("source_ref"),
                       branch_id=params.get("branch_id"))
    if method == "suggestions":
        from agent.runtime.followups.suggestions import listing
        from agent.runtime.paths import state_dir
        return listing(state_dir())
    if method in ("suggestion_archive", "suggestion_archive_detail"):
        from agent.runtime.followups import suggestion_archive
        from agent.runtime.paths import state_dir
        if method == "suggestion_archive":
            return suggestion_archive.listing(state_dir(), before=params.get("before"))
        return suggestion_archive.detail(state_dir(), str(params.get("id", "")))
    if method == "jobs":
        from agent.runtime.paths import state_dir
        from agent.ui.activity import jobs_overview
        return jobs_overview(state_dir())
    if method == "closed_items":
        from agent.runtime.paths import state_dir
        from agent.ui.today import closed_items
        return closed_items(state_dir(), limit=params.get("limit"))
    if method in ("today", "today_task"):
        from agent.runtime.paths import state_dir
        from agent.ui.today import task_detail, today
        branch = params.get("branch", "main")
        if method == "today_task":
            return task_detail(state_dir(), params.get("task_id", ""), delivery_id=params.get("delivery_id"), branch=branch,
                               progress=True)
        return today(state_dir(), period=params.get("period", "today"), before=params.get("before"), branch=branch)
    if method == "activity":
        from agent.runtime.paths import state_dir
        from agent.ui.activity import activity
        return activity(state_dir(), days=int(params.get("days", 7)))
    if method == "background_runs":
        from agent.runtime.paths import state_dir
        from agent.ui.background_runs import background_runs
        return background_runs(state_dir(), sizes=params.get("sizes") is True)
    if method == "memory":
        from agent.ui.memory_page import memory_overview
        return memory_overview(history=bool(params.get("history")))
    if method == "changes" and agent is not None:
        return changes(agent, int(params.get("turn", 1)), params.get("index"), source=params.get("source"))
    raise ValueError("Unknown UI query")


def main() -> None:
    import sys
    from agent.cli.environment import load_project_env
    load_project_env(Path(__file__).resolve().parents[2])
    # sessions resolves its root at import time; refresh it after loading the
    # chosen installation environment for direct source/debug launches too.
    from agent.runtime.paths import sessions_dir
    sessions.SESSION_DIR = sessions_dir(sessions.PROJECT_ROOT)
    sessions.SESSION_DEFAULT = sessions.SESSION_DIR / "default.json"
    serving = "--serve" in sys.argv[1:]
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("Query must be an object")
            response = {"ok": True, "result": query(request)}
        except Exception as exc:
            response = {"ok": False, "error": str(exc)}
        if serving:
            response["id"] = request.get("id") if isinstance(request, dict) else None
        print(encode_frame(response), flush=True)
        if not serving:
            break


if __name__ == "__main__":
    main()
