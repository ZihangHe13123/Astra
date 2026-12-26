"""The WSL distribution that commands on Windows can use, if there is one.

``wsl.exe`` ships with Windows, so finding it says nothing. A configured name says
nothing either: settings are often copied from another computer. Only the current
user's registration shows that a distribution exists, and reading it starts no process.
"""

from __future__ import annotations

import os
import sys
from functools import lru_cache

NO_WSL = (
    "WSL has no usable Linux distribution on this computer. Use environment='windows' with cmd.exe syntax. "
    "After installing a distribution, restart Astra."
)
_REGISTRATION = r"Software\Microsoft\Windows\CurrentVersion\Lxss"


@lru_cache(maxsize=1)
def registered_distributions() -> tuple[str, ...]:
    """Installed distributions, the user's default first.

    Read once per process. The tool description, the safety check and the launch of
    a command have to agree on its shell.
    """
    if sys.platform != "win32":
        return ()
    import winreg

    names = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REGISTRATION) as key:
            try:
                default = str(winreg.QueryValueEx(key, "DefaultDistribution")[0]).casefold()
            except OSError:
                default = ""
            entries = [winreg.EnumKey(key, index) for index in range(winreg.QueryInfoKey(key)[0])]
            for entry in sorted(entries, key=lambda item: item.casefold() != default):
                try:
                    with winreg.OpenKey(key, entry) as distribution:
                        name = winreg.QueryValueEx(distribution, "DistributionName")[0]
                except OSError:
                    continue
                # Docker Desktop registers its own distributions, which have no Bash.
                if isinstance(name, str) and name and not name.casefold().startswith("docker-desktop"):
                    names.append(name)
    except OSError:
        return ()
    return tuple(names)


def wsl_distribution() -> str | None:
    """The distribution Bash commands run in, or None when there is none."""
    installed = registered_distributions()
    names = {name.casefold(): name for name in installed}
    selected = os.getenv("AGENT_WSL_DISTRO", "").strip()
    if selected:
        return names.get(selected.casefold())
    return next(iter(installed), None)
