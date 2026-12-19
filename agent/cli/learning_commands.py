"""User-triggered skill curation; the old candidate queue is retired."""

import asyncio
import json
from pathlib import Path

from agent.runtime.async_io import durable_io
from agent.runtime.learning import LearningStore
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skill_provenance import automatic_names
from agent.runtime.skills import SkillStore
from agent.runtime.skill_health import health_report

LEARN_USAGE = """Usage:
  /learn                       # direct-learning status
  /learn review [skill-name]   # discuss improvements, then choose edits and verification
  /learn background             # opt in to idle review or check its model, destination and budget
  /learn migrate               # import old automatic summaries; retain observations as history
  /learn history [run-id]       # changes and reasons
  /learn undo <run-id> [skill]  # restore a whole change or one independent rewrite
  /learn mode <off|review>      # disable/enable direct skill saving
"""

RETIRED_ACTIONS = {
    "legacy", "pending", "list", "show", "reject", "rollback", "summarize", "remember",
    "repair", "repair-all", "repair_all", "approve", "approve-all", "approve_all",
}


async def execute_learning_command(store: LearningStore, skills: SkillStore, args: list[str], *, agent=None) -> tuple[str, str]:
    action = args[0].lower() if args else "status"
    try:
        if action == "background":
            from agent.runtime.skill_review import Review
            if getattr(agent, "task_store", None) is None:
                return "", "Skill review requires task persistence."
            return await durable_io(Review(agent).command, args[1:]), ""
        learned = LearnedSkills(skills)
        if action == "status":
            state = await durable_io(learned._state)
            rows = await durable_io(health_report, skills, getattr(agent, "_source_tracking_workdir", Path.cwd)(),
                                    getattr(getattr(agent, "tools", None), "tool_names", None),
                                    task_db=getattr(getattr(agent, "task_store", None), "path", None))
            migrated = state.get("legacy_migrations", {})
            pending = await durable_io(store.list, "pending", 10_000)
            return (f"Direct skill learning: {store.mode()}\n"
                    f"Learned skills: {len(automatic_names(state))}\n"
                    f"Skill health: {sum(bool(r['issues']) for r in rows)} of {len(rows)} have findings (/skills health).\n"
                    "Review scope: automatic summaries only; user-added and built-in skills are excluded.\n"
                    "Manual review: /learn review. Idle review and permissions: /learn background.\n"
                    f"Last review: {json.dumps(state['last_review'], ensure_ascii=False)}\n"
                    f"Legacy migration: {sum(item.get('destination') == 'auto' for item in migrated.values())} imported, "
                    f"{sum(item.get('destination') == 'history' for item in migrated.values())} history-only, "
                    f"{sum(row['id'] not in migrated for row in pending)} not yet migrated (/learn migrate). "
                    "Old candidates stay searchable as history through session_search (source_type=learning).", "")
        if action == "migrate" and len(args) == 1:
            from agent.runtime.skill_migration import format_migration, migrate_legacy

            result = await durable_io(migrate_legacy, store, learned)
            return format_migration(result), ""
        if action == "review" and len(args) == 1:
            return "", "Review now starts a conversation. Use /learn review in the active chat; no changes applied."
        if action == "history" and len(args) <= 2:
            workspace = getattr(agent, "_source_tracking_workdir", Path.cwd)()
            records = await durable_io(learned.history, args[1] if len(args) == 2 else "", workspace=workspace)
            public = [{key: item[key] for key in ("id", "time", "kind", "status", "actions", "source")}
                      for item in records]
            return json.dumps(public, ensure_ascii=False, indent=2) if public else "No skill learning changes yet.", ""
        if action == "undo" and len(args) in (2, 3):
            name = args[2] if len(args) == 3 else ""
            workspace = getattr(agent, "_source_tracking_workdir", Path.cwd)()
            result = await durable_io(learned.undo, args[1], name, workspace=workspace)
            return f"Restored {name or 'changes'} from {args[1]}. Record: {result['id']}", ""
        if action == "mode" and len(args) == 2:
            mode = store.set_mode(args[1])
            background = ""
            if getattr(agent, "task_store", None) is not None:
                from agent.runtime.skill_review import Review
                state = await durable_io(Review(agent).state)
                background = f" Background: {state.get('mode', 'off')}" + (" (paused)." if mode == "off" else ".")
            return f"Direct skill learning: {mode}.{background} Manual /learn review remains available.", ""
        if action in RETIRED_ACTIONS:
            return "", ("The old candidate queue is retired. /learn review checks learned skills, /learn migrate "
                        "imports candidates not yet migrated, and session_search (source_type=learning) finds them as history.")
        return "", LEARN_USAGE
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return "", str(exc)
