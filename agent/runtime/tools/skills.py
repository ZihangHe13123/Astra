"""Agent-facing tools for local procedural skills."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ..skills import BUILTIN_SKILL_NAMES, SkillStore
from ..skill_learning import LearnedSkills
from ..learning_evidence import evidence_messages
from .registry import ToolDef, ToolRegistry, approval_justification_schema

if TYPE_CHECKING:
    from ..learning import LearningStore


def register_skill_tools(
    registry: ToolRegistry, store: SkillStore, *,
    learning_getter: Callable[[], LearningStore] | None = None,
    session_id: Callable[[], str] = lambda: "default",
    messages: Callable[[], list[dict]] = lambda: [],
    workspace: Callable[[], Path] = Path.cwd,
) -> None:
    from ..skill_health import mark_problem, note_use

    def _list() -> str:
        return json.dumps({"skills": store.list(workspace=workspace())}, ensure_ascii=False, indent=2)

    def _view(name: str, file_path: str = "SKILL.md") -> str:
        normalized = store._validate_name(name)
        body = store.view(normalized, file_path)
        if normalized not in BUILTIN_SKILL_NAMES:
            note_use(store, normalized, "read", workspace())
        if file_path != "SKILL.md" or normalized in BUILTIN_SKILL_NAMES:
            return body
        try:
            changeable = LearnedSkills(store, recover=False).changeable(normalized, workspace=workspace())
        except Exception:  # noqa: BLE001
            changeable = False
        if changeable:
            line = (f"[技能 {normalized} · 模型维护] 发现错漏，在任务收尾前用 skill_manage（origin=auto）修改它；"
                    "改不了（手上没有这个工具，或写入被拒绝）时，在回复或报告里给出修订建议。")
        else:
            line = (f"[技能 {normalized} · 用户维护] 发现错漏就在回复或报告里给出修订建议：哪一段、改成什么、依据和怎么验证。"
                    "不要自己改，也不要另建一个技能代替它。")
        return f"{line}\n{body}"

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
    ) -> str:
        from ..learning import LearningStore
        from ..skill_provenance import automatic_names, read_learning_state

        name = store._validate_name(name)
        file_path = Path(file_path.replace("\\", "/")).as_posix()
        if action == "flag":
            issue = mark_problem(store, name, note, file_path=file_path, session=session_id(), workspace=workspace())
            return json.dumps({"name": name, "issue_id": issue, "status": "flagged"})
        if origin not in {"auto", "user"}:
            raise ValueError("Skill origin must be auto or user")
        # A skill keeps the origin it was created with. A refusal names the
        # origin that works for this skill, so the model does not have to guess.
        existing = next((item for item in store.list(workspace=workspace()) if item["name"] == name), None)
        learned = (name in automatic_names(read_learning_state(store.root))
                   or bool(existing and existing["origin"] == "auto"))
        if existing and existing["origin"] == "builtin":
            raise ValueError(f"Skill origins are fixed: {name} is a built-in skill and skill_manage cannot change it")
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
            if action == "create":
                result = store.create(name, content, category="user")
            elif action == "patch":
                result = store.patch(name, old_string, new_string, file_path)
            elif action == "write_file":
                result = store.write_file(name, file_path, content)
            else:
                raise ValueError("Unknown skill action")
            note_use(store, name, "write", workspace())
            return json.dumps({**result, "origin": "user", "notice": "User-added skill; excluded from /learn review."}, ensure_ascii=False)
        if action in {"patch", "write_file"} and not learned:
            if existing is not None:
                raise ValueError(
                    f"{name} is a user-owned skill (origin=user), which automatic learning (origin=auto) cannot "
                    "change. If the user asked for this edit, call again with origin=user; otherwise leave it as it is."
                )
            if store.read_allowed and store._existing_skill_dir(name) is None:
                raise ValueError(f"Skill not found: {name}. Create it with action=create, or check the name in the skill catalog.")
        mode = (learning_getter().mode() if learning_getter is not None
                else LearningStore(store.root.parent / "learning.db").mode())
        if mode == "off":
            raise ValueError("Learning is off; use /learn mode review to enable saving skills")
        sources = [{"role": item["role"], "excerpt": item["content"][-600:]}
                   for item in evidence_messages(messages())
                   if isinstance(item.get("content"), str)][-3:]
        result = LearnedSkills(store).manage(action, name, content=content, file_path=file_path,
                                             old_string=old_string, new_string=new_string,
                                             source={"session_id": session_id(), "excerpts": sources}, workspace=workspace())
        note_use(store, name, "write", workspace())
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
        description="List local procedural skills and their descriptions. Use before creating a new skill.",
        parameters={"type": "object", "properties": {}},
        fn=_list,
        risk="read",
        approval="never",
        idempotent=True,
        group="skills",
        # The same list is already in the prompt as <available-skills>; command
        # workflows and delegates keep it through their explicit allowlists.
        expose_by_default=False,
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
        description="Read SKILL.md or one supporting file from a local skill. Always read a target before patching it.",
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
        if args.get("action") != "flag" and not args.get("origin"):
            raise ValueError("origin is required for creating or changing a skill")
        if args.get("action") == "flag" and not str(args.get("note") or "").strip():
            raise ValueError("flag needs a concrete problem in note")

    registry.register(ToolDef(
        name="skill_manage",
        description=(
            "Save how to do a kind of task as a skill: steps, decision points, pitfalls with their reason, how to verify. "
            "The user's facts and the machine's current state (installed versions, paths, defaults) go to memory instead. "
            "Prefer patching a skill you read in this task, then the skill for the same kind of task, then its "
            "references/<topic>.md; create a skill only when none fits, named for the kind of task. "
            "origin=auto for your own lessons; origin=user only for a skill the user supplies or asks you to change. "
            "If the right skill cannot be changed now, give the user a concrete revision instead of creating another skill. "
            "Pass the origin the catalog shows; built-in skills cannot be changed. "
            "In your final reply, tell the user which skill you saved or changed and what changed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string", "enum": ["create", "patch", "write_file", "flag"],
                    "description": (
                        "create: a new skill from a complete SKILL.md. patch: replace one exact text in a skill file. "
                        "write_file: write a whole supporting file. flag: record a concrete problem for review."
                    ),
                },
                "name": {"type": "string", "description": "Lowercase letters, digits and hyphens."},
                "note": {"type": "string", "description": "For flag, describe the observed problem."},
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
