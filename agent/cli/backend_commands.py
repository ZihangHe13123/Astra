"""Slash-command handlers for the direct CLI and the GUI/TUI backend."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from typing import TYPE_CHECKING

from agent.cli.persona_preferences import save_selected_persona
from agent.cli.search_preferences import SEARCH_PROVIDERS, save_selected_search_provider
from agent.runtime.async_io import durable_io
from agent.runtime.prompts import get_prompt_profile, selectable_prompt_profiles
from agent.runtime.task_store import TaskStore, format_task_detail, format_task_list, format_today

if TYPE_CHECKING:
    from agent.runtime.context import AgentContext
    from agent.runtime.tools.policy import ToolPolicy
    from agent.runtime.tools.web import SearchProviderState


# These commands allow quoting in arguments only. Other routes keep their legacy syntax.
EXACT_COMMANDS = ("/permissions", "/search")


async def manual_compression(context: AgentContext) -> str:
    """Return an error for an unavailable summary, but not for a short conversation."""
    report = await context.compress_if_needed(force=True, preserve_on_failure=True)
    if report and report.get("summary_unavailable"):
        return "Summary unavailable. History is unchanged. Check your connection and model access, then try again."
    return ""


def command_parts(command: str) -> list[str]:
    parts = shlex.split(command.strip())
    if not parts:
        raise ValueError("Empty command")
    # The protocol routes on str.split(), which treats more characters as whitespace
    # than shlex. Never discard a different first token when applying a setting.
    raw = command.split(maxsplit=1)[0].lower()
    parsed = parts[0].lower()
    if raw != parsed and (raw in EXACT_COMMANDS or parsed in EXACT_COMMANDS):
        raise ValueError("Invalid command name")
    return parts


def argument_command(command: str, execute: Callable[[list[str]], tuple[str, str]]) -> tuple[str, str]:
    try:
        args = command_parts(command)[1:]
    except ValueError as exc:
        if not command.strip():
            return "", str(exc)
        name = command.split(maxsplit=1)[0].removeprefix("/")
        return "", f"Invalid {name} command: {exc}"
    return execute(args)


async def task_list(command: str, store: TaskStore | None) -> tuple[str, str]:
    if store is None:
        return "", "Task persistence is disabled; see backend logs."
    if command == "/today":
        return format_today(store), ""
    parts = command.split(maxsplit=1)
    if len(parts) == 1:
        return format_task_list(await durable_io(store.list_tasks)), ""
    task_id = parts[1].strip()
    task = await durable_io(store.get_task, task_id)
    return (format_task_detail(task), "") if task else ("", f"Unknown task: {task_id}")


def permissions(policy: ToolPolicy, args: list[str]) -> tuple[str, str]:
    usage = ("Usage: /permissions mode <permissive|safe|locked>\n"
             "       /permissions allow|deny <tool>")
    if not args:
        return f"Tool policy: {policy.mode}\n{usage}", ""
    if len(args) != 2 or not args[1].strip():
        return "", usage
    action, value = args[0].lower(), args[1]
    try:
        if action == "allow":
            policy.allow(value)
            return f"Approved for this process: {value}", ""
        if action == "deny":
            policy.deny(value)
            return f"Denied for this process: {value}", ""
        if action == "mode":
            policy.set_mode(value)
            return f"Tool policy mode: {policy.mode}", ""
    except ValueError as exc:
        return "", str(exc)
    return "", usage


def search(state: SearchProviderState, args: list[str]) -> tuple[str, str]:
    if len(args) > 1 or (args and not args[0].strip()):
        return "", "Usage: /search [provider]"
    if args:
        arg = args[0].lower()
        if arg not in SEARCH_PROVIDERS:
            return "", f"Unknown search provider: {arg}. Available: {', '.join(SEARCH_PROVIDERS)}"
        try:
            settings_path = save_selected_search_provider(arg)
        except OSError as exc:
            return "", f"Could not save search provider: {exc}"
        state.set(arg)
        return f"Search provider switched to: {arg}\nSaved as startup default in {settings_path}.", ""
    lines = [f"Current search provider: {state.provider}", "Available:"]
    for name in SEARCH_PROVIDERS:
        marker = " *" if name == state.provider else "  "
        lines.append(f"  {marker} {name}")
    return "\n".join(lines), ""


def persona(command: str, context: AgentContext, *, own: bool = False) -> tuple[str, str]:
    """Show or switch the persona. ``own``: the choice stays in this conversation and is not the startup default."""
    profiles = selectable_prompt_profiles()
    parts = command.split(maxsplit=2)
    arg = parts[1] if len(parts) > 1 else ""
    if arg:
        if arg not in profiles:
            lines = [f"Unknown persona: {arg}. Available:"]
            lines.extend(f"  {name} — {profile.description}" for name, profile in profiles.items())
            return "\n".join(lines), ""
        profile = get_prompt_profile(arg)
        state = profile.default_state()
        if own:
            context.set_persona(state, profile.system_prompt(state))
            return f"Persona switched to: {arg}\nOnly this conversation uses it; the startup default is unchanged.", ""
        try:
            settings_path = save_selected_persona(arg)
        except OSError as exc:
            return "", f"Could not save persona; current persona unchanged: {exc}"
        context.set_persona(state, profile.system_prompt(state))
        return f"Persona switched to: {arg}\nSaved as startup default in {settings_path}.", ""
    lines = ["Available personas:"]
    for name, profile in profiles.items():
        marker = " *" if name == context.persona_id else "  "
        lines.append(f"  {marker} {name} — {profile.description}")
    return "\n".join(lines), ""
