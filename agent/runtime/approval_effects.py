"""Project hardline parser events into installation-rule operands, without running code."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from .shell_parse import find_starting_paths

_READ = {
    "cat",
    "wc",
    "head",
    "tail",
    "less",
    "more",
    "sort",
    "uniq",
    "stat",
    "file",
    "get-content",
    "type",
    "readlink",
    "realpath",
    "source",
    ".",
    "tee",
}
_TREE = {"find", "ls", "tree", "du", "dir", "get-childitem"}
_COPY = {"mv", "cp", "ln", "install", "copy", "move", "copy-item", "move-item", "rename-item"}
_NETWORK = {
    "curl",
    "wget",
    "ssh",
    "scp",
    "rsync",
    "invoke-webrequest",
    "invoke-restmethod",
    "iwr",
    "irm",
    "pip",
    "pip3",
    "npm",
    "pnpm",
    "yarn",
}


def shell(effects, cmd, inv, cwd, dialect, ns, paths):
    def path(raw, tree=False):
        effects.path(raw, cwd, dialect, ns, paths, tree=tree)

    windows = dialect in {"cmd", "powershell"}
    if not inv.words:
        return
    name = inv.program.casefold().removesuffix(".exe") if windows else inv.program
    args = inv.words[1:]
    effects.add("command", tuple(inv.words), windows)
    for wrapper in inv.wrappers:
        effects.add("command", (wrapper,), windows)
    if inv.wrappers and cmd.words:
        effects.add("command", tuple(cmd.words), windows)
    if inv.git:
        effects.add("command", (inv.words[0], *inv.git.params), windows)
    if "/" in inv.words[0] or windows and "\\" in inv.words[0]:
        path(inv.words[0])
    for redir in cmd.redirections:
        if redir.operator not in ("<<", "<<-", "<<<") and not (
            redir.operator in {">&", "<&"} and (redir.target.isdigit() or redir.target == "-")
        ):
            path(redir.target)
    if (
        name == "pwd"
        or dialect == "powershell"
        and name in {"get-location", "gl"}
        or dialect == "cmd"
        and name in {"cd", "chdir"}
        and not args
    ):
        # A PowerShell drive/provider selector can query a directory other than the process cwd.
        path(None if dialect == "powershell" and args else ".")
    elif name in {"cd", "pushd", "set-location"}:
        for arg in args:
            if not arg.startswith("-"):
                path(arg)
    elif name in _READ | _TREE | _COPY | {"grep", "rg", "sed", "awk", "diff", "cmp"}:
        operands = [s for s in args if not s.startswith("-")]
        if name == "find":
            operands = list(find_starting_paths(args)) or ["."]
        elif name in {"grep", "rg", "awk", "sed"}:
            # Pattern options can take a filename. A nontrivial option grammar should
            # not be mistaken for a known read set while an installation restriction applies.
            if any(s.startswith("-") and s not in {"-n", "-r", "-R", "-i", "-q", "--"} for s in args):
                effects.add("unknown", "path_prefix")
            operands = operands[1:] or (["."] if name == "rg" or "-r" in args or "-R" in args else [])
        if name in _TREE and not operands:
            operands = ["."]
        for arg in operands:
            path(arg, name in _TREE | _COPY or "-r" in args or "-R" in args)
        for arg in args:
            if arg.startswith("--") and "=" in arg:
                path(arg.split("=", 1)[1])
        if name in _COPY and any(a.startswith("-t") and len(a) > 2 for a in args):
            effects.add("unknown", "path_prefix")
    elif name == "dd":
        for arg in args:
            if arg.startswith(("if=", "of=")):
                path(arg[3:])
    elif name == "git":
        params = inv.git.params if inv.git else args
        path(".", True)
        local_remote_list = params and params[0] == "remote" and all(a in {"-v", "--verbose"} for a in params[1:])
        if (
            params
            and not local_remote_list
            and params[0] in {"push", "fetch", "pull", "clone", "ls-remote", "remote", "submodule"}
        ):
            effects.add("domain", next((s for s in params if "://" in s), None), False)
    package_network = {
        "pip": {"install", "download", "index"},
        "pip3": {"install", "download", "index"},
        "npm": {"install", "i", "ci", "publish", "ping", "view", "pack", "update"},
        "pnpm": {"add", "install", "publish", "update", "dlx"},
        "yarn": {"add", "install", "publish", "up", "dlx"},
    }
    version_only = name in {"curl", "wget", "ssh", "rsync"} and args in (["--version"], ["-V"])
    if (
        name in _NETWORK
        and not version_only
        and (name not in package_network or not args or any(a in package_network[name] for a in args))
    ):
        effects.add("domain", next((s for s in args if "://" in s), None), False)
        if name in {"curl", "wget", "scp", "rsync"}:
            for index, word in enumerate(args):
                if word.startswith("@"):
                    path(word[1:])
                if name == "curl" and word in {"-O", "--remote-name"}:
                    effects.add("unknown", "path_prefix")
                elif word in {"-o", "--output", "-O", "--output-document", "-T", "--upload-file"} and index + 1 < len(
                    args
                ):
                    path(args[index + 1])
                elif word.startswith(("--output=", "--output-document=", "--upload-file=")):
                    path(word.split("=", 1)[1])
                elif name == "curl" and word.startswith("-o") and len(word) > 2:
                    path(word[2:])
    if name in {"sh", "bash", "zsh", "python", "python3", "pwsh", "powershell"} and args:
        if not cmd.inline and not cmd.nested_programs and not any(a in ("-c", "-Command") for a in args):
            for word in args:
                if not word.startswith("-"):
                    path(word)
                    break


def python(effects, call, method, receiver, node, literal, arg, cwd, dialect, ns, paths):
    def path(expr, tree=False):
        effects.path(literal(expr), cwd, dialect, ns, paths, tree=tree)

    if call in {"sqlite3.connect", "sqlite3.dbapi2.connect"}:
        database = literal(arg(0, "database"))
        if isinstance(database, str) and database.startswith("file:"):
            database = unquote(urlsplit(database).path)
            if dialect in {"cmd", "powershell"} and re.match(r"^/[A-Za-z]:/", database):
                database = database[1:]
        if database not in ("", ":memory:"):
            effects.path(database, cwd, dialect, ns, paths)
        return

    file_args = {
        "open",
        "builtins.open",
        "io.open",
        "os.open",
        "os.stat",
        "os.lstat",
        "os.access",
        "os.readlink",
        "os.chdir",
        "os.remove",
        "os.unlink",
        "os.mkdir",
        "os.makedirs",
        "os.rmdir",
        "os.chmod",
        "os.chown",
        "os.truncate",
        "os.listdir",
        "os.scandir",
        "os.walk",
        "shutil.rmtree",
        "os.removedirs",
    }
    if call in {"os.getcwd", "os.getcwdb", "pathlib.Path.cwd", "pathlib.PosixPath.cwd", "pathlib.WindowsPath.cwd"}:
        effects.path(".", cwd, dialect, ns, paths)
    elif call in file_args:
        path(arg(0, "file", "path", "top"), call in {"os.walk", "os.listdir", "os.scandir", "shutil.rmtree"})
    elif call in {
        "shutil.copy",
        "shutil.copy2",
        "shutil.copyfile",
        "shutil.copytree",
        "shutil.move",
        "os.rename",
        "os.replace",
        "os.link",
        "os.symlink",
    }:
        for pos, key in enumerate(("src", "dst")):
            path(arg(pos, key), True)
    elif method in {
        "read_text",
        "read_bytes",
        "write_text",
        "write_bytes",
        "open",
        "glob",
        "rglob",
        "iterdir",
        "stat",
        "lstat",
        "unlink",
        "rmdir",
        "mkdir",
        "touch",
        "chmod",
        "is_file",
        "is_dir",
        "exists",
        "rename",
        "symlink_to",
        "hardlink_to",
    }:
        path(receiver, method in {"glob", "rglob", "iterdir", "rename"})
        if method in {"rename", "symlink_to", "hardlink_to"}:
            path(arg(0, "target"), True)
    network_methods = {"get", "post", "put", "patch", "delete", "request", "head", "connect", "sendto"}
    url_functions = {"urllib.request.urlopen", "urllib.request.urlretrieve", "webbrowser.open"}
    if call in url_functions or method in network_methods:
        target = literal(arg(1 if method == "request" else 0, "url"))
        if (
            call in url_functions
            or call.startswith(("requests.", "httpx.", "urllib3.", "aiohttp.", "socket.", "http.client."))
            or method in {"connect", "sendto"}
            or isinstance(target, str)
            and "://" in target
        ):
            effects.add("domain", target, False)
    # Literal subprocess argv and shell text are already visited recursively by python_effects.
    if call == "os.popen":
        effects.add("unknown", "command_program", "command_prefix", "domain", "path_prefix")
