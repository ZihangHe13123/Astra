"""Persist and apply the runtime sandbox selection."""

import json
import os
from collections.abc import Callable
from pathlib import Path

from agent.runtime.json_preferences import update_preferences
from agent.runtime.paths import state_path
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.router import SandboxRouter


PROJECT_ROOT = Path(__file__).resolve().parents[2]
VALID_SANDBOX_MODES = ("docker", "local")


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
    env_mode = env_mode.strip().lower()
    if env_mode in {"strict", "isolated", "transactional"}:
        raise ValueError("Strict tasks require explicit input files. Use 'astra sandbox start FILE ...'.")
    selected = load_selected_sandbox_mode()
    if selected == "docker":
        return "true"
    if selected == "local":
        return "false"
    if env_mode in {"true", "docker", "on", "1", "yes"}:
        return "true"
    if env_mode in {"false", "local", "off", "0", "no"}:
        return "false"
    return "auto"


def _local_sandbox(timeout: int, workdir: str) -> LocalSandbox:
    def limit(name, default=None):
        try:
            return int(os.environ[name])
        except (KeyError, ValueError):
            return default

    return LocalSandbox(
        timeout=timeout, workdir=workdir,
        max_output_bytes=limit("LOCAL_SANDBOX_MAX_OUTPUT_BYTES", 200_000),
        max_memory_mb=limit("LOCAL_SANDBOX_MAX_MEMORY_MB"),
        max_cpu_seconds=limit("LOCAL_SANDBOX_MAX_CPU_SECONDS"),
    )


async def startup_sandbox(
    *, timeout: int, workdir: str, warn: Callable[[str], None], allow_automatic_host: bool = True,
) -> SandboxRouter:
    """Apply the installation's saved choice and execution limits at every entry point."""
    mode = resolve_startup_sandbox_mode(os.getenv("SANDBOX_DOCKER", "auto"))
    if mode == "auto" and not allow_automatic_host:
        mode = "true"

    def enabled(name: str) -> bool:
        return os.getenv(name, "").lower() in {"true", "1", "yes"}

    return await SandboxRouter.from_startup_mode(
        mode, timeout=timeout, workdir=workdir, warn=warn,
        local_factory=lambda: _local_sandbox(timeout, workdir),
        docker_factory=lambda: DockerSandbox(
            timeout=timeout, workdir=workdir, network=enabled("DOCKER_NETWORK"),
            reuse_container=enabled("DOCKER_REUSE_CONTAINER"),
        ),
    )


def save_selected_sandbox_mode(mode: str) -> Path:
    if mode not in VALID_SANDBOX_MODES:
        raise ValueError(f"Unknown sandbox mode: {mode}")
    return update_preferences(sandbox_settings_path(), lambda data: data.update(sandbox_mode=mode))


def execute_sandbox_command(router: SandboxRouter, args: list[str]) -> tuple[str, str]:
    action = args[0].strip().lower() if args else "status"
    if action == "strict":
        help_text = ("Strict tasks run in a dedicated CLI workspace. From your project directory run "
                "'astra sandbox start FILE ...', then use the ID with ask, call, review or discard. Add --allow-writeback at start to request a later operator-approved writeback. "
                f"This chat uses {router.description}.")
        return ("", help_text) if len(args) > 1 else (help_text, "")
    if action in {"status", "show"}:
        state = "AUTO" if router.mode == "auto" else ("ON" if router.enabled else "OFF")
        return (
            f"Sandbox: {state}\n"
            f"Execution backend: {router.description}\n"
            "Use /sandbox on for Docker isolation or /sandbox off for guarded host execution. "
            "Use /sandbox strict for the isolated task CLI.",
            "",
        )
    if action == "auto":
        return "", f"Unknown sandbox mode: {action}"
    try:
        mode = router.switch(action)
        path = save_selected_sandbox_mode(mode)
    except (OSError, ValueError) as exc:
        return "", str(exc)
    warning = (
        "Shell/Python now require Docker. If it is unavailable, execution will fail."
        if mode == "docker"
        else "Shell/Python now run on the host with timeout and dangerous-command checks still enabled."
    )
    return (
        f"Sandbox switched {'ON' if router.enabled else 'OFF'} immediately.\n"
        f"{warning}\nSaved as startup default in {path}.",
        "",
    )
