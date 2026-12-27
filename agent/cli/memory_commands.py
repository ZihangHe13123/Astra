"""Shared parsing for /memory across CLI frontends."""

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from agent.runtime.memory import MemoryStore
from agent.runtime.memory_records import MemoryRecord, local_timestamp
from agent.runtime.wiki.commands import USAGE as WIKI_USAGE

if TYPE_CHECKING:
    from agent.runtime.memory_proposals import ConsolidationScheduler
    from agent.runtime.memory_retainer import MemoryRetainer
    from agent.runtime.skills import SkillStore
    from agent.runtime.wiki.writer import WikiScheduler


CONSOLIDATION_USAGE = (
    "/memory consolidation [off|review|auto|now|model <key>|model none|"
    "allow <destination_id>|revoke|reasoning off|high|standing-review]"
)
RECENT_USAGE = "/memory recent [on|off]"
# Shown once, when the owner first speaks in the personal conversation.
RECENT_CHAT_NOTICE = (
    "个人对话和微信现在会互相附上最近 24 小时的聊天摘录，这样你在一边说过的事，Lyra 在另一边也知道。"
    "摘录会发给两边各自当前用的模型。不需要的话，用 /memory recent off 关闭。"
)
MEMORY_USAGE = (
    "Usage:\n"
    "  /memory\n"
    "  /memory diagnostics     # local counts only\n"
    "  /memory review [query]   # discuss evidence and proposed corrections\n"
    "  /memory remember <text>\n"
    "  /memory remember-user <text>\n"
    "  /memory working <temporary_constraints|open_questions|assumptions|turn_notes> <text>\n"
    "  /memory inspect [query|id]\n"
    "  /memory timeline <id>\n"
    "  /memory validate-core\n"
    "  /memory core migrate [apply]\n"
    "  /memory core restore [apply]\n"
    "  /memory why\n"
    "  /memory correct <id> <replacement text>\n"
    "  /memory forget <id>\n"
    "  /memory clear-working\n"
    "  /memory proposals        # changes proposed by consolidation\n"
    "  /memory accept <n|all>\n"
    "  /memory dismiss <n|all>\n"
    f"  {RECENT_USAGE}  # recent chat shared between the personal conversation and WeChat\n"
    f"  {CONSOLIDATION_USAGE}\n  {WIKI_USAGE}"
)


def _format_record(record: MemoryRecord) -> str:
    source = record.source_session_id or "(unknown)"
    tags = ", ".join(record.tags) if record.tags else "(none)"
    maturity = str(record.metadata.get("maturity", "legacy"))
    evidence = int(record.metadata.get("evidence_count", 1) or 1)
    last_seen = str(record.metadata.get("last_seen", record.last_confirmed_at))
    conflict = str(record.metadata.get("conflict_state", "none"))
    entity_key = str(record.metadata.get("entity_key", "")) or "(none)"
    return (
        f"#{record.record_id} [{record.status}/{record.kind}]\n"
        f"  content: {record.content}\n"
        f"  confidence: {record.confidence:.2f}; salience: {record.salience:.2f}\n"
        f"  lifecycle: maturity={maturity}; evidence={evidence}; conflict={conflict}\n"
        f"  last_seen: {local_timestamp(last_seen)}; entity_key: {entity_key}\n"
        f"  source: session={source}; message={record.source_message_id or '(unknown)'}\n"
        f"  created: {local_timestamp(record.created_at)}; valid_until: {local_timestamp(record.valid_until) or '(open)'}\n"
        f"  supersedes: {record.supersedes_id or '(none)'}; tags: {tags}"
    )


def _consolidation_command(
    store: MemoryStore, action: str, args: list[str], scheduler: "ConsolidationScheduler | None",
) -> tuple[str, str]:
    from agent.runtime.memory_proposals import accept_proposal, format_proposals

    pending = store.record_store.proposals()
    if action == "proposals":
        return format_proposals(pending), ""
    if action == "consolidation":
        from agent.cli.memory_consolidation_preferences import (
            allow_consolidation_egress, revoke_consolidation_egress, save_consolidation_model,
            save_memory_consolidation_mode, save_memory_consolidation_reasoning,
        )

        if scheduler is None:
            return "", "Memory consolidation runs in the desktop and terminal app."
        choice = args[0].lower() if args else "status"
        choice = "review" if choice == "on" else choice  # on meant review before auto existed
        if choice in {"off", "review", "auto"}:
            save_memory_consolidation_mode(choice)
            scheduler.mode = choice
        elif choice == "now":
            scheduler.request()
            return "A memory review starts at the next idle moment.", ""
        elif choice == "standing-review" and len(args) == 1:
            scheduler.request_standing_review()
            return "A standing review starts at the next idle moment.", ""
        elif choice == "model" and len(args) == 2:
            save_consolidation_model(args[1])
        elif choice == "reasoning" and len(args) == 2:
            save_memory_consolidation_reasoning(args[1])
        elif choice == "allow" and len(args) <= 2:
            message = allow_consolidation_egress(args[1] if len(args) == 2 else "")
            if message:
                return f"{message}\n{scheduler.status()}", ""
        elif choice == "revoke" and len(args) == 1:
            revoke_consolidation_egress()
        elif choice != "status":
            return "", f"Usage: {CONSOLIDATION_USAGE}"
        return scheduler.status(), ""
    wanted = {"all"} if args and args[0].lower() == "all" else {arg.upper().lstrip("P") for arg in args}
    chosen = [item for item in pending if "all" in wanted or str(item["id"]) in wanted]
    if not args or not chosen:
        return "", f"Usage: /memory {action} <n|all>; see /memory proposals"
    if action == "dismiss":
        dismissed, decided = [], []
        for item in chosen:
            if store.record_store.decide_proposal(item["id"], "dismissed"):
                dismissed.append(f"P{item['id']}")
            else:
                decided.append(f"P{item['id']} was already decided.")
        if dismissed:
            decided.insert(0, "Dismissed " + ", ".join(dismissed) + ".")
        return "\n".join(decided), ""
    results = []
    for item in chosen:
        try:
            results.append(accept_proposal(store, item, archive=scheduler.archive if scheduler is not None else None))
        except ValueError as exc:
            results.append(f"P{item['id']} was not applied: {exc}")
    return "\n".join(results), ""


def recent_chat_status() -> str:
    from agent.cli.memory_consolidation_preferences import load_recent_chat

    return "近况互看：" + ("已开启，个人对话和微信会互相附上最近 24 小时的聊天摘录。" if load_recent_chat()
                      else "已关闭，个人对话和微信不会互相附上聊天摘录。")


def _recent_command(args: list[str]) -> tuple[str, str]:
    from agent.cli.memory_consolidation_preferences import save_recent_chat

    choice = args[0].lower() if args else ""
    if len(args) > 1 or choice not in {"", "on", "off"}:
        return "", f"Usage: {RECENT_USAGE}"
    if choice:
        save_recent_chat(choice == "on")
    return recent_chat_status() + ("之前附过的摘录在你下次说话时作废。" if choice == "off" else ""), ""


def _core_migration_command(store: MemoryStore, args: list[str],
                            scheduler: "ConsolidationScheduler | None") -> tuple[str, str]:
    if args not in (["migrate"], ["migrate", "apply"], ["restore"], ["restore", "apply"]):
        return "", "Usage: /memory core migrate [apply] or /memory core restore [apply]"
    apply = len(args) == 2
    try:
        operation = store.migrate_core if args[0] == "migrate" else store.restore_core
        result = operation(apply=apply)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        # Filesystem and database exceptions may include paths or source text.
        return "", json.dumps({"status": "failed", "problems": [{"code": type(exc).__name__}]})
    fields = ("status", "resumed", "user", "memory", "user_chars", "memory_chars", "standing_chars_after",
              "visible", "files", "problems", "active", "backups_present", "changed_since_migration")
    output = json.dumps({key: result[key] for key in fields if key in result}, ensure_ascii=False)
    if apply and result["status"] == "migrated" and scheduler is not None:
        scheduler.request_standing_review()
        output += "\nA standing review starts at the next idle moment."
    return output, ""


def execute_memory_command(
    store: MemoryStore,
    args: list[str],
    *,
    session_id: str,
    retainer: "MemoryRetainer | None" = None,
    consolidation: "ConsolidationScheduler | None" = None,
    wiki: "WikiScheduler | None" = None,
    skill_store: "SkillStore | None" = None,
    workspace: Path | None = None,
) -> tuple[str, str]:
    action = args[0].lower() if args else "status"
    try:
        if action == "diagnostics":
            if len(args) != 1:
                return "", "Usage: /memory diagnostics"
            from .memory_diagnostics import describe
            return describe(store, skill_store, workspace), ""
        if action == "wiki":
            from agent.runtime.paths import sessions_dir
            from agent.runtime.session_recall import configured_session_recall_path
            from agent.runtime.wiki import commands
            from agent.runtime.wiki.writer import WikiScheduler
            if wiki is None:
                wiki = WikiScheduler(store.path, configured_session_recall_path(), sessions_dir())
            return commands.execute(wiki, args[1:])
        if action == "recent":
            return _recent_command(args[1:])
        if action == "core":
            return _core_migration_command(store, args[1:], consolidation)
        if action in {"status", "list"}:
            status = f"{store.status(session_id)}\n{recent_chat_status()}"
            return status + (f"\n{consolidation.status()}" if consolidation is not None else ""), ""
        if action in {"proposals", "accept", "dismiss", "consolidation"}:
            return _consolidation_command(store, action, args[1:], consolidation)
        if action == "inspect":
            query = " ".join(args[1:]).strip()
            if query and " " not in query:
                record = store.resolve_record(query)
                if record is not None:
                    return _format_record(record), ""
            records = store.recall_records(query, limit=20, include_core=True)
            if not records:
                return "No active structured memory records matched.", ""
            return "Structured memory records:\n" + "\n".join(_format_record(item) for item in records), ""
        if action == "timeline":
            if len(args) != 2:
                return "", MEMORY_USAGE
            return store.memory_timeline(args[1]), ""
        if action == "why":
            blocks = [
                "Automatic recall: only through the Context Index (/context-index why explains its last choice). "
                "With it off, no records are added to a turn; saved memories are listed in the always-visible "
                "index, and the model looks others up with memory(action=search)."
            ]
            retention = retainer.last_outcome(session_id) if retainer is not None else None
            if retention is not None:
                blocks.append(retention.format())
            return "\n\n".join(blocks), ""
        if action in {"import-core", "validate-core"}:
            result = store.import_core_markdown()
            return (
                f"Validated Core Markdown hard limits; total={result['total']} entries.",
                "",
            )
        if action in {"remember", "remember-user"}:
            content = " ".join(args[1:]).strip()
            if not content:
                return "", MEMORY_USAGE
            scope = "user" if action == "remember-user" else "memory"
            item = store.add_core(scope, content)
            label = "USER.md" if scope == "user" else "MEMORY.md"
            return f"Stored core {label} memory #{item['id']}: {item['content']}", ""
        if action == "forget":
            if len(args) < 2:
                return "", MEMORY_USAGE
            memory_id = args[1]
            core = store.resolve_core(memory_id)
            record = store.resolve_record(memory_id, active_only=True)
            if (
                core is not None
                and record is not None
                and core.get("record_id") != record.record_id
            ):
                return "", f"Memory id #{memory_id} matches both core and structured memory; use a longer id."
            if core is not None and store.remove_core(core["id"]):
                return f"Removed core memory #{core['id']}.", ""
            if record is not None:
                store.forget_record(record.record_id)
                return f"Forgot structured memory #{record.record_id}.", ""
            return "", f"Active memory #{memory_id} not found."
        if action == "correct":
            if len(args) < 3:
                return "", MEMORY_USAGE
            old = store.resolve_record(args[1], active_only=True)
            if old is None:
                return "", f"Active structured memory #{args[1]} not found."
            replacement = store.correct_record(
                old.record_id,
                content=" ".join(args[2:]),
                expected_content=old.content,
                retained_by="explicit-user-correction",
                source_session_id=session_id,
            )
            return (
                f"Corrected structured memory #{old.record_id}; replacement is "
                f"#{replacement.record_id}: {replacement.content}",
                "",
            )
        if action == "working":
            if len(args) < 3:
                return "", MEMORY_USAGE
            data = store.update_working(session_id, args[1], " ".join(args[2:]))
            return f"Updated working memory: {args[1]}={data[args[1]]}", ""
        if action == "clear-working":
            store.clear_working(session_id)
            return f"Cleared working memory for session {session_id}.", ""
        return "", MEMORY_USAGE
    except (OSError, RuntimeError, ValueError) as exc:
        return "", str(exc)
