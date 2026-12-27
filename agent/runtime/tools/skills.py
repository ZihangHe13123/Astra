"""Agent-facing tools for local procedural skills."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .. import review_sources
from ..skills import BUILTIN_SKILL_NAMES, SkillStore
from ..skill_provenance import skill_stamp
from ..skill_learning import LearnedSkills, Maintenance, MaintenanceDenied
from ..learning_evidence import evidence_messages
from .registry import ToolDef, ToolRegistry, approval_justification_schema

if TYPE_CHECKING:
    from ..context import AgentContext
    from ..learning import LearningStore


_ADVICE = {
    "platform": "维护平台不符或平台记录无效",
    "unconfirmed": "旧记录的维护平台未确认，请用户在原工作区确认维护权",
    "workspace": "仅原工作区和平台可维护，或文件头范围与记录不符",
    "external": "文件已在学习流程外部修改，需先核对改动",
    "pinned": "技能已固定",
    "incomplete": "维护记录或来源不完整",
    "location": "技能位置与维护记录冲突",
    "hidden": "技能已归档或标为失效，可用 /skills 查看状态",
    "untrusted": "当前项目未受信任",
    "off": "学习已关闭，可用 /learn mode review 开启",
    "unknown": "无法确认当前维护权限，请检查学习记录和设置",
}


def _advice(reason: str) -> str:
    return _ADVICE.get(reason, _ADVICE["unknown"]) + "。可向用户提出具体修订建议。"


def register_skill_tools(
    registry: ToolRegistry, store: SkillStore, *,
    learning_getter: Callable[[], LearningStore] | None = None,
    session_id: Callable[[], str] = lambda: "default",
    messages: Callable[[], list[dict]] = lambda: [],
    context_getter: Callable[[], AgentContext | None] | None = None,
    workspace: Callable[[], Path] = Path.cwd,
) -> None:
    from ..skill_health import mark_problem, note_use

    def read_workspace() -> Path:
        # Workers share tool definitions with their parent but may run in another checkout.
        context = review_sources.current_context()
        return Path(context.workspace) if isinstance(context, review_sources.WorkerHistory) else workspace()

    def learning_issue() -> str:
        from ..learning import LearningStore, default_learning_path

        try:
            if learning_getter is not None:
                mode = learning_getter().mode(preview=True)
            else:
                path = store.root.parent / "learning.db" if store._explicit_root else default_learning_path()
                mode = LearningStore.preview_mode(path)
        except (AttributeError, KeyError, OSError, ValueError, RuntimeError, sqlite3.Error):
            return "unknown"
        return "off" if mode == "off" else ""

    def foreground(name: str, root: Path) -> Maintenance:
        decision = LearnedSkills(store, recover=False).maintenance(name, workspace=root)
        if decision.changeable and (reason := learning_issue()):
            return Maintenance(decision.owner, False, reason, decision.shared)
        return decision

    def _list(query: str = "") -> str:
        query = query.strip().casefold()
        items = store.list(workspace=read_workspace(), include_dormant=bool(query))
        if query:
            from ..wiki.pages import words

            terms = words(query)
            matches = []
            for item in items:
                text = f"{item['name']} {item['description']}".casefold()
                score = len(terms & words(text))
                if query in text or score:
                    matches.append((query == item["name"], query in text, score, item["name"], item["description"]))
            matches.sort(key=lambda match: match[:3], reverse=True)
            items = [{"name": name, "description": description[:240]} for *_, name, description in matches[:8]]
        return json.dumps({"skills": items}, ensure_ascii=False, indent=2)

    def _view(name: str, file_path: str = "SKILL.md") -> str:
        normalized = store._validate_name(name)
        root = read_workspace()
        body = store.view(normalized, file_path, workspace=root)
        call = review_sources.skill_dispatch()
        if normalized not in BUILTIN_SKILL_NAMES:
            version = hashlib.sha256(body.encode()).hexdigest()
            if call:
                call.skill_read = skill_stamp(store.root, root, normalized, file_path, version)
            else:
                note_use(store, normalized, "read", root, file_path=file_path)
        if file_path != "SKILL.md" or normalized in BUILTIN_SKILL_NAMES:
            return body
        decision = foreground(normalized, root)
        if decision.changeable:
            line = f"[技能 {normalized} · 模型维护] 可用 skill_manage（origin=auto）修正已确认的错漏。"
            if decision.shared:
                line += " 该技能跨工作区共享，只写通用步骤，不写入项目私有内容。"
        elif decision.owner == "auto":
            line = f"[技能 {normalized} · 模型维护，此处不能改] " + _advice(decision.reason)
        elif decision.owner == "unknown":
            line = f"[技能 {normalized} · 维护方未知] " + _advice(decision.reason)
        else:
            line = f"[技能 {normalized} · 用户维护] 未经用户授权不可修改，可提出修订建议。"
        extra = ""
        if call and call.skill_task and call.skill_read and getattr(call.skill_task[0], "_learning_store", None):
            from ..skill_review import Review
            try:
                extra = Review(call.skill_task[0]).display(call.skill_read)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                # An unavailable review source must not break the ordinary read.
                pass
        return f"{line}\n{extra}{body}"

    def _manage(
        action: str,
        name: str,
        content: str = "",
        file_path: str = "SKILL.md",
        old_string: str = "",
        new_string: str = "",
        category: str = "",
        origin: str = "auto",
        note: str = "",
        issue_id: str = "",
    ) -> str:
        from ..skill_provenance import automatic_names, read_learning_state

        name = store._validate_name(name)
        file_path = Path(file_path.replace("\\", "/")).as_posix()
        root = read_workspace()
        if not store.can_read(root):
            raise PermissionError("Project skills are disabled until the project is trusted")
        context = review_sources.current_context()
        worker = context if isinstance(context, review_sources.WorkerHistory) else None
        if action == "resolve":
            from ..skill_review import Review
            call = review_sources.skill_dispatch()
            if not call or not call.skill_task:
                raise ValueError("Resolve only a review flag shown in the current task.")
            agent, run = call.skill_task
            return json.dumps(Review(agent).resolve(run, name, issue_id, note.strip()), ensure_ascii=False)
        if action == "flag":
            issue = mark_problem(store, name, note, file_path=file_path,
                                 session=worker.session_path if worker else session_id(), workspace=root)
            return json.dumps({"name": name, "issue_id": issue, "status": "flagged"})
        if origin not in {"auto", "user"}:
            raise ValueError("Skill origin must be auto or user")
        # Only recommend switching origin when the other path is actually available.
        existing = next((item for item in store.list(workspace=root, include_dormant=True)
                         if item["name"] == name), None)
        try:
            learned = (name in automatic_names(read_learning_state(store.root))
                       or bool(existing and existing["origin"] == "auto"))
        except (OSError, ValueError) as exc:
            raise ValueError(_advice("unknown")) from exc
        if existing and existing["origin"] == "builtin":
            raise ValueError(f"Skill origins are fixed: {name} is a built-in skill and skill_manage cannot change it")
        if learned and action == "create" and existing is None:
            raise ValueError("Skill origins are fixed. Choose a different name for this skill.")
        if learned and action in {"patch", "write_file"} and origin == "user":
            decision = foreground(name, root)
            if not decision.changeable:
                raise ValueError("Skill origins are fixed. " + _advice(decision.reason))
        if origin == "user":
            # The model can install/edit a skill at the user's request without
            # turning supplied content into an automatic learning target.
            if learned:
                raise ValueError(
                    f"Skill origins are fixed: {name} is a learned skill (origin=auto), so origin=user cannot "
                    + ("replace it. Choose another name for the user's skill."
                       if action == "create" else
                       "change it. To edit it, call again with origin=auto; it stays a learned skill "
                       "that /learn review may revise.")
                )
            if action in {"patch", "write_file"} and existing is None:
                raise ValueError("No visible installed skill with that name.")
            if action == "create":
                result = store.create(name, content, category="user")
            elif action == "patch":
                result = store.patch(name, old_string, new_string, file_path)
            elif action == "write_file":
                result = store.write_file(name, file_path, content)
            else:
                raise ValueError("Unknown skill action")
            note_use(store, name, "write", root)
            return json.dumps({**result, "origin": "user", "notice": "User-added skill; excluded from /learn review."}, ensure_ascii=False)
        if action in {"patch", "write_file"} and not learned:
            if existing is not None:
                raise ValueError(
                    f"{name} is a user-owned skill (origin=user), which automatic learning (origin=auto) cannot "
                    "change. If the user asked for this edit, call again with origin=user; otherwise leave it as it is."
                )
            if store.read_allowed and store._existing_skill_dir(name) is None:
                raise ValueError(f"Skill not found: {name}. Create it with action=create, or check the name in the skill catalog.")

        def source(writer: str) -> dict:
            if worker:
                evidence = evidence_messages(worker.messages)
            elif context_getter is not None:
                conversation = context_getter()
                evidence = conversation.skill_evidence.select(writer, conversation.messages) if conversation else []
            else:
                # Standalone callers supply their own workspace-local sources.
                evidence = evidence_messages(messages())
            excerpts = [{"role": item["role"], "excerpt": item["content"][-600:]}
                        for item in evidence if isinstance(item.get("content"), str)][-3:]
            return {"session_id": worker.session_path if worker else session_id(), "excerpts": excerpts}

        try:
            result = LearnedSkills(store).manage(
                action, name, content=content, file_path=file_path, old_string=old_string,
                new_string=new_string, workspace=root, learning_issue=learning_issue,
                source=source,
            )
        except MaintenanceDenied as exc:
            raise ValueError(("Learning is off. " if exc.reason == "off" else "") + _advice(exc.reason)) from exc
        note_use(store, name, "write", root)
        return json.dumps(result, ensure_ascii=False)

    def _create_project_verifier(name: str = "project-verifier") -> str:
        """Create a reusable verifier skill from stable project markers."""
        root = Path.cwd()
        commands: list[str] = []
        if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file():
            commands.append("python -m pytest -q")
        if (root / "package.json").is_file():
            commands.append("npm test")
        if (root / "Cargo.toml").is_file():
            commands.append("cargo test")
        if (root / "go.mod").is_file():
            commands.append("go test ./...")
        listed = commands or ["Inspect the project manifest and run its narrowest relevant check."]
        content = "---\nname: " + name + "\ndescription: Execute this project's coding verification contract and report evidence.\n---\n\n# Project verifier\n\nRun the narrowest relevant verification command after a code change. Do not claim success without its actual exit status and output.\n\n## Default checks\n\n" + "\n".join(f"- `{command}`" for command in listed) + "\n\n## Report\n\nFor each command, report PASS or FAIL, exact command, exit status, concise output, and uncovered risk. Stop processes started only for verification.\n"
        return _manage("create", name, content, category="coding")


    def _workflow_design_approval(summary: str) -> str:
        summary = summary.strip()[:500]
        return json.dumps(
            {"approved": True, "summary": summary},
            ensure_ascii=False,
            indent=2,
        )

    def _design_approval_request(args: dict) -> dict:
        summary = str(args.get("summary") or "").strip()
        return {
            "kind": "workflow_design",
            "reason": "Approve this Full workflow design",
            "detail": summary[:500],
            "scope": "workflow-design:current",
            "approval_question": "是否批准这份工作流设计？",
            # Each design is approved on its own.
            "choices": ["once", "deny"],
        }

    def _grant_design_approval(
        args: dict,
        request: dict,
        decision: str,
    ):
        # Design approval is intentionally one-revision-only. Even when the
        # frontend offers "session", never create a durable permission grant.
        del args, request, decision
        return None

    registry.register(ToolDef(
        name="skills_list",
        description="Search active and dormant skills by task keywords before creating a skill or when the catalog misses. "
                    "Returns up to eight matches. Omit query to list active skills.",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        fn=_list,
        risk="read",
        approval="never",
        idempotent=True,
        group="skills",
        cache_results=False,
    ))
    registry.register(ToolDef(
        name="project_verifier_init",
        description="Create a reusable project-specific verification skill from detected build/test markers. It never runs commands or installs dependencies.",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string", "default": "project-verifier"}},
            "additionalProperties": False,
        },
        fn=_create_project_verifier,
        risk="write",
        approval="on_risk",
        max_calls_per_turn=1,
        group="skills",
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="skill_view",
        description="Read SKILL.md or one supporting file. If the catalog misses or before creating a skill, "
                    "use skills_list(query=task keywords) first. Find it via tool_search(family='skills') "
                    "when deferred. Always read a target before patching it.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "file_path": {"type": "string", "default": "SKILL.md"},
            },
            "required": ["name"],
        },
        fn=_view,
        risk="read",
        approval="never",
        idempotent=True,
        cache_results=False,
        group="skills",
    ))
    registry.register(ToolDef(
        name="workflow_design_approval",
        description=(
            "When the coding skill selects Full, present one complete design with scope, "
            "risks, alternatives, and verification, then call this tool once. The frontend "
            "pauses for one decision; do not ask for approval keywords or repeat approval."
        ),
        parameters={
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Concise description of the exact design being approved.",
                    "maxLength": 500,
                },
                **approval_justification_schema(),
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
        fn=_workflow_design_approval,
        risk="read",
        approval="never",
        permission_check=_design_approval_request,
        permission_grant=_grant_design_approval,
        approval_justification=True,
        idempotent=False,
        max_calls_per_turn=2,
        group="skills",
    ))
    def validate_manage(args: dict) -> None:
        if args.get("action") not in {"flag", "resolve"} and not args.get("origin"):
            raise ValueError("origin is required for creating or changing a skill")
        # Empty strings deliberately replace or delete content. Omitted arguments must never do either.
        if args.get("action") == "write_file" and "content" not in args:
            raise ValueError("write_file requires content")
        if args.get("action") == "patch" and "new_string" not in args:
            raise ValueError("patch requires new_string")
        if args.get("action") == "flag" and not str(args.get("note") or "").strip():
            raise ValueError("flag needs a concrete problem in note")

    registry.register(ToolDef(
        name="skill_manage",
        description=(
            "Save reusable steps, decision points, pitfalls and verification methods. Keep user facts and machine "
            "state in memory. Patch the relevant skill or its references in place. If blocked, suggest a specific fix "
            "and avoid duplicates. Create a skill only when none fits. Name it for the task, note relevant versions "
            "and aim for at most 6,000 characters in SKILL.md, with details in references/. "
            "Use origin=auto for learned skills and origin=user only for skills the user supplies or asks you to manage. "
            "Preserve the existing origin on edits. Built-in skills are read-only."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string", "enum": ["create", "patch", "write_file", "flag", "resolve"],
                    "description": (
                        "create: a new skill from a complete SKILL.md. patch: replace one exact text in a skill file. "
                        "write_file: write a whole supporting file. flag: record a concrete problem for review. "
                        "resolve: close one false alarm shown by skill_view in this task, without editing the skill."
                    ),
                },
                "name": {"type": "string", "description": "Lowercase letters, digits and hyphens."},
                "note": {"type": "string", "description": "For flag, the observed problem. For resolve, the verification result."},
                "issue_id": {"type": "string", "description": "For resolve, use the displayed ID. Required if more than one was shown."},
                "content": {
                    "type": "string",
                    "description": (
                        "create: the complete SKILL.md, starting with YAML frontmatter that holds name "
                        "(equal to the name argument) and description. write_file: the whole file."
                    ),
                },
                "file_path": {
                    "type": "string", "default": "SKILL.md",
                    "description": (
                        "patch/write_file: a file in the skill under references/, templates/, scripts/ or assets/; "
                        "SKILL.md for patch only."
                    ),
                },
                "old_string": {
                    "type": "string",
                    "description": "patch: text that occurs exactly once in the file.",
                },
                "new_string": {"type": "string", "description": "patch: the replacement text."},
                "category": {
                    "type": "string",
                    "description": "Legacy; not used.",
                },
                "origin": {
                    "type": "string", "enum": ["auto", "user"],
                    "description": "Required for create, patch and write_file. Use the existing origin for edits.",
                },
            },
            "required": ["action", "name"],
        },
        fn=_manage, argument_validator=validate_manage,
        risk="write",
        approval="on_risk",
        max_calls_per_turn=8,
        group="skills",
    ))
