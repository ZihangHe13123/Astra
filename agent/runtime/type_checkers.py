"""Read diagnostics for two in-memory versions using installed language servers."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class FileEdit:
    path: Path
    before: str
    after: str
    digest: str | None


@dataclass(frozen=True)
class Diagnostic:
    line: int
    column: int
    code: str
    message: str


def checker_command(language: str, root: Path, workspace: Path) -> list[str]:
    node = shutil.which("node")
    module = "pyright/langserver.index.js" if language == "python" else "typescript/lib/tsserver.js"
    args = ["--stdio"] if language == "python" else ["--disableAutomaticTypingAcquisition"]
    if node:
        for directory in (root, *root.parents):
            if not directory.is_relative_to(workspace):
                break
            script = directory / "node_modules" / module
            if script.is_file():
                return [node, str(script), *args]
            if language == "python":
                for environment in (".venv", "venv"):
                    script = _venv_pyright(directory / environment)
                    if script:
                        return [node, str(script), *args]
        if language == "python":
            spec = find_spec("pyright")
            for folder in (spec.submodule_search_locations or []) if spec else []:
                script = Path(folder) / "dist/langserver.index.js"
                if script.is_file():
                    return [node, str(script), *args]
        else:
            script = Path(__file__).resolve().parents[2] / "ui-core/node_modules" / module
            if script.is_file():
                return [node, str(script), *args]
    program = shutil.which("pyright-langserver" if language == "python" else "tsserver")
    # The pip launcher can install Node or Pyright on first use. Only run an already-installed server.
    if program and node:
        binary = Path(program).resolve()
        for entry in (binary.parent / "node_modules" / module, binary.parent / Path(module).name, binary):
            if entry.suffix == ".js" and entry.is_file():
                return [node, str(entry), *args]
        if language == "typescript" and os.name != "nt":
            return [program, *args]
        if language == "python" and (script := _venv_pyright(binary.parent.parent)):
            return [node, str(script), *args]
    return []


def _venv_pyright(environment: Path) -> Path | None:
    if not environment.is_dir():
        return None
    sites = (environment / "Lib/site-packages", *sorted(environment.glob("lib/python*/site-packages")))
    return next((entry for site in sites if (entry := site / "pyright/dist/langserver.index.js").is_file()), None)


class Server:
    def __init__(self, process: asyncio.subprocess.Process):
        assert process.stdin is not None and process.stdout is not None
        self.input = process.stdin
        self.output = process.stdout
        self.sequence = 0

    async def write(self, obj: dict, *, lsp: bool) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.input.write((f"Content-Length: {len(body)}\r\n\r\n".encode() + body) if lsp else body + b"\n")
        await self.input.drain()

    async def read(self) -> dict:
        header = await self.output.readuntil(b"\r\n\r\n")
        lengths = [line.partition(b":")[2].strip() for line in header.splitlines()
                   if line.lower().startswith(b"content-length:")]
        if len(lengths) != 1 or not 0 < int(lengths[0]) <= 4_000_000:
            raise ValueError("Invalid language server message length")
        return json.loads(await self.output.readexactly(int(lengths[0])))

    async def ts(self, command: str, arguments: dict) -> dict:
        self.sequence += 1
        await self.write({"seq": self.sequence, "type": "request", "command": command, "arguments": arguments}, lsp=False)
        while True:
            response = await self.read()
            if response.get("type") == "response" and response.get("request_seq") == self.sequence:
                if not response.get("success"):
                    raise ValueError("TypeScript could not check this document")
                return response

    async def lsp(self, method: str, params: dict, **extra) -> None:
        await self.write({"jsonrpc": "2.0", "method": method, "params": params, **extra}, lsp=True)

    async def py_message(self) -> dict:
        while True:
            packet = await self.read()
            if "id" not in packet or "method" not in packet:
                return packet
            result = None
            if packet["method"] == "workspace/configuration":
                result = [None for _ in packet["params"]["items"]]
            await self.write({"jsonrpc": "2.0", "id": packet["id"], "result": result}, lsp=True)


def _uri_key(uri: str) -> str:
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return ""
    authority = "//" + parts.netloc if parts.netloc and parts.netloc.lower() != "localhost" else ""
    path = unquote(parts.path)
    if os.name == "nt" and path.startswith("/") and path[2:3] == ":":
        path = path[1:]
    return os.path.normcase(authority + path)


async def _python(server: Server, root: Path, edits: list[FileEdit]) -> tuple[dict, dict]:
    await server.lsp("initialize", {"processId": os.getpid(), "rootUri": root.as_uri(),
        "workspaceFolders": [{"uri": root.as_uri(), "name": root.name}], "capabilities": {
            "textDocument": {"publishDiagnostics": {"versionSupport": True}}}}, id=1)
    while (packet := await server.py_message()).get("id") != 1:
        pass
    if "error" in packet:
        raise ValueError("Pyright initialization failed")
    await server.lsp("initialized", {})
    executable = Path("Scripts/python.exe" if os.name == "nt" else "bin/python")
    interpreter = next((root / env / executable for env in (".venv", "venv") if (root / env / executable).is_file()),
                       Path(sys.executable))
    await server.lsp("workspace/didChangeConfiguration", {"settings": {"python": {
        "pythonPath": str(interpreter), "analysis": {"diagnosticMode": "openFilesOnly"}}}})
    versions = []
    by_uri = {_uri_key(e.path.as_uri()): e.path for e in edits}
    for version in (1, 2):
        for edit in edits:
            document = {"uri": edit.path.as_uri(), "version": version}
            if version == 1:
                await server.lsp("textDocument/didOpen", {"textDocument": {**document, "languageId": "python", "text": edit.before}})
            else:
                await server.lsp("textDocument/didChange", {"textDocument": document, "contentChanges": [{"text": edit.after}]})
        result = {}
        while len(result) < len(edits):
            packet = await server.py_message()
            params = packet.get("params", {})
            path = by_uri.get(_uri_key(params.get("uri", "")))
            if packet.get("method") == "textDocument/publishDiagnostics" and path and params.get("version") == version:
                result[path] = [Diagnostic(d["range"]["start"]["line"] + 1, d["range"]["start"]["character"] + 1,
                                           str(d.get("code", "")), d["message"]) for d in params["diagnostics"]
                                if d.get("severity") == 1]
        versions.append(result)
    return versions[0], versions[1]


async def _typescript(server: Server, root: Path, edits: list[FileEdit]) -> tuple[dict, dict]:
    opened = [{"file": str(e.path), "fileContent": e.before, "projectRootPath": str(root)} for e in edits]
    await server.ts("updateOpen", {"openFiles": opened})
    versions = []
    for version in (1, 2):
        if version == 2:
            changes = []
            for edit in edits:
                lines = edit.before.split("\n")
                end = {"line": len(lines), "offset": len(lines[-1].encode("utf-16-le")) // 2 + 1}
                changes.append({"fileName": str(edit.path), "textChanges": [
                    {"start": {"line": 1, "offset": 1}, "end": end, "newText": edit.after}]})
            await server.ts("updateOpen", {"changedFiles": changes})
        result = {}
        for edit in edits:
            errors = []
            for command in ("syntacticDiagnosticsSync", "semanticDiagnosticsSync"):
                answer = await server.ts(command, {"file": str(edit.path)})
                for d in answer["body"]:
                    if d.get("category") == "error":
                        errors.append(Diagnostic(d["start"]["line"], d["start"]["offset"], str(d["code"]), d["text"]))
            result[edit.path] = errors
        versions.append(result)
    return versions[0], versions[1]


async def check_versions(language: str, root: Path, workspace: Path, edits: list[FileEdit]) -> tuple[dict, dict] | None:
    command = checker_command(language, root, workspace)
    if not command:
        return None
    process = await asyncio.create_subprocess_exec(*command, cwd=root, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        server = Server(process)
        return await (_python(server, root, edits) if language == "python" else _typescript(server, root, edits))
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()
