"""Shared parsing for /skills across CLI frontends."""

from pathlib import Path

from agent.runtime.instance_lock import InstanceAlreadyRunning
from agent.runtime.skill_health import format_health, health_report, mark_problem, note_use, resolve_problem
from agent.runtime.skills import BUILTIN_SKILL_NAMES, SkillStore


SKILLS_USAGE = (
    "Usage:\n"
    "  /skills\n"
    "  /skills health [name]\n  /skills health --preview [name ...]\n"
    "  /skills feedback <task-id>\n"
    "  /skills dormant|archive|broken|restore <name> [name ...]   # preview, then confirm\n"
    "  /skills flag <name> <note>\n  /skills resolve <name> <issue-id>\n"
    "  /skills show <name> [file]\n"
    "  /skills create [name] [description]   # draft together before saving\n"
    "  /skills create --template <name> <description>   # create an empty template\n"
    "  /skills create --template <name> <description> --now   # save and apply at an idle boundary\n"
    "  /guidance [status] | /guidance refresh --now"
)


def execute_skill_command(store: SkillStore, args: list[str], *, agent=None, busy: bool = False) -> tuple[str, str]:
    apply_now = "--now" in args
    args = [arg for arg in args if arg != "--now"]
    action = args[0].lower() if args else "list"
    try:
        if apply_now and (agent is None or action != "create"):
            return "", "Use /guidance refresh --now to apply saved guidance."
        if apply_now and busy:
            return "", "Finish or cancel the active task before saving and applying a skill."
        workspace = getattr(agent, "_source_tracking_workdir", Path.cwd)()
        if action == "feedback":
            from agent.runtime.skill_feedback import format_feedback, task_feedback

            tasks = getattr(agent, "task_store", None)
            if len(args) != 2:
                return "", SKILLS_USAGE
            if tasks is None:
                raise ValueError("Task persistence is disabled.")
            return format_feedback(task_feedback(tasks, store, args[1], workspace)), ""
        if action in {"dormant", "archive", "broken", "restore"}:
            from agent.runtime.skill_inventory import change_visibility

            names = getattr(getattr(agent, "tools", None), "tool_names", None)
            return change_visibility(store, workspace, action, args[1:], names), ""
        if action == "health":
            names = getattr(getattr(agent, "tools", None), "tool_names", None)
            task_db = getattr(getattr(agent, "task_store", None), "path", None)
            if args[1:2] == ["--preview"]:
                from agent.runtime.skill_inventory import preview

                return preview(store, workspace, names, args[2:], task_db), ""
            if len(args) > 2:
                return "", SKILLS_USAGE
            rows = health_report(store, workspace, names, task_db=task_db,
                                 only_name=args[1] if len(args) == 2 else "")
            if len(args) == 2 and not rows:
                raise ValueError("No visible installed skill with that name.")
            return format_health(rows), ""
        if action == "flag" and len(args) >= 3:
            issue = mark_problem(store, args[1], " ".join(args[2:]), workspace=workspace)
            return f"Recorded {args[1]} issue {issue}.", ""
        if action == "resolve" and len(args) == 3:
            resolve_problem(store, args[1], args[2], workspace)
            return f"Resolved {args[1]} issue {args[2]}.", ""
        if agent is not None:
            agent._ensure_session_guidance()
        if action in {"list", "status"}:
            items = store.list(workspace=workspace, management=True)
            if not items:
                return f"Skills directory: {store.root}\nNo local skills installed.", ""
            lines = [f"Local skills ({len(items)}):"]
            lines.extend(
                f"  [{item['origin']}] [{item['category']}] {item['name']} — {item['description']} ({item['files']} files)"
                + (f" [{item['visibility']}]" if item.get("visibility", "active") != "active" else "")
                + (" [broken]" if item.get("broken") else "")
                for item in items
            )
            lines.append("auto = model-maintained · user = user-added/protected · builtin = packaged rules.")
            lines.append("Preview visibility changes with /skills dormant|archive|broken|restore <name> [name ...].")
            if agent is not None:
                from .guidance_commands import format_guidance_status
                lines.append(format_guidance_status(agent.guidance_status()))
            return "\n".join(lines), ""
        if action == "show" and len(args) >= 2:
            body = store.view(args[1], args[2] if len(args) >= 3 else "SKILL.md", workspace=workspace, management=True)
            if args[1] not in BUILTIN_SKILL_NAMES:
                note_use(store, args[1], "read", workspace, file_path=args[2] if len(args) >= 3 else "SKILL.md", manual=True)
            return body, ""
        if action == "create" and len(args) >= 3:
            name = args[1]
            description = " ".join(args[2:]).strip()
            content = f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\n## When to use\n\nDescribe the reusable trigger.\n\n## Workflow\n\n1. Add the verified procedure.\n"
            result = store.create(name, content, category="user")
            notice = "Saved. Available in a new conversation; use /guidance refresh --now to apply here."
            if apply_now:
                from .guidance_commands import execute_guidance_command
                notice, error = execute_guidance_command(agent, ["refresh", "--now"])
                if error:
                    return "", error
            return f"Created user skill {result['name']} at {store.root / 'user' / result['name'] / 'SKILL.md'}. Excluded from /learn review.\n{notice}", ""
        return "", SKILLS_USAGE
    except InstanceAlreadyRunning:
        return "", "Skill maintenance is busy. Try again after it finishes."
    except (OSError, UnicodeError, ValueError) as exc:
        return "", str(exc)
