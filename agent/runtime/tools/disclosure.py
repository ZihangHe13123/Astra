"""Which tools every request carries, and how the others are found and called (specs/tool-disclosure.md).

By default (``ASTRA_TOOL_DISCLOSURE=deferred``) a conversation is sent a small core set plus ``tool_search`` and
``call_tool``. Every other default tool stays registered and runs as before, but its schema reaches the model
only inside a ``tool_search`` result, and the model calls it through ``call_tool``. The tools array of a
conversation therefore never changes, so the provider's cached prefix survives a tool being needed late.
``full`` sends every default tool, as before, and neither dispatch tool.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .registry import ToolDef, ToolRegistry

DISCLOSURE_ENV = "ASTRA_TOOL_DISCLOSURE"
SEARCH_TOOL = "tool_search"
CALL_TOOL = "call_tool"
DISPATCH_TOOLS = frozenset({SEARCH_TOOL, CALL_TOOL})
CODE_CONTROLS = frozenset({"code_wait", "code_cancel"})
# The line a tool_search result (or a refused call_tool) starts with; the conversation's loaded set is
# read back from these lines, so it follows restores, branches and compaction without state of its own.
LOADED_PREFIX = "Loaded tools: "
SEARCH_LIMIT = 20

# Measured on 2026-10-27 (specs/tool-disclosure.md §3): what most conversations use. ``run_code`` and
# ``read_image_tiles`` are filtered by their own rules (Code Mode, the vision-tile preference), so they
# are never deferred either. skill_manage joined in December 2026: while it was deferred, models saved
# their lessons to memory, which is always at hand.
CORE_TOOLS = frozenset({
    "read_file", "write_file", "edit_file", "apply_patch", "search_text", "search_files", "stat_file",
    "execute_shell", "execute_python", "process_poll", "process_read", "process_cancel", "process_list",
    "ask_user_question", "plan_update", "goal", "memory", "skill_view", "skill_manage", "session_search", "activity_search",
    "context_open", "search_web", "web_extract", "fetch_url", "read_image", "current_time", "delegate_task",
    "delegate_send",
    "run_code", *CODE_CONTROLS, "read_image_tiles",
})
# Tools that joined CORE_TOOLS after applied tool lists began to record their core set. A list applied
# before that predates them, so they stay deferred there and are found with tool_search as before.
LATER_CORE = frozenset({"skill_manage"})
_TOOL_SEARCH_CONTEXT: ContextVar[tuple[frozenset[str], bool] | None] = ContextVar("tool_search_context", default=None)


def disclosure_mode() -> str:
    return "full" if os.getenv(DISCLOSURE_ENV, "").strip().lower() == "full" else "deferred"


def _prefixed(*prefixes: str, names: Iterable[str] = ()) -> Callable[[str], bool]:
    exact = frozenset(names)
    return lambda name: name in exact or name.startswith(prefixes)


# One catalog line per family, in this order: an id the model passes to tool_search, and what it is for.
FAMILIES: tuple[tuple[str, str, Callable[[str], bool]], ...] = (
    ("browser", "drive the user's browser: open, read, click, fill and upload on web pages", _prefixed("browser_")),
    ("computer", "operate apps and windows on this Mac: look, click, type, take over", _prefixed("computer_")),
    ("git", "repository status, diffs, commits, branches and push", _prefixed("git_")),
    ("dependencies", "Native offline npm and Python installation from package-lock.json or uv.lock",
     _prefixed(names=("native_dependencies",))),
    ("local_dev", "Native loopback previews for built sites and one local development API request",
     _prefixed(names=("native_preview", "native_local_http"))),
    ("public_api", "one approved public HTTPS API request in Native", _prefixed(names=("native_public_http",))),
    ("subagents", "wait for, list, read and stop this conversation's subagents",
     _prefixed("delegate_")),
    ("documents", "write, edit, check and export Word/PDF documents written in Markdown", _prefixed("doc_")),
    ("canvas", "slide decks and documents shown beside the conversation: make one, look at a slide, export a deck",
     _prefixed(names=("canvas", "canvas_look"))),
    ("schedule", "scheduled jobs and reminders, and wake-ups of this conversation",
     _prefixed(names=("jobs", "schedule_wakeup", "wakeup_status", "cancel_wakeup", "report_wakeup"))),
    ("calendar", "the user's calendar and reminders", _prefixed(names=("calendar",))),
    ("mail", "the user's mailbox", _prefixed(names=("mail",))),
    ("peers", "other Astra conversations and machines: list them, hand them tasks, report on a task",
     _prefixed("peer_")),
    ("skills", "search active and dormant skills, review learned skills, approve a workflow design",
     _prefixed("skill_", names=("skills_list", "workflow_design_approval"))),
    ("memory", "inspect, correct or forget saved memories", _prefixed("memory_", "hindsight_")),
    ("images", "search the web for images; read an image file's metadata",
     _prefixed(names=("search_images", "read_search_images", "inspect_image_metadata"))),
    ("channel", "send a file into the current WeChat or QQ chat", _prefixed("channel_")),
    ("session", "hand this conversation over; inspect the indexed context",
     _prefixed(names=("session_handoff", "context_inspect"))),
    ("system", "restart Astra, runtime diagnostics, load the workspace's Python dependencies",
     _prefixed(names=("request_restart", "runtime_diagnostics", "load_workspace_dependencies"))),
)

# Search vocabulary stays out of the provider's frozen tool descriptions.
_FAMILY_KEYWORDS = {
    "browser": ("浏览器", "网页操作"),
    "computer": ("电脑操作", "桌面操作", "窗口"),
    "git": ("版本控制", "提交", "分支"),
    "dependencies": ("安装依赖", "依赖缓存", "离线安装", "下载依赖", "wheel", "npm ci", "uv sync"),
    "local_dev": ("本地预览", "本机预览", "前后端联调", "本地接口", "本机接口", "localhost", "vite", "react"),
    "public_api": ("公网请求", "公网接口", "外部接口", "外网请求", "外部api", "公网api"),
    "subagents": ("子代理", "子任务"),
    "documents": ("文档", "文稿"),
    "canvas": ("画布", "幻灯片", "演示文稿"),
    "schedule": ("定时", "定时提醒", "计划任务", "唤醒"),
    "calendar": ("日历", "日程", "提醒事项"),
    "mail": ("邮件", "邮箱"),
    "peers": ("同伴", "其他会话"),
    "skills": ("技能",),
    "memory": ("记忆",),
    "images": ("图片", "图像"),
    "channel": ("微信", "qq", "渠道"),
    "session": ("会话交接", "上下文"),
    "system": ("系统诊断", "运行环境"),
}


def family_of(name: str) -> str:
    if name.startswith("mcp__"):
        return "mcp:" + name.split("__")[1]
    for family, _, matches in FAMILIES:
        if matches(name):
            return family
    return "other"


def _families(tools: Iterable[ToolDef]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for tool in tools:
        found.setdefault(family_of(tool.name), []).append(tool.name)
    return {family: sorted(names) for family, names in found.items()}


def catalog(tools: Iterable[ToolDef]) -> tuple[str, list[str]]:
    """The catalog lines tool_search's description carries, and the family ids in that order."""
    found = _families(tools)
    purposes = {family: purpose for family, purpose, _ in FAMILIES}
    if found.get("images") == ["inspect_image_metadata"]:
        purposes["images"] = "read an image file's generation metadata"
    if "load_workspace_dependencies" not in found.get("system", ()):
        purposes["system"] = "Astra runtime diagnostics and session lifecycle controls"
    order = [family for family, _, _ in FAMILIES if family in found]
    order += sorted(family for family in found if family.startswith("mcp:"))
    order += ["other"] if "other" in found else []
    lines = []
    for family in order:
        if family.startswith("mcp:"):
            purpose = f"tools of the {family[4:]} MCP server"
        else:
            purpose = purposes.get(family) or "other tools: " + ", ".join(found[family])
        lines.append(f"- {family}: {purpose}")
    return "\n".join(lines), order


SEARCH_DESCRIPTION = (
    "Load tools that are not in your tool list. They are grouped by family below; load what the task "
    "needs (a whole family, exact names, or a keyword search) and you get each tool's full definition. "
    "Then call a loaded tool with call_tool. Load before you call; a tool loaded earlier in this "
    "conversation needs no new search unless the conversation was compacted.\nFamilies:\n"
)
CALL_DESCRIPTION = (
    "Call a tool that tool_search loaded: name is the tool's name, arguments its arguments as the "
    "definition describes them. Approvals and results are the same as for any other tool."
)


def tool_schema(tool: ToolDef) -> dict:
    return {"name": tool.name, "description": tool.description, "parameters": tool.parameters}


class DisclosureResult(str):
    """An internal disclosure receipt; remote tool text cannot construct this value."""

    names: tuple[str, ...]

    def __new__(cls, text: str, names: tuple[str, ...]):
        result = super().__new__(cls, text)
        result.names = names
        return result

    def __reduce__(self):
        return type(self), (str(self), self.names)


def loaded_result(tools: list[ToolDef], note: str = "") -> DisclosureResult:
    """A result that hands the model these definitions; its first line marks them as loaded."""
    lines = [LOADED_PREFIX + ", ".join(tool.name for tool in tools)]
    if note:
        lines.append(note)
    lines.append('Call them with call_tool(name="<tool>", arguments={...}). Definitions:')
    lines += [json.dumps(tool_schema(tool), ensure_ascii=False, separators=(",", ":")) for tool in tools]
    return DisclosureResult("\n".join(lines), tuple(tool.name for tool in tools))


def loaded_names(text: str) -> set[str]:
    """The tools a tool_search or call_tool result handed over, from its marker line."""
    names: set[str] = set()
    for line in re.findall(rf"^{re.escape(LOADED_PREFIX)}([^\n]*)$", text or "", flags=re.MULTILINE):
        names.update(item.strip() for item in line.split(",") if item.strip())
    return names


def search(deferred: list[ToolDef], *, family: str = "", names: Iterable[str] = (), query: str = "") -> list[ToolDef]:
    """Deferred tools by family, by exact name, or by keywords over their names and descriptions."""
    by_name = {tool.name: tool for tool in deferred}
    chosen: dict[str, ToolDef] = {}
    for name in names:
        if name in by_name:
            chosen[name] = by_name[name]
    normalized = (query or "").casefold()
    words = [word for word in re.split(r"[\s,;/]+", normalized) if word]
    if words:
        matched_families = {family for family, aliases in _FAMILY_KEYWORDS.items()
                            if any(alias in normalized for alias in aliases)}
        scored = []
        for tool in deferred:
            tool_family = family_of(tool.name)
            haystack = f"{tool.name} {tool_family} {tool.description}".lower()
            score = sum(3 if word in tool.name.lower() else 1 for word in words if word in haystack)
            if tool_family in matched_families:
                score += 3
            if score:
                scored.append((-score, tool.name, tool))
        for _, _, tool in sorted(scored):
            chosen.setdefault(tool.name, tool)
    if family:
        for tool in deferred:
            if family_of(tool.name) == family:
                chosen.setdefault(tool.name, tool)
    return list(chosen.values())


@contextmanager
def tool_search_context(sent_names: frozenset[str]):
    token = _TOOL_SEARCH_CONTEXT.set((sent_names, "run_code" in sent_names))
    try:
        yield
    finally:
        _TOOL_SEARCH_CONTEXT.reset(token)


def run_code_only_tool(registry: ToolRegistry, name: str, sent_names: set[str] | frozenset[str]) -> ToolDef | None:
    if name in sent_names or name == "run_code" or name in CODE_CONTROLS or registry.is_deferred(name):
        return None
    tool = registry.get(name)
    return tool if (tool is not None and tool.expose_by_default and tool.discoverable and tool.group != "image") else None


def register_dispatch_tools(registry: ToolRegistry) -> None:
    """tool_search and call_tool; the registry sends them only when disclosure is ``deferred``."""
    from agent.runtime.tool_failure import ToolFailure

    from .registry import ToolDef

    def tool_search(family: str = "", names: list[str] | None = None, query: str = "",
                    offset: int = 0) -> str | ToolFailure:
        requested = [str(name).strip() for name in (names or []) if str(name).strip()]
        if not (family or requested or (query or "").strip()):
            return ToolFailure(code="invalid_arguments", retryable=True,
                               message="Give a family, names or a query.")
        deferred = registry.deferred_tools()
        if offset < 0:
            return ToolFailure(code="invalid_arguments", message="offset must be nonnegative.", retryable=True)
        matches = search(deferred, family=family.strip(), names=requested, query=query)
        limit = SEARCH_LIMIT if requested or family else 8
        found = matches[offset:offset + limit]
        deferred_names = {tool.name for tool in deferred}
        sent_names, has_run_code = _TOOL_SEARCH_CONTEXT.get() or (None, False)
        sent, missing, in_run_code = [], [], []
        for name in requested:
            if name in deferred_names:
                continue
            tool = registry.get(name)
            if tool is None or not tool.discoverable:
                missing.append(name)
            elif (sent_names is None or name in sent_names) and tool.expose_by_default and not registry.is_deferred(name):
                sent.append(name)
            elif has_run_code and sent_names is not None and (tool := run_code_only_tool(registry, name, sent_names)):
                in_run_code.append(tool)
            else:
                missing.append(name)
        parts = []
        if offset and not found and matches:
            parts.append(f"Only {len(matches)} matches. Start again at offset 0")
        if offset + len(found) < len(matches):
            parts.append(f"{len(matches)} matches. For the next definitions, repeat the search with offset={offset + len(found)}")
        if sent:
            parts.append(f"already in your tool list, call directly: {', '.join(sent)}")
        if missing:
            parts.append(f"no such tool to load: {', '.join(missing)}")
        if in_run_code:
            names_inside = ", ".join(tool.name for tool in in_run_code)
            parts.append(f"available inside run_code as await tools.<name>(...): {names_inside}")
            definitions = "\n".join([
                "run_code-only definitions:",
                *(json.dumps(tool_schema(tool), ensure_ascii=False, separators=(",", ":")) for tool in in_run_code),
            ])
            note = "; ".join(parts)
            if not found:
                return f"{note}. Direct calls and call_tool do not run these tools.\n{definitions}"
            disclosure = loaded_result(found, note)
            return DisclosureResult(f"{disclosure}\n{definitions}", disclosure.names)
        note = "; ".join(parts)
        if not found:
            families = ", ".join(catalog(deferred)[1])
            return ToolFailure(code="not_found", retryable=True,
                               message=(note + ". " if note else "") + f"Nothing matched. Families: {families}.")
        return loaded_result(found, note)

    def call_tool(name: str, arguments: dict | None = None) -> ToolFailure:
        # The tool loop runs the named tool in this call's place; reaching here means no loop did.
        return ToolFailure(code="unavailable", retryable=False,
                           message="call_tool only works inside a conversation's tool loop.")

    registry.register(ToolDef(
        name=SEARCH_TOOL,
        description=SEARCH_DESCRIPTION,
        parameters={
            "type": "object",
            "properties": {
                "family": {"type": "string", "description": "A family from the list, to load all of its tools."},
                "names": {"type": "array", "items": {"type": "string"}, "description": "Exact tool names to load."},
                "query": {"type": "string", "description": "Keywords, when you do not know the family or names."},
                "offset": {"type": "integer", "minimum": 0, "description": "Start at the next offset given by an earlier search."},
            },
            "additionalProperties": False,
        },
        fn=tool_search,
        sandboxed=True,
        idempotent=True,
        cache_results=False,  # Availability follows this turn and connected MCP servers.
        timeout=10.0,
        # Twenty definitions can run to tens of thousands of characters; they are useless cut short.
        max_inline_chars=80_000,
    ))
    registry.register(ToolDef(
        name=CALL_TOOL,
        description=CALL_DESCRIPTION,
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The loaded tool's name."},
                "arguments": {"type": "object", "description": "Its arguments."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        fn=call_tool,
        sandboxed=True,
        timeout=5.0,
    ))
