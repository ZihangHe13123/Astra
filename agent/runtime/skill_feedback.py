"""Project the original task journal on demand. Never infer adoption from ordering."""

from __future__ import annotations

from pathlib import Path

from .learning_evidence import is_evidence_tool
from .skill_provenance import skill_scope
from .skills import SkillStore
from .task_store import TaskStore, tool_outcome


def task_feedback(tasks: TaskStore, store: SkillStore, run_id: str, workspace: Path | None = None, *, task=None) -> dict:
    """Keep reads, potential evidence, steering and task status at their own levels."""
    task = task or tasks.get_task(run_id)
    if not task or not store.can_read(workspace):
        return {}
    identity = skill_scope(store.root, workspace)
    scoped = False
    visible = {}
    reads, outcomes, steering = [], [], []
    seen = set()
    current = {}
    attempts = tasks.prior_tool_attempts(run_id) if any(s["attempt"] > 1 for s in task["steps"]) else {}
    for step in task["steps"]:
        step_id = step["id"]
        output = step["output"] if isinstance(step["output"], dict) else {}
        args = step["input"] if isinstance(step["input"], dict) else {}
        if step["kind"] == "llm":
            if "skill_scope" in args:
                if args["skill_scope"] != identity:
                    return {}
                scoped = True
            if args.get("user_steering"):
                steering.append({"step_id": step_id, "at": step["started_at"], "count": args["user_steering"]})
            stamps = args.get("skill_context", [])
            event = "context"
        elif step["kind"] == "tool" and step["name"] == "skill_view" and step["status"] == "completed":
            # Older results carry no reliable library or version. Never infer either from today's files.
            if "_skill_read" not in output:
                continue
            stamps = [output["_skill_read"]]
            event = "read"
        elif step["kind"] == "tool" and is_evidence_tool(step["name"]) and step["name"] not in {"tool_search", "call_tool"}:
            for receipt in [*attempts.get(step_id, []), tool_outcome(step)]:
                outcomes.append({"id": f"{step_id}:{receipt['attempt']}", "step_id": step_id,
                                 "tool": step["name"], **receipt})
            continue
        else:
            continue
        for stamp in stamps:
            if any(stamp.get(k) != v for k, v in identity.items()):
                return {}
            name = stamp["name"]
            if name not in visible:
                try:
                    store.view(name, workspace=workspace)
                except (OSError, ValueError):
                    visible[name] = False
                else:
                    visible[name] = True
            if not visible[name]:
                continue
            key = (name, stamp["file"])
            version = stamp.get("version")
            if event == "context" and current.get(key) == version:
                continue
            # cache_results=False permits a fresh permission check on redelivery.
            # The same original call and bytes still represent one observation.
            source = (output.get("id") or step_id, key, version)
            if source in seen:
                continue
            seen.add(source)
            current[key] = version
            reads.append({"id": f"{step_id}:{name}", "step_id": step_id, "event": event,
                          "at": step["started_at"] if event == "context" else step["finished_at"],
                          "name": name, "file": stamp["file"], "version": version,
                          "partial": "shown" in stamp, "adoption": "unknown"})
    if not reads and (not scoped or any(s["name"] == "skill_view" for s in task["steps"])):
        return {}
    return {**identity, "reply_ref": task["checkpoint"].get("reply_ref"), "run_id": run_id,
            "task_status": task["status"], "finished_at": task["finished_at"],
            "reads": reads, "steps": sorted(outcomes, key=lambda r: r["started_at"]), "steering": steering}


def format_feedback(facts: dict) -> str:
    if not facts:
        raise ValueError("No accessible skill receipts for that task in this workspace.")
    lines = [f"Task {facts['run_id']} · {facts['task_status']} · scope {facts['scope'][:12]}",
             "Skill versions · adoption unknown"]
    for read in facts["reads"]:
        lines.append(f"  {read['step_id']} · {read['event']} · {read['name']} · {read['file']} · "
                     f"{(read['version'] or 'unknown')[:12]}" + (" (partial)" if read["partial"] else ""))
    lines.append("Tool receipts · attribution unknown")
    for step in facts["steps"]:
        lines.append(f"  {step['id']} · {step['tool']} · {step['outcome']}"
                     + (f" · exit {step['exit_code']}" if "exit_code" in step else "")
                     + (f" · {step['error_code']}" if "error_code" in step else ""))
    for event in facts["steering"]:
        lines.append(f"  {event['step_id']} · user steering × {event['count']}")
    return "\n".join(lines)
