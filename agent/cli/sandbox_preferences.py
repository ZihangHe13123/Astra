"""Persist and apply the runtime sandbox selection."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from agent.runtime.json_preferences import update_preferences
from agent.runtime.usage import default_settings_path as sandbox_settings_path
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.router import SandboxRouter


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


def load_selected_sandbox_mode() -> str | None:
    try:
        data = json.loads(sandbox_settings_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    selected = data.get("sandbox_mode") if isinstance(data, dict) else None
    return selected if selected in VALID_SANDBOX_MODES else None


def resolve_startup_sandbox_mode(env_mode: str) -> str:
    env_mode = env_mode.strip().lower()
    if env_mode in {"strict", "isolated", "transactional"}:
        raise ValueError("Strict tasks require explicit input files. Use 'astra sandbox start FILE ...'.")
    selected = load_selected_sandbox_mode()
    if selected == "native":
        return "native"
    if selected == "docker":
        return "true"
    if selected == "local":
        return "false"
    if env_mode in {"true", "docker", "on", "1", "yes"}:
        return "true"
    if env_mode in {"false", "local", "off", "0", "no"}:
        return "false"
    return env_mode if env_mode == "native" else "auto"


async def startup_sandbox(
    *, timeout: int, workdir: str, warn: Callable[[str], None], verify_native: bool = True,
    allow_automatic_host: bool = True,
) -> SandboxRouter:
    """Use the same saved preference and execution limits at every entry point."""
    mode = resolve_startup_sandbox_mode(os.getenv("SANDBOX_DOCKER", "auto"))
    if mode == "auto" and not allow_automatic_host:
        mode = "true"

    def enabled(name: str) -> bool:
        return os.getenv(name, "").lower() in {"true", "1", "yes"}

    return await SandboxRouter.from_startup_mode(
        mode, timeout=timeout, workdir=workdir, warn=warn, verify_native=verify_native,
        local_factory=lambda: configured_host_backend(LocalSandbox, timeout, workdir),
        native_factory=lambda: configured_host_backend(NativeSandbox, timeout, workdir),
        docker_factory=lambda: DockerSandbox(
            timeout=timeout, workdir=workdir, network=enabled("DOCKER_NETWORK"),
            reuse_container=enabled("DOCKER_REUSE_CONTAINER"),
        ),
    )


def save_selected_sandbox_mode(mode: str) -> Path:
    if mode not in VALID_SANDBOX_MODES:
        raise ValueError(f"Unknown sandbox mode: {mode}")
    return update_preferences(sandbox_settings_path(), lambda data: data.update(sandbox_mode=mode), keep_unreadable=True)


# These actions touch the conversation's previews or grants and stay on the event loop.
CONVERSATION_ACTIONS = frozenset({"previews", "stop-preview", "network", "revoke-network", "allow", "grants", "revoke"})


def runs_in_thread(args: list[str]) -> bool:
    # Switching and status can verify Native, which may scan a large workspace and wait for launchd.
    return (args[0].strip().lower() if args else "status") not in CONVERSATION_ACTIONS


def execute_sandbox_command(router: SandboxRouter, args: list[str], *, registry=None, context=None) -> tuple[str, str]:
    action = args[0].strip().lower() if args else "status"
    if action in {"previews", "stop-preview"}:
        store = getattr(registry, "native_previews", None)
        if store is None or context is None:
            return "", "Preview controls require an active work conversation."
        previews = store.for_owner(("main", (context.session_path, context.branch_id)))
        if action == "previews" and len(args) == 1:
            lines = [
                f"{key} · {p.describe()['remaining_seconds']}s · {p.origin}{p.prefix}"
                for key, p in previews.items()
            ]
            return "\n".join(lines) or "No active previews in this conversation.", ""
        if action == "stop-preview" and len(args) == 2:
            preview = previews.get(args[1])
            if preview is None:
                return "", "No such active preview in this conversation."
            preview.close()
            return f"Stopped Native preview {preview.id}", ""
        return "", "Usage: /sandbox previews | /sandbox stop-preview <id>"
    if action in {"network", "revoke-network"}:
        from agent.runtime.native_network import network_command

        try:
            return network_command(router, registry, [action, *args[1:]], context), ""
        except (ValueError, OSError, RuntimeError) as exc:
            return "", str(exc)
    if action in {"allow", "grants", "revoke"}:
        from agent.runtime.approval_policy import PolicyDenied
        from agent.runtime.native_access import project_command

        active = router.current
        if action == "allow" and not isinstance(active, NativeSandbox):
            return "", "Directory grants require /sandbox native."
        try:
            return project_command(active, [action, *args[1:]], registry), ""
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, PolicyDenied) as exc:
            return "", f"Native directory settings unchanged. {exc}"
    if action == "strict":
        help_text = ("Strict tasks run in a dedicated CLI workspace. From your project directory run "
                "'astra sandbox start FILE ...', then use the ID with ask, call, review or discard. Add --allow-writeback at start to request a later operator-approved writeback. "
                f"This chat uses {router.description}.")
        return ("", help_text) if len(args) > 1 else (help_text, "")
    if action in {"status", "show"}:
        state = "NATIVE" if router.mode == "native" else "AUTO" if router.mode == "auto" else ("ON" if router.enabled else "OFF")
        return (
            f"Sandbox: {state}\n"
            f"Execution backend: {router.description}\n"
            f"Saved selection: {load_selected_sandbox_mode() or 'startup default'}\n"
            "Use /sandbox native for macOS Seatbelt or bubblewrap on Linux and Windows via WSL2, "
            "/sandbox on for Docker, or /sandbox off for guarded host execution. "
            "Use /sandbox strict for the isolated task CLI.\n"
            "Native directory permissions · /sandbox allow read|write <directory> · /sandbox grants · /sandbox revoke <directory>\n"
            "Native dependencies · Ask Astra to use native_dependencies to plan or install package-lock.json or uv.lock. "
            "Offline mode only uses verified project cache entries.\n"
            "Local development · native_preview for built sites · native_local_http for single local API calls\n"
            "Public APIs · native_public_http for one HTTPS request · Shell and Python offline by default\n"
            "Native read proxy · /sandbox network · /sandbox revoke-network https://domain\n"
            "Use /sandbox previews or /sandbox stop-preview <id> in the current conversation.",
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
        "Shell/Python now require Docker. Execution stops if Docker is unavailable."
        if mode == "docker"
        else "Shell/Python now run on the host with timeout and dangerous-command checks still enabled."
    )
    return (
        f"Sandbox switched {'ON' if router.enabled else 'OFF'} immediately.\n"
        f"{warning}\nSaved as startup default in {path}.",
        "",
    )
