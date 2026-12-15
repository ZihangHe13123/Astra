"""Reuse a successful Python import check across source interface launches."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import suppress
from pathlib import Path

from . import dependencies
from .common import LauncherError, read_json, run, write_json
from .installation import Installation

_PROBE = "import sys; assert sys.version_info >= (3,11); " + dependencies.PYTHON_PROBE + """
import json
import os
import site

try:
    files = {os.path.abspath(path) for path in sys.path}
    files.add(os.path.abspath(sys._base_executable or sys.executable))
    files.add(os.path.join(sys.base_exec_prefix, f"python{sys.version_info.major}{sys.version_info.minor}.dll"))
    for module in tuple(sys.modules.values()):
        for attr in ("__file__", "__cached__"):
            path = getattr(module, attr, None)
            if isinstance(path, str) and os.path.isabs(path):
                files.add(path)
    sites = site.getsitepackages()
    if site.ENABLE_USER_SITE:
        sites.append(site.getusersitepackages())
    for folder in sites:
        files.add(os.path.abspath(folder))
        if os.path.isdir(folder):
            with os.scandir(folder) as entries:
                for item in entries:
                    if item.name.endswith(".pth"):
                        files.add(item.path)
                    elif item.name.endswith((".dist-info", ".egg-info")):
                        files.add(item.path)
                        if item.is_dir():
                            files.add(os.path.join(item.path, "METADATA"))
                            files.add(os.path.join(item.path, "RECORD"))
    print(json.dumps(sorted(files)))
except Exception:
    print("[]")
"""


def _stamp(path: Path) -> list[int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _content_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _key(install: Installation) -> str:
    env = {name: value for name, value in os.environ.items()
           if name.upper().startswith("PYTHON") or name.upper() in {"PATH", "VIRTUAL_ENV"}}
    context = [
        _PROBE, str(install.root), str(install.python), _stamp(install.python), env,
        _content_hash(install.python.parent.parent / "pyvenv.cfg"),
        _content_hash(install.root / "pyproject.toml"), _content_hash(install.root / "uv.lock"),
    ]
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


def _same_files(records: object) -> bool:
    return isinstance(records, dict) and bool(records) and all(
        isinstance(path, str) and Path(path).is_absolute() and _stamp(Path(path)) == stamp
        for path, stamp in records.items()
    )


def check_python_health(install: Installation) -> None:
    """Validate the local environment and keep a receipt of a successful import probe."""
    if not install.python.is_file():
        dependencies.python_health(install)
        return
    # All source interfaces for this installation share the same probe result.
    receipt = install.control / "gui-python-health.json"
    key = None
    try:
        key = _key(install)
        previous = read_json(receipt)
        if previous.get("key") == key and _same_files(previous.get("files")):
            return
    except (LauncherError, OSError, ValueError):
        pass

    with suppress(OSError):
        receipt.unlink(missing_ok=True)
    if key is None:
        dependencies.python_health(install)
        return
    output = run([str(install.python), "-c", _PROBE], cwd=install.root, timeout=60)
    # Recording the footprint is optional after the import check has succeeded.
    with suppress(OSError, ValueError):
        paths = json.loads(output.rsplit("\n", 1)[-1])
        if isinstance(paths, list) and paths and all(
            isinstance(path, str) and Path(path).is_absolute() for path in paths
        ) and _key(install) == key:
            write_json(receipt, {"key": key, "files": {path: _stamp(Path(path)) for path in paths}})
