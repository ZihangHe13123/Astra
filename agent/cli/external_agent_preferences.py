"""Whether outside agents may be given work, and with which model: the /agents command and its saved settings.

Off until the person switches an agent on. Read again each time work is handed over, so a change needs no restart.
"""

import json
import os
from dataclasses import dataclass

from agent.cli.model_preferences import model_settings_path
from agent.runtime.external_agents import AGENTS, ExternalAgentError, checked_model
from agent.runtime.json_preferences import update_preferences

SETTING = "external_agents"
USAGE = f"Usage: /agents [AGENT on | AGENT off | AGENT model NAME], where AGENT is {' or '.join(AGENTS)}"


@dataclass(frozen=True)
class AgentPreference:
    enabled: bool = False
    model: str = ""  # empty: the agent's default


def load_agent_preference(agent: str) -> AgentPreference:
    """What is saved for this agent. Anything missing, unreadable or of another type counts as not switched on."""
    try:
        data = json.loads(model_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return AgentPreference()
    saved = data.get(SETTING) if isinstance(data, dict) else None
    entry = saved.get(agent) if isinstance(saved, dict) else None
    if not isinstance(entry, dict):
        return AgentPreference()
    model = entry.get("model")
    return AgentPreference(enabled=entry.get("enabled") is True, model=model.strip() if isinstance(model, str) else "")


def save_agent_preference(agent: str, **values: bool | str) -> None:
    def change(data: dict) -> None:
        saved = data.get(SETTING)
        agents = dict(saved) if isinstance(saved, dict) else {}
        entry = agents.get(agent)
        agents[agent] = {**(entry if isinstance(entry, dict) else {}), **values}
        data[SETTING] = agents

    update_preferences(model_settings_path(), change)


def agent_refusal(agent: str) -> str:
    """Why this agent may not be given work now; empty when it may."""
    if agent not in AGENTS:
        return f"Unknown agent {agent!r}. Known agents: {', '.join(AGENTS)}."
    if load_agent_preference(agent).enabled:
        return ""
    return (f"{AGENTS[agent].label} is not switched on for work from Astra, so nothing was started or sent. Only the user can "
            f"switch it on, with /agents {agent} on.")


def agent_model(agent: str, named: str = "") -> str:
    """The model to run it with: the one named for this work, else the saved one, else its default."""
    return checked_model(named or load_agent_preference(agent).model or AGENTS[agent].default_model)


def _status(agent: str) -> str:
    kind, preference = AGENTS[agent], load_agent_preference(agent)
    if os.name == "nt":
        command = "not supported on Windows yet"
    else:
        try:
            command = kind.find()
        except ExternalAgentError as exc:
            command = f"not found. {exc}"
    model = preference.model or f"{kind.default_model} (default)"
    if kind.default_model == "default" and preference.model in {"", "default"}:  # it is told none then
        model = f"the one set in {kind.label} itself"
    return (f"{agent} ({kind.label}): {'ON' if preference.enabled else 'OFF'}\n"
            f"  Model: {model}\n  Command: {command}")


def execute_agents_command(args: list[str]) -> tuple[str, str]:
    """Output and error of /agents."""
    if not args:
        return "\n".join(map(_status, AGENTS)), ""
    agent, action, rest = args[0].lower(), args[1].lower() if len(args) > 1 else "", args[2:]
    if agent not in AGENTS:
        return "", f"Unknown agent {args[0]!r}. Known agents: {', '.join(AGENTS)}. {USAGE}"
    kind = AGENTS[agent]
    try:
        if action in {"on", "off"} and not rest:
            save_agent_preference(agent, enabled=action == "on")
            note = (f"{kind.label} sends the task text and the project's code to {kind.provider}, and the work uses your own "
                    f"{kind.label} allowance." if action == "on" else
                    "Nothing new is handed to it. Work it is already doing goes on.")
            if agent == "codex" and action == "on":
                note += (" Codex can edit a separate project copy by default. Ask Lyra for a read-only review to prevent "
                         "edits. Both modes ignore user and project .rules files, including allow and forbidden rules. "
                         "These tasks run without automatic elevation, local MCP servers, plugins or hooks. "
                         "Your other Codex sessions are unchanged. If the conversation has an older tool list, "
                         "use /guidance refresh --now when idle.")
        elif action == "model" and len(rest) == 1:
            save_agent_preference(agent, model=checked_model(rest[0]))
            note = "Used for new work. Work sent back goes on with the model it began with."
        else:
            return "", USAGE
    except (OSError, ExternalAgentError) as exc:
        return "", str(exc)
    return f"{_status(agent)}\n{note}", ""
