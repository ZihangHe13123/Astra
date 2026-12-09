"""Persist and apply the runtime sandbox selection."""

import json
import os
from pathlib import Path
from typing import TypeVar

from agent.runtime.json_preferences import update_preferences
from agent.runtime.paths import state_path
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.router import SandboxRouter


PROJECT_ROOT = Path(__file__).resolve().parents[2]
VALID_SANDBOX_MODES = ("docker", "local", "native")


_HostBackend = TypeVar("_HostBackend", bound=LocalSandbox)


def configured_host_backend(backend: type[_HostBackend], timeout: int, workdir: str) -> _HostBackend:
    def limit(name, default=None):
        try:
            return int(os.environ[name])
        except (KeyError, ValueError):
            return default

    return backend(timeout=timeout, workdir=workdir,
                   max_output_bytes=limit("LOCAL_SANDBOX_MAX_OUTPUT_BYTES", 200_000),
                   max_memory_mb=limit("LOCAL_SANDBOX_MAX_MEMORY_MB"),
                   max_cpu_seconds=limit("LOCAL_SANDBOX_MAX_CPU_SECONDS"))


def sandbox_settings_path() -> Path:
    override = os.getenv("AGENT_SETTINGS_PATH", "").strip()
    return Path(override).expanduser() if override else state_path("settings.json", root=PROJECT_ROOT)


def load_selected_sandbox_mode() -> str | None:
    try:
        data = json.loads(sandbox_settings_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    selected = data.get("sandbox_mode") if isinstance(data, dict) else None
    return selected if selected in VALID_SANDBOX_MODES else None


def resolve_startup_sandbox_mode(env_mode: str) -> str:
    if env_mode.strip().lower() in {"strict", "isolated", "transactional"}:
        raise ValueError("Strict tasks require explicit input files. Use 'astra sandbox start FILE ...'.")
    selected = load_selected_sandbox_mode()
    if selected == "native":
        return "native"
    if selected == "docker":
        return "true"
    if selected == "local":
        return "false"
    return env_mode


def save_selected_sandbox_mode(mode: str) -> Path:
    if mode not in VALID_SANDBOX_MODES:
        raise ValueError(f"Unknown sandbox mode: {mode}")
    return update_preferences(sandbox_settings_path(), lambda data: data.update(sandbox_mode=mode), keep_unreadable=True)


def execute_sandbox_command(router: SandboxRouter, args: list[str]) -> tuple[str, str]:
    action = args[0].strip().lower() if args else "status"
    if action == "strict":
        help_text = ("Strict tasks run in a dedicated CLI workspace. From your project directory run "
                "'astra sandbox start FILE ...', then use the ID with ask, call, review or discard. Add --allow-writeback at start to request a later operator-approved writeback. "
                f"This chat uses {router.description}.")
        return ("", help_text) if len(args) > 1 else (help_text, "")
    if action in {"status", "show"}:
        active = router.current
        if isinstance(active, NativeSandbox):
            try:
                active.ensure_available()
            except ValueError:
                pass  # description includes the failed probe and remedy
        state = "NATIVE" if router.mode == "native" else "AUTO" if router.mode == "auto" else ("ON" if router.enabled else "OFF")
        return (
            f"Sandbox: {state}\n"
            f"Execution backend: {router.description}\n"
            f"Saved selection: {load_selected_sandbox_mode() or 'startup default'}\n"
            "Use /sandbox native for macOS Seatbelt or bubblewrap on Linux and Windows via WSL2, "
            "/sandbox on for Docker, or /sandbox off for guarded host execution. "
            "Use /sandbox strict for the isolated task CLI.",
            "",
        )
    if action == "auto":
        return "", f"Unknown sandbox mode: {action}"
    try:
        mode = router.switch(action)
    except (OSError, ValueError) as exc:
        return "", f"{exc}\nActive backend: {router.description}. Saved: {load_selected_sandbox_mode() or 'startup default'}."
    try:
        path = save_selected_sandbox_mode(mode)
    except (OSError, ValueError) as exc:
        return "", f"Active backend: {router.description}. Startup preference was not saved: {exc}"
    if mode == "native":
        return f"Sandbox switched to Native immediately.\n{router.description}\nSaved as startup default in {path}.", ""
    warning = (
        "Shell/Python now run in an isolated Docker container."
        if mode == "docker"
        else "Shell/Python now run on the host with timeout and dangerous-command checks still enabled."
    )
    return (
        f"Sandbox switched {'ON' if router.enabled else 'OFF'} immediately.\n"
        f"{warning}\nSaved as startup default in {path}.",
        "",
    )
