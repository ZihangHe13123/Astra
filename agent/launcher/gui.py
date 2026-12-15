"""Optional desktop launch; the detached supervisor holds the installation lease."""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import dependencies, startup_health
from .common import LauncherError, release, spawn, stop_tree
from .installation import Installation, discover, runtime_environment
from .locking import RuntimeLease, active_instances

STARTUP_SECONDS = 90


def _refresh_builds(install: Installation) -> None:
    """Bring the desktop's build up to its source before a window opens."""
    if not dependencies.outdated_builds(install, dependencies.GUI_BUILDS):
        return
    if any(item.get("role") == "desktop" for item in active_instances(install)):
        # This launch only brings that window forward, and a rebuild would remove files it still loads.
        print("Astra: the open desktop's build does not match its source. Close it, then run astra --gui "
              "again to rebuild.", file=sys.stderr, flush=True)
        return
    # The lease keeps an update from replacing the checkout during the rebuild.
    with RuntimeLease(install, "desktop build"):
        dependencies.refresh_builds(install, dependencies.GUI_BUILDS)


def launch_gui(install: Installation) -> int:
    if install.kind not in {"source", "desktop"}:
        raise LauncherError("This distribution does not include the desktop interface. Use a complete source checkout.")
    if install.kind == "source":
        if not dependencies.is_ready(install) or not dependencies.gui_ready(install):
            raise LauncherError("Run astra setup --gui once to prepare this checkout's desktop dependencies.")
        if os.name == "nt" or sys.platform == "darwin":
            startup_health.check_python_health(install)
        else:
            dependencies.python_health(install)
        dependencies.gui_health(install)
        _refresh_builds(install)
    else:
        dependencies.gui_executable(install)
    directory = install.data / "gui" / "launches"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A start waits at most STARTUP_SECONDS for its ready file: an older one was left by a start that could not
    # remove it (below), and no start is still waiting for it.
    waited = time.time() - STARTUP_SECONDS
    for stale in directory.glob("*.json"):
        with contextlib.suppress(OSError):
            if stale.stat().st_mtime < waited:
                stale.unlink()
    request = uuid.uuid4().hex
    ready = directory / f"{request}.json"
    log = directory / f"{request}.log"
    env = runtime_environment(install, Path.cwd())
    creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    with log.open("xb") as output:
        if os.name != "nt":
            log.chmod(0o600)
        child = spawn([str(install.python), "-m", "agent.launcher.gui", "--root", str(install.root),
                       "--ready", str(ready)], own_group=True, cwd=install.root, env=env,
                      stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                      creationflags=creationflags, start_new_session=os.name != "nt")
    started = time.monotonic()
    waiting = False
    while time.monotonic() < started + STARTUP_SECONDS:
        # A second launch writes the file as it focuses the open window and exits: look once more after an exit.
        exited = child.poll() is not None
        if ready.is_file():
            # The window is open; removing the file only tidies up. On Windows it stays while another process
            # has it open, such as a virus scanner looking at the new file, and a later start removes it.
            with contextlib.suppress(OSError):
                ready.unlink(missing_ok=True)
            release(child)
            print("Astra desktop opened. Closing this terminal will not stop the window.")
            return 0
        if exited:
            break
        if not waiting and time.monotonic() > started + 15:
            # A first start after an update can be slow, more so on Windows.
            print("Astra desktop is still starting...", flush=True)
            waiting = True
        time.sleep(0.1)
    # The supervisor may have started Electron and its backends, and may have exited before them; ending it
    # alone left them running on Windows.
    stop_tree(child)
    raise LauncherError(f"Desktop startup did not complete. See {log}")


def supervise(root: Path, ready: Path) -> int:
    install = discover(root)
    with RuntimeLease(install, "desktop"):
        executable = dependencies.gui_executable(install)
        env = runtime_environment(install, Path(os.environ.get("ASTRA_WORKSPACE", str(root))))
        env.update(ASTRA_GUI_READY_FILE=str(ready), ASTRA_LAUNCHER_PID=str(os.getpid()))
        env.pop("ELECTRON_RUN_AS_NODE", None)
        arguments = [executable] if install.kind == "desktop" else [executable, str(root / "ui-gui")]
        process = subprocess.Popen(arguments, cwd=root, env=env,
                                   stdin=subprocess.DEVNULL)

        def stop(_signum, _frame):
            if process.poll() is None:
                process.terminate()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        return process.wait()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--ready", type=Path, required=True)
    options = parser.parse_args()
    try:
        return supervise(options.root, options.ready)
    except (LauncherError, OSError) as exc:
        print(f"Astra desktop: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
