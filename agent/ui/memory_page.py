"""The desktop's memory page: what Astra keeps about the person, and the person's own changes to it.

``memory_overview`` reads; ``main`` applies one change the person made on the page (no approval:
it is their own memory) and is run as ``python -m agent.ui.memory_page ACTION ...``.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from agent.runtime import memory
from agent.runtime.memory import CORE_FILES, MemoryStore, StandingSectionFull, default_memory_path
from agent.runtime.memory_proposals import evidence_date
from agent.runtime.memory_records import instant, local_timestamp

SAVED_LIMIT = 500
_CORE_ORDER = ("user", "memory")


def _store() -> MemoryStore | None:
    return MemoryStore() if default_memory_path().is_file() else None


def memory_overview(*, history: bool = False) -> dict[str, Any]:
    """Core entries with their room, saved memories (and with ``history`` the replaced and forgotten
    ones), how often each was used, and the consolidation proposals waiting."""
    store = _store()
    if store is None:
        return {"core": [{"scope": scope, "file": CORE_FILES[scope], "entries": [], "usage": None}
                         for scope in _CORE_ORDER], "critical": [], "saved": [], "proposals": [],
                "standing_usage": {"used": 0, "limit": memory.STANDING_SECTION_CHARS, "hidden": 0}}
    core = [{"scope": scope, "file": CORE_FILES[scope], "entries": store.list_core(scope),
             "usage": store.core_usage(scope)} for scope in _CORE_ORDER]
    candidates = store.standing_candidates({memory.current_workspace_key()})
    block, shown = store._render_standing(candidates)
    critical = [store._record_core_item("critical", record)
                for record in sorted((r for r in candidates if r.metadata["standing"] == "critical"),
                                     key=lambda r: (-instant(r.last_confirmed_at), r.record_id))]
    standing_usage = {"used": len(block), "limit": memory.STANDING_SECTION_CHARS, "hidden": len(candidates) - len(shown)}
    core_ids = {item["record_id"] for section in core for item in section["entries"]}
    core_ids.update(item["record_id"] for item in critical)
    usage = store.record_store.usage()
    saved = []
    records = store.record_store.list_records(status="" if history else "active", limit=5000)
    records = [record for record in records if record.record_id not in core_ids]
    records.sort(key=lambda record: (record.source_instant, record.record_id), reverse=True)
    for record in records[:SAVED_LIMIT]:
        recalls, reads, last_used = usage.get(record.record_id, (0, 0, ""))
        saved.append({
            "id": record.record_id, "summary": store.memory_summary(record), "content": record.content,
            "standing": record.metadata.get("standing") or "", "standing_shown": record.record_id in shown,
            "kind": record.kind, "status": record.status, "scope": str(record.metadata.get("scope") or "global"),
            "saved_by_astra": record.metadata.get("origin") == "memory_tool",
            "created_at": local_timestamp(record.last_confirmed_at),
            "valid_until": local_timestamp(record.valid_until),
            "supersedes": record.supersedes_id, "source_session": record.source_session_id,
            "uses": recalls + reads, "last_used_at": local_timestamp(last_used),
        })
    proposals = [{"id": item["id"], "action": item.get("action", ""), "summary": item.get("summary", ""),
                  "content": item.get("content", ""), "previous": item.get("previous", ""),
                  "memory_id": item.get("memory_id", ""), "reason": item.get("reason", ""),
                  **({"standing": item["standing"], "previous_standing": item.get("previous_standing", "")}
                     if item.get("action") == "standing" else {}),
                  "evidence": [{"date": evidence_date(ref), "text": ref.get("text", "")} for ref in item.get("evidence", [])]}
                 for item in store.record_store.proposals()]
    return {"core": core, "critical": critical, "standing_usage": standing_usage, "saved": saved, "proposals": proposals}


def apply(action: str, args: list[str]) -> str:
    """One change from the page; returns what changed, or raises ValueError."""
    from agent.cli.memory_commands import execute_memory_command

    store = MemoryStore()
    if action == "standing" and len(args) == 2:
        record_id, group = args
        if group not in (*memory.STANDING_GROUPS, "none"):
            raise ValueError("未知的常驻分组。")
        target = store.resolve_record(record_id, active_only=True)
        if target is not None and target.kind == "episode":
            raise ValueError("经历类记忆不能设为常驻。")
        try:
            store.set_standing(record_id, None if group == "none" else group, source="user")
        except StandingSectionFull as exc:
            workspace = (str(target.metadata.get("workspace_key") or "") if target and target.metadata.get("scope") == "project"
                         else memory.current_workspace_key())
            used = len(store.standing_block(workspace)[0])
            raise ValueError(f"常驻段已满（{used}/{memory.STANDING_SECTION_CHARS} 字），先取消或合并一些常驻记忆。") from exc
        return "已取消常驻" if group == "none" else f"已设为常驻（{memory.STANDING_LABELS[group]}）"
    if action == "core-add" and len(args) == 2 and args[0] in CORE_FILES:
        item = store.add_core(args[0], args[1], source="user")
        if item.get("standing"):
            return f"已记为常驻记忆 #{item['id']}：{item['content']}"
        return f"已记在 {CORE_FILES[args[0]]}：{item['content']}"
    if action == "core-edit" and len(args) == 3:
        item = store.replace_core(args[0], expected_content=args[1], content=args[2])
        return f"已修改：{item['content']}"
    if action == "core-remove" and len(args) == 1:
        if not store.remove_core(args[0]):
            raise ValueError("这条核心记忆已经不在了。")
        return "已删除这条核心记忆。"
    if action in {"forget", "correct", "accept", "dismiss"} and args:
        output, error = execute_memory_command(store, [action, *args], session_id="desktop-memory-page")
        if error:
            raise ValueError(error)
        return output
    raise ValueError("Unsupported memory change.")


def main(argv: list[str] | None = None) -> int:
    from pathlib import Path

    from agent.cli.environment import load_project_env

    load_project_env(Path(__file__).resolve().parents[2])
    arguments = sys.argv[1:] if argv is None else argv
    try:
        message = apply(arguments[0] if arguments else "", arguments[1:])
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, "message": message}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
