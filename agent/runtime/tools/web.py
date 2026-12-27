"""web tools: search_web, fetch_url, web_extract, opt-in extract_url (Exa + SearXNG, optional DeepSeek)."""

import asyncio
import atexit
import hashlib
import html
import ipaddress
import json
import ntpath
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from contextlib import ExitStack
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable

from ...sandbox.windows_job import WindowsJob
from ...sandbox.wsl import wsl_distribution
from ..bounded_artifacts import positive_int_env
from ..process_env import hidden_process_creationflags, inherited_environment

try:
    import httpx
except ImportError:  # pragma: no cover - exercised by monkeypatch in tests
    httpx = None

_HTML_PARSER_UNSET = object()
BeautifulSoup: Any = _HTML_PARSER_UNSET
markdownify_html: Any = _HTML_PARSER_UNSET


def _get_beautiful_soup() -> Any:
    global BeautifulSoup
    if BeautifulSoup is _HTML_PARSER_UNSET:
        try:
            from bs4 import BeautifulSoup as _BeautifulSoup
            BeautifulSoup = _BeautifulSoup
        except ImportError:  # pragma: no cover - optional dependency
            BeautifulSoup = None
    return BeautifulSoup


def _get_markdownify_html() -> Any:
    global markdownify_html
    if markdownify_html is _HTML_PARSER_UNSET:
        try:
            from markdownify import markdownify as _markdownify_html
            markdownify_html = _markdownify_html
        except ImportError:  # pragma: no cover - optional dependency
            markdownify_html = None
    return markdownify_html

from ..network import active_proxy_for_url
from ..tool_execution import PartialResult
from ..tool_failure import ToolFailure
from .approval import normalized_origin
from ..public_fetch import NonTextPage, PageTLSContext, TextDownload, fetch_page_text, page_wire_url, private_url_origins
from .registry import ToolDef, ToolRegistry
from .image_search import register_image_search
from .search_image_reader import load_search_image

_BROWSER_EXTRACT_STATUS_ARGUMENT = "__astra_browser_extractor_status__"
_DEFAULT_EXTRACT_SCRIPT = (
    "if command -v extract >/dev/null 2>&1; then "
    f"if [ \"$1\" = '{_BROWSER_EXTRACT_STATUS_ARGUMENT}' ]; then command -v extract; "
    "else exec extract \"$1\"; fi; "
    "elif [ -x \"$HOME/bin/extract\" ]; then "
    f"if [ \"$1\" = '{_BROWSER_EXTRACT_STATUS_ARGUMENT}' ]; then echo \"$HOME/bin/extract\"; "
    "else exec \"$HOME/bin/extract\" \"$1\"; fi; "
    "else echo 'ERROR: extract not found in PATH or $HOME/bin/extract' >&2; exit 127; fi"
)
_DEFAULT_WSL_EXTRACT_ARGV = ("wsl", "sh", "-lc", _DEFAULT_EXTRACT_SCRIPT, "extract")
_DEFAULT_POSIX_EXTRACT_ARGV = ("bash", "-lc", _DEFAULT_EXTRACT_SCRIPT, "extract")
_DEFAULT_EXTRACT_SCRIPT_QUOTED = _DEFAULT_EXTRACT_SCRIPT.replace('"', '\\"')
DEFAULT_WSL_EXTRACT_CMD = f'wsl sh -lc "{_DEFAULT_EXTRACT_SCRIPT_QUOTED}" extract'
DEFAULT_POSIX_EXTRACT_CMD = f'bash -lc "{_DEFAULT_EXTRACT_SCRIPT_QUOTED}" extract'
_POSIX_LEGACY_EXTRACT_SCRIPT = 'eval "$1 \\"\\$2\\""'
_POSIX_LEGACY_STATUS_SCRIPT = 'eval "$1"'
_WINDOWS_LEGACY_URL_ENV = "ASTRA_BROWSER_EXTRACT_URL"
_WINDOWS_LEGACY_UNSUPPORTED_URL_CHARS = frozenset({'"', "\r", "\n", "\0"})
_WINDOWS_LEGACY_CMD_PREFIX = ("cmd.exe", "/D", "/V:OFF", "/S", "/C")
_WEB_EXTRACT_RECOVERY_CANDIDATES = 2
_SEARCH_RESULT_URL_RE = re.compile(r"(?im)^\s*URL:\s*(https?://\S+)\s*$")
_MARKUP_RE = re.compile(r"<[a-zA-Z!/][^<>]*>")
_BROWSER_EXTRACT_TIMEOUT = "[Browser Error] Browser extractor timed out (60s)"
_NO_MATCH_NOTE = "No match is not proof that nothing exists; try other words, another provider or a known source."
_RETRYABLE_HTTP_STATUS = frozenset({408, 425, 429})
# A host name that does not resolve and a rejected certificate fail the same way again.
_LASTING_CONNECT_CAUSES = (socket.gaierror, ssl.SSLCertVerificationError)
# DeepSeek Search and Fetch: used only when named (provider=deepseek or a configured
# default), never by an automatic route, because every successful request is billed.
_DEEPSEEK_TOOLS_URL = "https://api.deepseek.com/v1/tools"
_DEEPSEEK_QUERY_MAX_CHARS = 128
_DEEPSEEK_FETCH_URL_MAX_CHARS = 8192
_DEEPSEEK_TEXT_CHARS = 1200
# Seconds before the single repeat of a 408, 429 or 5xx answer, which DeepSeek asks for.
_DEEPSEEK_RETRY_DELAY = 1.0
_DEEPSEEK_STATUS_MEANINGS = {
    400: "bad request",
    401: "the API key was rejected",
    402: "insufficient balance; the DeepSeek account needs a top-up",
    403: "DeepSeek's fetch policy refused this URL",
    404: "DeepSeek found no usable content at this URL",
    408: "DeepSeek timed out reading the request",
    413: "request too large",
    429: "rate limited; DeepSeek allows 5 requests per second per account",
}


# ---------------------------------------------------------------------------
# Module-level browser extract factories (shared by web tools + browser tools)
# ---------------------------------------------------------------------------


def resolve_browser_extract_command(command: str | None = None) -> str:
    """Resolve the compatibility shell command string or portable default.

    Extractor execution also supports the preferred JSON-array setting
    ``BROWSER_EXTRACT_ARGV`` through ``_resolve_browser_extract_argv``. This
    string-returning helper remains for integrations that inspect the legacy
    ``BROWSER_EXTRACT_CMD`` / ``WSL_EXTRACT_CMD`` resolution.
    """
    if command and command.strip():
        return command.strip()
    configured = os.getenv("BROWSER_EXTRACT_CMD", "").strip()
    if configured:
        return configured
    legacy = os.getenv("WSL_EXTRACT_CMD", "").strip()
    if legacy:
        return legacy
    if sys.platform == "win32":
        return DEFAULT_WSL_EXTRACT_CMD
    return DEFAULT_POSIX_EXTRACT_CMD


def _legacy_extract_argv(command: str) -> tuple[str, ...]:
    """Wrap a legacy shell command while keeping the URL out of shell text."""
    if sys.platform == "win32":
        return (
            *_WINDOWS_LEGACY_CMD_PREFIX,
            f'{command} "%{_WINDOWS_LEGACY_URL_ENV}%"',
        )
    return (
        "bash", "-lc", _POSIX_LEGACY_EXTRACT_SCRIPT,
        "browser-extractor", command,
    )


def _legacy_status_argv(command: str) -> tuple[str, ...]:
    """Wrap an explicit status command without adding a URL or sentinel."""
    if sys.platform == "win32":
        return (*_WINDOWS_LEGACY_CMD_PREFIX, command)
    return (
        "bash", "-lc", _POSIX_LEGACY_STATUS_SCRIPT,
        "browser-extractor-status", command,
    )


class _WindowsLegacyBrowserProcess:
    """Run CMD's command text without C-runtime argv quoting or pipe workers."""

    def __init__(self, argv: tuple[str, ...], env: dict[str, str] | None):
        if len(argv) != 6 or argv[:5] != _WINDOWS_LEGACY_CMD_PREFIX:
            raise ValueError("Invalid Windows legacy extractor command wrapper")
        # An explicit CreateProcess application name does not search PATH.
        # Match Python's Windows shell resolution without consulting cwd/PATH.
        executable = os.environ.get("COMSPEC") or ntpath.join(
            os.environ.get("SystemRoot", ""), "System32", "cmd.exe",
        )
        if not ntpath.isabs(executable) or not ntpath.splitdrive(executable)[0]:
            raise FileNotFoundError("Windows CMD requires an absolute COMSPEC or SystemRoot path")
        # /S removes just the outer pair. Popen must receive a string: passing
        # argv to asyncio would apply list2cmdline and add literal backslashes.
        # The URL remains in the child environment, outside this command text.
        # CMD must wait before it can spawn the configured extractor, so the
        # entire Windows process tree joins our Job before it starts running.
        command_line = (
            'cmd.exe /D /V:OFF /S /C "set /p "__ASTRA_BROWSER_START_GATE=" >nul && '
            f'{argv[-1]}"'
        )
        self._files = ExitStack()
        self._closed = False
        self._process: subprocess.Popen[bytes] | None = None
        self._job: WindowsJob | None = None
        try:
            self._stdout = self._files.enter_context(tempfile.TemporaryFile())
            self._stderr = self._files.enter_context(tempfile.TemporaryFile())
            self._process = subprocess.Popen(
                command_line,
                executable=executable,
                shell=False,
                stdin=subprocess.PIPE,
                stdout=self._stdout,
                stderr=self._stderr,
                env=env,
                creationflags=hidden_process_creationflags(),
            )
            self._job = WindowsJob.create(
                process_handle=int(getattr(self._process, "_handle")),
                memory_mb=None,
                cpu_seconds=None,
                max_processes=64,
            )
            assert self._process.stdin is not None
            self._process.stdin.write(b"1\n")
            self._process.stdin.close()
        except BaseException:
            self._close()
            raise

    @property
    def returncode(self) -> int | None:
        return self._process.returncode if self._process is not None else None

    async def communicate(self) -> tuple[bytes, bytes]:
        assert self._process is not None
        try:
            while self._process.poll() is None:
                await asyncio.sleep(0.01)
            self._stdout.seek(0)
            self._stderr.seek(0)
            return self._stdout.read(), self._stderr.read()
        finally:
            self._close()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # No background communicate thread survives cancellation. Close the
        # Job first to stop remaining Windows descendants, then reap the parent.
        try:
            if self._job is not None:
                self._job.close()
        finally:
            try:
                if self._process is not None:
                    if self._process.poll() is None:
                        self._process.kill()
                    self._process.wait()
                    if self._process.stdin is not None:
                        self._process.stdin.close()
            finally:
                self._files.close()


async def _create_windows_legacy_subprocess(
    *argv: str, env: dict[str, str] | None = None,
) -> _WindowsLegacyBrowserProcess:
    # Construction contains no suspension point, so cancellation cannot lose
    # a newly spawned process before communicate owns its cleanup.
    return _WindowsLegacyBrowserProcess(argv, env)


def _parse_browser_extract_argv(value: str) -> tuple[str, ...]:
    """Parse the explicit JSON argv configuration without shell tokenization."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("BROWSER_EXTRACT_ARGV must be a JSON array of strings") from exc
    if (
        not isinstance(parsed, list)
        or not parsed
        or any(not isinstance(item, str) or not item or "\0" in item for item in parsed)
    ):
        raise ValueError("BROWSER_EXTRACT_ARGV must be a non-empty JSON array of non-empty strings")
    return tuple(parsed)


def _resolve_browser_extract_argv(command: str | None = None) -> tuple[tuple[str, ...], str]:
    """Return ``(argv, kind)`` for built-in, JSON argv, or legacy shell config."""
    if command and command.strip():
        kind = "legacy_windows" if sys.platform == "win32" else "legacy"
        return _legacy_extract_argv(command.strip()), kind

    configured_argv = os.getenv("BROWSER_EXTRACT_ARGV", "").strip()
    if configured_argv:
        return _parse_browser_extract_argv(configured_argv), "json"

    configured_command = os.getenv("BROWSER_EXTRACT_CMD", "").strip()
    if configured_command:
        kind = "legacy_windows" if sys.platform == "win32" else "legacy"
        return _legacy_extract_argv(configured_command), kind
    legacy_command = os.getenv("WSL_EXTRACT_CMD", "").strip()
    if legacy_command:
        kind = "legacy_windows" if sys.platform == "win32" else "legacy"
        return _legacy_extract_argv(legacy_command), kind

    if sys.platform == "win32":
        if wsl_distribution() is None:
            raise ValueError(
                "No browser extractor is set up: the built-in one runs in WSL, which has no usable distribution on this "
                "computer. BROWSER_EXTRACT_ARGV can name another one."
            )
        return _DEFAULT_WSL_EXTRACT_ARGV, "builtin"
    return _DEFAULT_POSIX_EXTRACT_ARGV, "builtin"


def create_browser_extract_fn(command: str | None = None):
    """Create an async extract function for the configured browser extractor.

    Returns ``async (url: str, max_length: int) -> str`` suitable for
    ``LegacyBrowserExtractBackend``.  No caching — callers (browser session
    manager) manage their own snapshot state.
    """
    try:
        command_argv, command_kind = _resolve_browser_extract_argv(command)
    except ValueError as exc:
        command_error = str(exc)
        command_argv = ()
        command_kind = ""
    else:
        command_error = ""

    async def _extract(url: str, max_length: int = 12000) -> str:
        if not url or not str(url).strip():
            return "[Browser Error] url is required"
        if command_error:
            return f"[Browser Error] {command_error}"
        url_text = str(url)
        if (
            command_kind == "legacy_windows"
            and any(char in url_text for char in _WINDOWS_LEGACY_UNSUPPORTED_URL_CHARS)
        ):
            return (
                "[Browser Error] Windows legacy browser extractor URL contains unsupported "
                "raw quote or line-control characters; percent-encode them or use BROWSER_EXTRACT_ARGV"
            )
        windows_process: _WindowsLegacyBrowserProcess | None = None
        try:
            process_argv = command_argv
            process_kwargs = {}
            if command_kind == "legacy_windows":
                child_env = inherited_environment()
                # The closing CMD quote is also consumed by the target's
                # Windows argv parser: double terminal backslashes before it.
                trailing_backslashes = len(url_text) - len(url_text.rstrip("\\"))
                child_env[_WINDOWS_LEGACY_URL_ENV] = url_text + "\\" * trailing_backslashes
                process_kwargs["env"] = child_env
            else:
                process_argv = (*command_argv, url_text)
            if command_kind == "legacy_windows":
                windows_process = await _create_windows_legacy_subprocess(*process_argv, **process_kwargs)
                proc = windows_process
            else:
                proc = await asyncio.create_subprocess_exec(
                    *process_argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=hidden_process_creationflags(),
                )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
            text = stdout.decode("utf-8", errors="replace").strip()
            err = stderr.decode("utf-8", errors="replace").strip()
            if proc.returncode != 0:
                return f"[Browser Error] Browser extractor failed (exit {proc.returncode}): {err[:300]}"
            if not text:
                return f"[Browser Error] Browser extractor returned empty content. stderr: {err[:300]}"
            if max_length > 0 and len(text) > max_length:
                text = text[:max_length] + "\n…[truncated]"
            return text
        except asyncio.TimeoutError:
            return _BROWSER_EXTRACT_TIMEOUT
        except Exception as e:
            return f"[Browser Error] Browser extractor failed: {e}"
        finally:
            if windows_process is not None:
                windows_process._close()

    return _extract


def create_browser_status_fn(command: str | None = None):
    """Create an async status function for the configured browser extractor.

    Returns ``async () -> tuple[bool, str]`` suitable for
    ``LegacyBrowserExtractBackend``.
    """
    command_argv: tuple[str, ...]
    try:
        command_argv, command_kind = _resolve_browser_extract_argv(command)
    except ValueError as exc:
        command_error = str(exc)
        command_argv = ()
        command_kind = ""
    else:
        command_error = ""
    status_command = os.getenv("BROWSER_EXTRACT_STATUS_CMD", "").strip()

    async def _status() -> tuple[bool, str]:
        if command_error:
            return False, command_error
        if not command_argv:
            return False, "Browser extractor command is empty"
        if command_kind != "builtin" and not status_command:
            executable = os.path.expanduser(command_argv[0])
            if os.path.isfile(executable) or shutil.which(executable):
                return True, f"Browser extractor ready: {command_argv[0]}"
            return False, f"Browser extractor unavailable: {command_argv[0]}"

        status_argv = (
            (*command_argv, _BROWSER_EXTRACT_STATUS_ARGUMENT)
            if command_kind == "builtin"
            else _legacy_status_argv(status_command)
        )
        windows_process: _WindowsLegacyBrowserProcess | None = None
        try:
            if sys.platform == "win32" and command_kind != "builtin":
                windows_process = await _create_windows_legacy_subprocess(*status_argv)
                proc = windows_process
            else:
                proc = await asyncio.create_subprocess_exec(
                    *status_argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=hidden_process_creationflags(),
                )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            output = stdout.decode("utf-8", errors="replace").strip()
            error = stderr.decode("utf-8", errors="replace").strip()
            if proc.returncode == 0:
                detail = output.splitlines()[0] if output else command_argv[0]
                return True, f"Browser extractor available: {detail}"
            detail = error or output or f"exit {proc.returncode}"
            return False, f"Browser extractor unavailable: {detail[:300]}"
        except asyncio.TimeoutError:
            return False, "Browser extractor status check timed out"
        except Exception as e:
            return False, f"Browser extractor status check failed: {e}"
        finally:
            if windows_process is not None:
                windows_process._close()

    return _status


# Compatibility aliases retained for existing callers and configuration docs.
create_wsl_extract_fn = create_browser_extract_fn
create_wsl_status_fn = create_browser_status_fn


def resolve_exa_api_key() -> tuple[str, str]:
    """Resolve Exa credentials from Astra's environment or an explicit dotenv.

    ``EXA_API_KEY`` has priority. ``EXA_ENV_FILE`` may point at a dotenv file
    outside the project when the user configures one explicitly; only the
    EXA_API_KEY entry is read and the secret is never included in diagnostics.
    """
    direct = os.getenv("EXA_API_KEY", "").strip()
    if direct:
        return direct, "EXA_API_KEY"

    source_file = os.getenv("EXA_ENV_FILE", "").strip()
    if not source_file:
        return "", "not configured"
    try:
        from dotenv import dotenv_values

        value = dotenv_values(Path(source_file)).get("EXA_API_KEY")
    except (ImportError, OSError, UnicodeError, ValueError):
        value = None
    resolved = str(value or "").strip()
    return (resolved, "EXA_ENV_FILE (EXA_API_KEY)") if resolved else ("", "EXA_ENV_FILE missing EXA_API_KEY")


def exa_configuration_status() -> tuple[bool, str]:
    key, source = resolve_exa_api_key()
    return bool(key), source


def deepseek_tools_configured() -> bool:
    """Whether DEEPSEEK_API_KEY, which DeepSeek Search and Fetch reuse, is set."""
    return bool(os.getenv("DEEPSEEK_API_KEY", "").strip())


_PROXY_DNS_RANGE = ipaddress.ip_network("198.18.0.0/15")


async def _public_url_problem(url: str, *, browser: bool = False) -> str:
    """Return "" for a safe public URL, otherwise why it is rejected.

    "scheme": not a full http(s) URL. "unresolved": the host name did not
    resolve. "private": credentials, localhost, or a private/internal target.
    Every non-empty answer is a rejection; the names only pick the wording.
    """
    try:
        parsed = urllib.parse.urlparse(page_wire_url(url))
    except ValueError:
        return "scheme"
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return "scheme"
    if parsed.username or parsed.password:
        return "private"

    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return "private"

    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, host, parsed.port or (443 if parsed.scheme == "https" else 80)
            )
        except (OSError, socket.gaierror):
            return "unresolved"
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                return "private"
        if not addresses:
            return "unresolved"
        # Only a name resolved entirely through a proxy's fake-IP pool gets
        # this exception. Numeric URLs and the static fetcher stay unchanged.
        if browser and all(address in _PROXY_DNS_RANGE for address in addresses):
            return ""

    return "" if all(address.is_global for address in addresses) else "private"


async def page_permission(args: dict, *, timeout: float = 3, browser: bool = False) -> dict | None:
    url = str(args.get("url") or "")
    try:
        check = _public_url_problem(url, browser=True) if browser else _public_url_problem(url)
        problem = await asyncio.wait_for(check, timeout=timeout)
    except TimeoutError:
        # The browser handles unresolved names. Static fetch still pins its destination.
        return None
    if problem != "private":
        return None
    return {"kind": "private_web", "scope": "private-web:" + normalized_origin(url),
            "operation": "Read a private network page", "target": url,
            "reason": "This address can access local or private network services",
            "detail": "Approval covers this origin only; redirects to another origin require separate permission."}


def grant_page(args: dict, request: dict, decision: str):
    token = private_url_origins.set(private_url_origins.get() | {normalized_origin(str(args.get("url") or ""))})
    return lambda: private_url_origins.reset(token)


async def _is_safe_public_url(url: str) -> bool:
    """Reject credentials, localhost, and private/internal network targets."""
    return not await _public_url_problem(url)


class _WebText(str):
    """Carry only received text, never echoed arguments, errors or local cache paths."""

    parts: tuple[str, ...]

    def __new__(cls, text: str, *parts: str):
        result = super().__new__(cls, text)
        result.parts = parts
        return result


class _PartialWebText(_WebText, PartialResult):
    pass


def _public_parts(text: str) -> tuple[str, ...]:
    return text.parts if isinstance(text, _WebText) and not private_url_origins.get() else ()


def _public_peer(response, proxy_url: str | None) -> bool:
    # A search service can run locally. A proxy's address says nothing about its destination.
    if proxy_url:
        return False
    try:
        peer = response.extensions["network_stream"].get_extra_info("server_addr")
        return bool(peer and ipaddress.ip_address(peer[0]).is_global)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


class _TransportError(str):
    """A request error message that also records whether trying again can help."""

    retryable: bool = False
    non_text: bool = False
    status: int | None = None


def _is_transient_error(exc: BaseException) -> bool:
    """True for a timeout, a refused or dropped connection, and a 5xx/408/425/429 answer."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None and isinstance(exc, urllib.error.HTTPError):
        status = exc.code
    if isinstance(status, int):
        return status >= 500 or status in _RETRYABLE_HTTP_STATUS
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, _LASTING_CONNECT_CAUSES):
            return False
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    if httpx is not None:
        if isinstance(exc, (httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
            return False
        if isinstance(exc, httpx.TransportError):
            return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, OSError) and not isinstance(exc.reason, _LASTING_CONNECT_CAUSES)
    return isinstance(exc, (TimeoutError, ConnectionError))


def _transport_error(exc: BaseException) -> _TransportError:
    # httpx timeouts carry no text; name the exception instead of losing the cause.
    error = _TransportError(str(exc) or type(exc).__name__)
    error.retryable = _is_transient_error(exc)
    error.non_text = isinstance(exc, NonTextPage)
    return error


def _retryable(error: object) -> bool:
    return bool(getattr(error, "retryable", False))


def _deepseek_status_error(status: int, body: str, api_key: str) -> _TransportError:
    """Describe a non-2xx DeepSeek answer without repeating the API key."""
    meaning = _DEEPSEEK_STATUS_MEANINGS.get(status, "")
    if 300 <= status < 400:
        meaning = "redirect not followed; check DEEPSEEK_TOOLS_URL"
    elif not meaning and status >= 500:
        meaning = "server error"
    detail = ""
    # A rejected-key message can quote part of the key, so a 401 keeps only its status.
    if status != 401:
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            error = parsed.get("error")
            text = error.get("message") if isinstance(error, dict) else error
            if not isinstance(text, str):
                text = parsed.get("message")
            if isinstance(text, str):
                if api_key:
                    text = text.replace(api_key, "[redacted]")
                detail = " ".join(text.split())[:200]
    message = f"HTTP {status}" + (f" ({meaning})" if meaning else "") + (f": {detail}" if detail else "")
    result = _TransportError(message)
    result.status = status
    result.retryable = status in {408, 429} or status >= 500
    return result


class SearchProviderState:
    """Mutable process-local default controlled by the /search command."""

    VALID = ("auto", "exa", "searxng", "deepseek")

    def __init__(self, provider: str = "auto"):
        self.set(provider)

    def set(self, provider: str) -> str:
        normalized = (provider or "auto").strip().lower()
        if normalized not in self.VALID:
            raise ValueError(f"Unknown search provider: {provider}")
        self.provider = normalized
        return normalized


def register_web_tools(registry: ToolRegistry, sandbox, default_provider: str | None = None, *,
                       background_guard: Callable[[], str] | None = None,
                       send_guard: Callable[[], str] | None = None) -> SearchProviderState:
    """Register web tools. A send guard checks each hop without changing the web access policy."""
    async def check_hop(_request) -> None:
        check_request()  # Redirects included.

    def check_request() -> None:
        if send_guard is not None and (httpx is None or send_guard()):
            raise PermissionError("Background check stopped")
        # A single tool can issue several requests (provider fallback, retries, page redirects).
        if background_guard is not None and (httpx is None or background_guard()):
            raise PermissionError("Background research stopped")

    searxng_url = os.getenv("SEARXNG_URL", "http://localhost:8080").rstrip("/")
    firecrawl_api_key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    configured_firecrawl_url = os.getenv("FIRECRAWL_URL", "").strip()
    firecrawl_url = (
        configured_firecrawl_url
        or ("https://api.firecrawl.dev" if firecrawl_api_key else "http://localhost:3002")
    ).rstrip("/")
    firecrawl_configured = bool(firecrawl_api_key or configured_firecrawl_url)
    browser_extract_fn = create_browser_extract_fn()
    browser_status_fn = create_browser_status_fn()
    search_cache_ttl = positive_int_env("WEB_SEARCH_CACHE_TTL", 600)
    url_cache_ttl = positive_int_env("WEB_URL_CACHE_TTL", 1800)
    search_timeout = positive_int_env("WEB_SEARCH_TIMEOUT", 8)
    url_timeout = positive_int_env("WEB_URL_TIMEOUT", 12)
    cache_max_entries = positive_int_env("WEB_CACHE_MAX_ENTRIES", 256)
    inline_fetch_timeout_ms = positive_int_env("WEB_INLINE_FETCH_TIMEOUT", 3000)
    firecrawl_timeout = positive_int_env("FIRECRAWL_TIMEOUT", 60)
    exa_api_url = os.getenv("EXA_API_URL", "https://api.exa.ai").rstrip("/")
    exa_timeout = positive_int_env("EXA_SEARCH_TIMEOUT", 15)
    tavily_api_url = os.getenv("TAVILY_API_URL", "https://api.tavily.com").rstrip("/")
    parallel_api_url = os.getenv("PARALLEL_API_URL", "https://api.parallel.ai").rstrip("/")
    extract_api_timeout = positive_int_env("WEB_EXTRACT_API_TIMEOUT", 30)
    configured_extract_provider = os.getenv("WEB_EXTRACT_PROVIDER", "auto").strip().lower() or "auto"
    extract_cache_dir = Path(os.getenv("WEB_EXTRACT_CACHE_DIR", ".astra/cache/web")).expanduser()
    configured_provider = default_provider or os.getenv("WEB_SEARCH_PROVIDER", "auto")
    search_provider_state = SearchProviderState(configured_provider)
    exa_search_type = os.getenv("EXA_SEARCH_TYPE", "auto").strip().lower() or "auto"
    deepseek_tools_url = os.getenv("DEEPSEEK_TOOLS_URL", "").strip().rstrip("/") or _DEEPSEEK_TOOLS_URL
    deepseek_search_timeout = positive_int_env("DEEPSEEK_SEARCH_TIMEOUT", 15)

    search_cache: OrderedDict[str, tuple[float, str]] = OrderedDict()
    url_cache: OrderedDict[str, tuple[float, str]] = OrderedDict()
    shared_clients = {}
    public_response = ContextVar("public_search_response", default=False)
    atexit.register(_close_httpx_clients_sync, shared_clients)
    # ── helpers ────────────────────────────────────────────────────

    def _is_chinese(text: str) -> bool:
        return bool(re.search(r"[\u4e00-\u9fff]", text))

    def _cache_get(cache: OrderedDict[str, tuple[float, str]], key: str, ttl: int) -> str | None:
        if ttl <= 0:
            return None
        item = cache.get(key)
        if not item:
            return None
        created_at, value = item
        if time.monotonic() - created_at > ttl:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return value

    def _cache_set(cache: OrderedDict[str, tuple[float, str]], key: str, value: str, ttl: int) -> None:
        if ttl > 0:
            cache[key] = (time.monotonic(), value)
            cache.move_to_end(key)
            while len(cache) > cache_max_entries:
                cache.popitem(last=False)

    def _client_kwargs(timeout: int, proxy_url: str | None) -> dict:
        kwargs = {
            "timeout": timeout,
            "follow_redirects": background_guard is None,
            "trust_env": False,
            "headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
                )
            },
        }
        if proxy_url:
            kwargs["proxy"] = proxy_url
        if send_guard is not None:
            kwargs["event_hooks"] = {"request": [check_hop]}
        return kwargs

    async def _http_get(
        url: str,
        timeout: int = 20,
        *,
        require_same_origin: bool = False,
    ) -> tuple[str | None, str | None]:
        """Async HTTP GET. Returns (body, error)."""
        check_request()
        if httpx is None:
            return await asyncio.to_thread(
                _http_get_urllib,
                url,
                timeout,
                active_proxy_for_url(url),
                require_same_origin,
            )
        try:
            proxy_url = active_proxy_for_url(url)
            client_key = proxy_url or "direct"
            if client_key not in shared_clients:
                shared_clients[client_key] = httpx.AsyncClient(
                    **_client_kwargs(max(search_timeout, url_timeout), proxy_url)
                )
            resp = await shared_clients[client_key].get(url, timeout=timeout)
            public_response.set(_public_peer(resp, proxy_url))
            if hasattr(resp, "raise_for_status"):
                resp.raise_for_status()
            if require_same_origin:
                final_url = str(getattr(resp, "url", "") or "")
                if normalized_origin(final_url) != normalized_origin(url):
                    return None, f"Cross-origin redirect blocked: {url} -> {final_url or '(unknown)'}"
            return resp.text, None
        except Exception as e:
            return None, _transport_error(e)

    from ..approval_policy import PolicyDenied, current as active_policy

    async def _page_get(url: str, timeout: int = 20, *, require_same_origin: bool = False) -> tuple[str | None, str | None]:
        if httpx is None:
            return None, "Safe page fetching requires httpx; install Astra's HTTP dependencies"
        try:
            proxy_url = active_proxy_for_url(url)
            def client_for(target: str):
                check_request()
                assert httpx is not None
                key = "page:" + normalized_origin(target) + ":" + (proxy_url or "direct")
                if key not in shared_clients:
                    kwargs = _client_kwargs(timeout, proxy_url)
                    kwargs["follow_redirects"] = False
                    kwargs["verify"] = PageTLSContext(urllib.parse.urlsplit(target).hostname or "")
                    shared_clients[key] = httpx.AsyncClient(**kwargs)
                return shared_clients[key]
            return await fetch_page_text(client_for, url, timeout=timeout,
                                         same_origin=require_same_origin, public_only=background_guard is not None), None
        except PolicyDenied:
            raise
        except Exception as exc:
            return None, _transport_error(exc)

    async def _http_post_json(
        url: str,
        payload: dict,
        headers: dict[str, str],
        timeout: int,
    ) -> tuple[dict | None, str | None]:
        check_request()
        if httpx is None:
            try:
                data = await asyncio.to_thread(
                    _http_post_json_urllib,
                    url,
                    payload,
                    timeout,
                    headers,
                    active_proxy_for_url(url),
                )
                return data, None
            except Exception as exc:
                return None, _transport_error(exc)
        try:
            proxy_url = active_proxy_for_url(url)
            client_key = proxy_url or "direct"
            if client_key not in shared_clients:
                shared_clients[client_key] = httpx.AsyncClient(
                    **_client_kwargs(max(search_timeout, url_timeout, exa_timeout), proxy_url)
                )
            response = await shared_clients[client_key].post(
                url,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
            response.raise_for_status()
            public_response.set(_public_peer(response, proxy_url))
            return response.json(), None
        except Exception as exc:
            return None, _transport_error(exc)

    async def _http_post_status(
        url: str,
        payload: dict,
        headers: dict[str, str],
        timeout: int,
    ) -> tuple[int, str]:
        """POST JSON and return (status, body) without following a redirect."""
        check_request()
        if httpx is None:
            return await asyncio.to_thread(
                _http_post_status_urllib,
                url,
                payload,
                timeout,
                headers,
                active_proxy_for_url(url),
            )
        proxy_url = active_proxy_for_url(url)
        client_key = proxy_url or "direct"
        if client_key not in shared_clients:
            shared_clients[client_key] = httpx.AsyncClient(
                **_client_kwargs(max(search_timeout, url_timeout, exa_timeout), proxy_url)
            )
        response = await shared_clients[client_key].post(
            url,
            json=payload,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        )
        public_response.set(_public_peer(response, proxy_url))
        return response.status_code, response.text

    async def _deepseek_post(endpoint: str, payload: dict, timeout: int) -> tuple[dict | None, str | None]:
        """Call one DeepSeek tools endpoint; returns (data, error) and never names the key."""
        api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if not api_key:
            return None, "DEEPSEEK_API_KEY is not configured"
        url = f"{deepseek_tools_url}/{endpoint}"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        attempt = 0
        while True:
            attempt += 1
            try:
                status, body = await _http_post_status(url, payload, headers, timeout)
            except Exception as exc:
                # A request that timed out or dropped may have run and been billed:
                # report it as retryable instead of sending it again here.
                return None, _transport_error(exc)
            if 200 <= status < 300:
                try:
                    data = json.loads(body)
                except ValueError:
                    return None, "DeepSeek returned a response that is not JSON"
                if not isinstance(data, dict):
                    return None, "DeepSeek returned an invalid response"
                return data, None
            error = _deepseek_status_error(status, body, api_key)
            # DeepSeek asks callers to wait and retry these once; both endpoints only read.
            if error.retryable and attempt == 1:
                await asyncio.sleep(_DEEPSEEK_RETRY_DELAY)
                continue
            return None, error

    def _main_region(soup):
        # Feeds, threads and listings use one <article> per item, so only a
        # lone <article> stands for the whole page.
        articles = soup.find_all("article", limit=2)
        if len(articles) == 1:
            return articles[0]
        return soup.find("main") or soup.body or soup

    def _html_to_text(body: str) -> str:
        if isinstance(body, TextDownload):
            return body
        bs4_cls = _get_beautiful_soup()
        if bs4_cls is not None:
            try:
                soup = bs4_cls(body, "html.parser")
                for node in soup(["script", "style", "noscript", "nav", "footer", "header", "aside"]):
                    node.decompose()
                main = _main_region(soup)
                return re.sub(r"\s+", " ", main.get_text(" ", strip=True)).strip()
            except Exception:
                pass
        body = re.sub(r"<script[^>]*>.*?</script>", " ", body, flags=re.DOTALL | re.IGNORECASE)
        body = re.sub(r"<style[^>]*>.*?</style>", " ", body, flags=re.DOTALL | re.IGNORECASE)
        body = re.sub(r"<noscript[^>]*>.*?</noscript>", " ", body, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", body)
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    def _html_to_markdown(body: str) -> str:
        """Extract the main HTML region and preserve useful Markdown structure."""
        bs4_cls = _get_beautiful_soup()
        md_fn = _get_markdownify_html()
        if bs4_cls is None or md_fn is None:
            return _html_to_text(body)
        try:
            soup = bs4_cls(body, "html.parser")
            for node in soup(["script", "style", "noscript", "nav", "footer", "header", "aside"]):
                node.decompose()
            main = _main_region(soup)
            markdown = md_fn(
                str(main),
                heading_style="ATX",
                bullets="-",
                strip=["html", "body"],
            )
            markdown = re.sub(r"[ \t]+\n", "\n", markdown)
            markdown = re.sub(r"\n{3,}", "\n\n", markdown)
            return markdown.strip()
        except Exception:
            return _html_to_text(body)

    def _looks_like_spa_or_antibot(body: str, text: str, minimum: int = 120) -> bool:
        if isinstance(body, TextDownload):
            return False
        # Han characters carry more text per character than the Latin
        # prose these heuristics target. Keep explicit size limits literal.
        if len(text) < minimum and len(text) + 2 * len(re.findall(r"[㐀-鿿]", text)) < minimum:
            return True
        lower = body.lower()
        signals = (
            "id=\"root\"",
            "id=\"app\"",
            "__next",
            "nuxt",
            "cloudflare",
            "cf-chl",
            "enable javascript",
            "please enable js",
            "captcha",
        )
        return any(signal in lower for signal in signals) and len(text) < 1000

    def _plain_body(body: str) -> str:
        """Return a plain-text or JSON response as it is, "" for markup."""
        raw = body.strip()
        return raw if raw and not _MARKUP_RE.search(raw) else ""

    async def _cached_url_text(url: str, timeout: int | None = None) -> tuple[str | None, str | None]:
        require_same_origin = registry.approval_handler is not None
        # An unguarded cache entry has no final-origin evidence. Keep it
        # separate from entries fetched while interactive approval is active.
        cache_key = f"{'guarded' if require_same_origin else 'raw'}:{url}"
        policy = active_policy()
        private = bool(private_url_origins.get()) or bool(policy and any(r.kind == "domain" for r in policy.rules()))
        cached = None if private else _cache_get(url_cache, cache_key, url_cache_ttl)
        if cached is not None:
            return cached, None
        body, err = await _page_get(
            url,
            timeout or url_timeout,
            require_same_origin=require_same_origin,
        )
        if body is not None and not private:
            _cache_set(url_cache, cache_key, body, url_cache_ttl)
        return body, err

    def _format_content(url: str, text: str, max_length: int) -> str:
        header = f"Content from: {url}\n{'=' * 50}\n\n"
        if len(text) <= max_length:
            return _WebText(f"{header}{text}", text)
        more = (
            "call again with a larger max_length (up to 50000) or use web_extract"
            if max_length < 50000
            else "use web_extract, which saves the full text of a long page to a file"
        )
        return _PartialWebText(
            f"{header}{text[:max_length]}\n\n... (truncated: the first {max_length} of "
            f"{len(text)} characters are shown. For more, {more}.)", text[:max_length],
        )

    def _fetched_label() -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    def _is_inline_fetchable_url(url: str) -> bool:
        if not url.startswith(("http://", "https://")):
            return False
        path = urllib.parse.urlparse(url).path.lower()
        blocked_suffixes = (
            ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".mp4", ".mp3",
            ".zip", ".rar", ".7z", ".tar", ".gz", ".doc", ".docx", ".xls", ".xlsx",
        )
        return not path.endswith(blocked_suffixes)

    async def _browser_extract(url: str, max_length: int = 12000) -> str:
        if registry.approval_handler is not None:
            return (
                "[Extract Error] Approved-origin extraction requires a backend that reports "
                "its final URL. The legacy browser extractor was not executed."
            )
        return await browser_extract_fn(url, max_length)

    async def _browser_extract_status() -> tuple[bool, str]:
        return await browser_status_fn()

    # ── search_web ──────────────────────────────────────────────────

    def _search_text(lines: list[str], start: int, partial: bool = False) -> str:
        # The header includes the caller's query and routing preferences.
        cls = _PartialWebText if partial else _WebText
        parts = lines[start:] if httpx is not None and public_response.get() else ()
        return cls("\n".join(lines).strip(), *parts)

    async def _inline_result_contents(urls: list[str], max_length: int) -> dict[str, str]:
        fetchable_urls = [url for url in urls if _is_inline_fetchable_url(url)]
        tasks = [asyncio.create_task(_fetch_result_content(url, max_length)) for url in fetchable_urls]
        if not tasks:
            return {}
        done, pending = await asyncio.wait(tasks, timeout=inline_fetch_timeout_ms / 1000)
        for task in pending:
            task.cancel()
        inline_texts = {}
        for url, task in zip(fetchable_urls, tasks):
            if task in done and not task.cancelled():
                try:
                    text = task.result()
                except Exception:
                    text = ""
                if text:
                    inline_texts[url] = text
        return inline_texts

    async def _fetch_result_content(url: str, max_length: int) -> str:
        if not _is_inline_fetchable_url(url):
            return ""
        body, err = await _cached_url_text(url)
        if err or not body:
            return ""
        text = _html_to_text(body)
        if len(text) < 50:
            return ""
        return text[:max_length] + ("..." if len(text) > max_length else "")

    def _select_search_provider(category: str, requested: str) -> tuple[str, bool]:
        requested = (requested or "auto").strip().lower()
        configured = search_provider_state.provider if requested == "auto" else requested
        if configured not in SearchProviderState.VALID:
            configured = "auto"
        if configured == "exa":
            return "exa", False
        if configured == "searxng":
            return "searxng", False
        if configured == "deepseek":
            # Named or chosen as the default only; the automatic route never picks it.
            return "deepseek", False
        exa_key, _ = resolve_exa_api_key()
        # The caller names the kind of search; words in the query do not choose the route.
        if exa_key and category in {"science", "news"}:
            return "exa", True
        return "searxng", True

    async def _search_exa(query: str, max_results: int, category: str) -> tuple[str | None, str | None]:
        api_key, _ = resolve_exa_api_key()
        if not api_key:
            return None, "EXA_API_KEY is not configured"

        payload: dict = {
            "query": query,
            "numResults": min(max_results, 100),
            "type": exa_search_type,
            "contents": {"highlights": True},
        }
        category_map = {"science": "research paper", "news": "news"}
        if category in category_map:
            payload["category"] = category_map[category]

        data, error = await _http_post_json(
            f"{exa_api_url}/search",
            payload,
            {"x-api-key": api_key, "Content-Type": "application/json"},
            exa_timeout,
        )
        if error or not data:
            return None, error or "empty Exa response"
        results = data.get("results", [])
        if not isinstance(results, list):
            return None, "invalid Exa response"

        lines = [f"Search: {query}", f"Provider: Exa ({data.get('resolvedSearchType') or exa_search_type})", ""]
        start = len(lines)
        count = 0
        for result in results:
            if not isinstance(result, dict):
                continue
            url = str(result.get("url") or "").strip()
            title = str(result.get("title") or "").strip()
            if not url or not (title or result.get("highlights")):
                continue
            count += 1
            highlights = result.get("highlights") or []
            if isinstance(highlights, str):
                highlights = [highlights]
            summary = " ".join(str(item).strip() for item in highlights if str(item).strip())
            if not summary:
                summary = str(result.get("text") or "").strip()
            lines.append(f"[{count}] {title or '(no title)'}")
            lines.append(f"    URL: {url}")
            if result.get("publishedDate"):
                lines.append(f"    Published: {result['publishedDate']}")
            if result.get("author"):
                lines.append(f"    Author: {result['author']}")
            if summary:
                lines.append(f"    Snippet: {summary[:700]}" + ("..." if len(summary) > 700 else ""))
            lines.append("")
            if count >= max_results:
                break
        if count == 0:
            return f"No Exa results for '{query}'. {_NO_MATCH_NOTE}", None
        return _search_text(lines, start), None

    async def _search_deepseek(query: str, max_results: int) -> tuple[str | None, str | None]:
        # ori_question and localization are left out: only the query leaves Astra.
        data, error = await _deepseek_post(
            "search",
            {"query": query, "count": max_results, "need_content": False},
            deepseek_search_timeout,
        )
        if error or data is None:
            return None, error or "empty DeepSeek response"
        results = data.get("results")
        if not isinstance(results, list):
            return None, "invalid DeepSeek response"

        lines = [f"Search: {query}", "Provider: DeepSeek", ""]
        start = len(lines)
        count = 0
        for result in results:
            if not isinstance(result, dict):
                continue
            url = str(result.get("url") or "").strip()
            title = str(result.get("title") or "").strip()
            # summary is the text DeepSeek writes for a model to read; snippet is for display.
            text = " ".join(str(result.get("summary") or "").split()) or " ".join(
                str(result.get("snippet") or "").split()
            )
            if not url or not (title or text):
                continue
            count += 1
            lines.append(f"[{count}] {title or '(no title)'}")
            lines.append(f"    URL: {url}")
            date = result.get("date")
            if isinstance(date, str) and date.strip():
                lines.append(f"    Published: {date.strip()}")
            site = result.get("site_name")
            if isinstance(site, str) and site.strip():
                lines.append(f"    Site: {site.strip()}")
            if text:
                lines.append(
                    f"    Snippet: {text[:_DEEPSEEK_TEXT_CHARS]}"
                    + ("..." if len(text) > _DEEPSEEK_TEXT_CHARS else "")
                )
            lines.append("")
            if count >= max_results:
                break
        if count == 0:
            return f"No DeepSeek results for '{query}'. {_NO_MATCH_NOTE}", None
        return _search_text(lines, start), None

    def _routes_other_than_deepseek() -> str:
        return "provider=exa or provider=searxng" if resolve_exa_api_key()[0] else "provider=searxng"

    def _deepseek_search_failure(error: str | None) -> ToolFailure:
        other = f" search_web with {_routes_other_than_deepseek()} to use another route."
        if not deepseek_tools_configured():
            return ToolFailure(
                code="deepseek_not_configured",
                message="DeepSeek search is unavailable: DEEPSEEK_API_KEY is not configured",
                retryable=False,
                recovery_hint="This setup has no DeepSeek API key, so the DeepSeek route cannot work. Call" + other,
            )
        retryable = _retryable(error)
        status = getattr(error, "status", None)
        lead = {
            400: "Check the query: at most 128 characters, operators as the tool description lists. ",
            401: "Tell the user that DeepSeek rejected DEEPSEEK_API_KEY. ",
            402: "Tell the user that the DeepSeek account needs a top-up. ",
        }.get(status if isinstance(status, int) else 0, "")
        return ToolFailure(
            code="search_failed",
            message=f"DeepSeek search failed: {error}",
            retryable=retryable,
            recovery_hint=lead + ("Retry later, or call" if retryable else "Call") + other,
        )

    def _other_search_route_hint(retryable: bool, *, exa_tried: bool) -> str:
        if not exa_tried and resolve_exa_api_key()[0]:
            return ("Retry later, or call" if retryable else "Call") + (
                " search_web with provider=exa to use the other route."
            )
        return (
            "No other search route is available. "
            + ("Retry later; if it keeps failing, tell" if retryable else "Tell")
            + " the user that web search is unavailable. A known URL can still be read directly."
        )

    def _exa_only_failure(error: str | None) -> ToolFailure:
        if not resolve_exa_api_key()[0]:
            return ToolFailure(
                code="exa_not_configured",
                message="Exa search is unavailable: EXA_API_KEY is not configured",
                retryable=False,
                recovery_hint=(
                    "This setup has no Exa API key, so the Exa route cannot work. "
                    "Call search_web with provider=searxng."
                ),
            )
        retryable = _retryable(error)
        return ToolFailure(
            code="search_failed",
            message=f"Exa search failed: {error}",
            retryable=retryable,
            recovery_hint=("Retry later, or call" if retryable else "Call")
            + " search_web with provider=searxng to use the other route.",
        )

    def _searxng_response_failure(detail: str, *, exa_tried: bool) -> ToolFailure:
        return ToolFailure(
            code="search_response_invalid",
            message=f"SearXNG ({searxng_url}) did not return search results: {detail}",
            retryable=False,
            recovery_hint=_other_search_route_hint(False, exa_tried=exa_tried),
        )

    async def _search_web(
        query: str,
        max_results: int = 5,
        language: str = "auto",
        category: str = "general",
        engine: str = "",
        page: int = 1,
        include_content: bool = False,
        content_results: int = 2,
        content_max_length: int = 1200,
        provider: str = "auto",
    ) -> str | ToolFailure:
        """Return lightweight candidates from Exa, SearXNG or DeepSeek."""
        if not query.strip():
            return ToolFailure(
                code="invalid_arguments",
                message="query is empty",
                retryable=False,
                recovery_hint="Pass the search words in query.",
            )

        max_results = min(max(max_results, 1), 50)
        page = min(max(page, 1), 5)
        content_results = min(max(content_results, 0), max_results)
        content_max_length = min(max(content_max_length, 200), 5000)

        # Exa takes a query, a count and a science/news category. Everything
        # else the caller set is honoured by the SearXNG route only.
        searxng_only = []
        if page > 1:
            searxng_only.append(f"page={page}")
        if engine:
            searxng_only.append(f"engine={engine}")
        if category and category not in {"general", "science", "news"}:
            searxng_only.append(f"category={category}")
        # These three change which results come back, so auto must honour them.
        needs_searxng = bool(searxng_only)
        # A language preference or inline content is not worth leaving Exa
        # for; an Exa answer only says that it did not apply them.
        if language != "auto":
            searxng_only.append(f"language={language}")
        if include_content:
            searxng_only.append("include_content")
        # DeepSeek takes only a query and a count; it has no category either.
        deepseek_unapplied = searxng_only + (
            [f"category={category}"] if category in {"science", "news"} else []
        )

        def _route_reply(output: str, route: str, unapplied: list[str], advice: str) -> str:
            if not unapplied:
                return output
            head, separator, rest = output.partition("\n\n")
            return _WebText(
                f"{head}\nNot applied on the {route} route: {', '.join(unapplied)}. "
                f"{route} returns only its first results for a query; {advice}"
                f"{separator}{rest}", *_public_parts(output),
            )

        def _exa_reply(output: str) -> str:
            return _route_reply(output, "Exa", searxng_only, "use provider=searxng for those options.")

        if language == "auto":
            language = "zh" if _is_chinese(query) else "en"

        selected_provider, allow_fallback = _select_search_provider(category, provider)
        if selected_provider == "deepseek":
            deepseek_query = query.strip()
            if len(deepseek_query) > _DEEPSEEK_QUERY_MAX_CHARS:
                return ToolFailure(
                    code="invalid_arguments",
                    message=(
                        f"query has {len(deepseek_query)} characters; DeepSeek search accepts at most "
                        f"{_DEEPSEEK_QUERY_MAX_CHARS}"
                    ),
                    retryable=False,
                    recovery_hint=(
                        f"Shorten the query to {_DEEPSEEK_QUERY_MAX_CHARS} characters or fewer, or call "
                        f"search_web with {_routes_other_than_deepseek()}."
                    ),
                )
            deepseek_cache_key = json.dumps(
                {"provider": "deepseek", "query": deepseek_query, "max_results": max_results},
                sort_keys=True,
                ensure_ascii=False,
            )
            deepseek_output = _cache_get(search_cache, deepseek_cache_key, search_cache_ttl)
            if deepseek_output is None:
                deepseek_output, deepseek_error = await _search_deepseek(deepseek_query, max_results)
                if deepseek_output is None:
                    return _deepseek_search_failure(deepseek_error)
                _cache_set(search_cache, deepseek_cache_key, deepseek_output, search_cache_ttl)
            return _route_reply(
                deepseek_output,
                "DeepSeek",
                deepseek_unapplied,
                "narrow the query with operators such as site:, lang: or after:, or use provider=searxng.",
            )
        if selected_provider == "exa" and allow_fallback and needs_searxng:
            # auto must not pick the route that would drop what was asked for.
            selected_provider = "searxng"
        exa_tried = selected_provider == "exa"
        if selected_provider == "exa":
            exa_cache_key = json.dumps(
                {
                    "provider": "exa",
                    "query": query,
                    "max_results": max_results,
                    "category": category,
                    "type": exa_search_type,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            cached = _cache_get(search_cache, exa_cache_key, search_cache_ttl)
            if cached is not None:
                return _exa_reply(cached)
            exa_output, exa_error = await _search_exa(query, max_results, category)
            if exa_output is not None:
                if not (allow_fallback and exa_output.startswith("No Exa results")):
                    _cache_set(search_cache, exa_cache_key, exa_output, search_cache_ttl)
                    return _exa_reply(exa_output)
            if not allow_fallback:
                return _exa_only_failure(exa_error)

        params = {
            "q": query,
            "format": "json",
            "language": language,
            "safesearch": 0,
            "categories": category,
            "pageno": str(page),
        }
        if engine:
            params["engines"] = engine

        cache_key = json.dumps(
            {
                "params": params,
                "max_results": max_results,
                "include_content": include_content,
                "content_results": content_results,
                "content_max_length": content_max_length,
                "provider": "searxng",
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        cached = _cache_get(search_cache, cache_key, search_cache_ttl)
        if cached is not None:
            return cached

        url = f"{searxng_url}/search?{urllib.parse.urlencode(params)}"
        body, err = await _http_get(url, search_timeout)
        if err or not body:
            if allow_fallback:
                exa_output, exa_error = await _search_exa(query, max_results, category)
                if exa_output is not None:
                    return _exa_reply(exa_output)
                # Only here has every route of this call failed.
                retryable = _retryable(err) or _retryable(exa_error)
                return ToolFailure(
                    code="search_failed",
                    message=f"SearXNG unavailable ({err or 'empty response'}); Exa: {exa_error}",
                    retryable=retryable,
                    recovery_hint=_other_search_route_hint(retryable, exa_tried=True),
                )
            return ToolFailure(
                code="search_failed",
                message=f"Cannot reach SearXNG ({searxng_url}): {err or 'empty response'}",
                retryable=_retryable(err),
                recovery_hint=_other_search_route_hint(_retryable(err), exa_tried=False),
            )

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return _searxng_response_failure("the response is not valid JSON", exa_tried=exa_tried)
        except Exception as e:
            return _searxng_response_failure(f"{type(e).__name__}: {e}", exa_tried=exa_tried)

        results = data.get("results", [])
        suggestions = data.get("suggestions", [])
        answers = data.get("answers", [])
        infoboxes = data.get("infoboxes", [])
        total = data.get("number_of_results", len(results))
        engines_responsive = data.get("engines_responsive", [])

        if not results and not suggestions and not answers:
            if allow_fallback:
                exa_output, exa_error = await _search_exa(query, max_results, category)
                if exa_output is not None:
                    return _exa_reply(exa_output)
                return f"No SearXNG results for '{query}'; Exa: {exa_error}. {_NO_MATCH_NOTE}"
            return f"No results for '{query}' (lang={language}, category={category}, page={page}). {_NO_MATCH_NOTE}"

        # A query that names its site wants many results from that one site.
        site_restricted = bool(re.search(r"(?<![\w-])site:\S", query, re.IGNORECASE))
        readable_results = []
        seen_urls = set()
        domain_counts = {}
        domain_capped = 0
        for res in results:
            title = res.get("title", "").strip()
            content = res.get("content", "").strip()
            result_url = res.get("url", "").strip()
            if not (title or content) or not result_url:
                continue
            try:
                parsed = urllib.parse.urlsplit(result_url)
                normalized_url = urllib.parse.urlunsplit((
                    parsed.scheme.lower(),
                    parsed.netloc.lower(),
                    parsed.path.rstrip("/") or "/",
                    parsed.query,
                    "",
                ))
                domain = (parsed.hostname or "").lower()
            except ValueError:
                continue
            if normalized_url in seen_urls:
                continue
            seen_urls.add(normalized_url)
            if not site_restricted and domain_counts.get(domain, 0) >= 2:
                domain_capped += 1
                continue
            domain_counts[domain] = domain_counts.get(domain, 0) + 1
            readable_results.append(res)
            if len(readable_results) >= max_results:
                break

        inline_texts: dict[str, str] = {}
        if include_content and content_results:
            urls = [res.get("url", "") for res in readable_results[:content_results]]
            inline_texts = await _inline_result_contents(urls, content_max_length)

        lines = []
        lines.append(f"Search: {data.get('query', query)}")
        reported_engines = list(engines_responsive)
        if not reported_engines:
            for res in readable_results:
                for name in res.get("engines", []) or [res.get("engine", "")]:
                    if name and name not in reported_engines:
                        reported_engines.append(name)
        if reported_engines:
            lines.append(
                f"Engines: {', '.join(reported_engines[:8])}"
                + (f" +{len(reported_engines) - 8} more" if len(reported_engines) > 8 else "")
            )
        if total:
            lines.append(f"Total: {total} | Page {page} | {language}")
        if domain_capped:
            lines.append(
                f"Shown: {len(readable_results)} results, at most 2 per site ({domain_capped} more from "
                "sites already listed left out). Add site:<domain> to the query for more from one site."
            )
        lines.append("")

        start = len(lines)
        for ans in answers[:3]:
            lines.append(f"💡 {ans}")
            lines.append("")

        for ib in infoboxes[:2]:
            title = ib.get("infobox", ib.get("title", ""))
            content = ib.get("content", "")
            if title:
                lines.append(f"📌 {title}")
                if content:
                    lines.append(f"   {content[:300]}")
                for u in ib.get("urls", [])[:2]:
                    lines.append(f"   🔗 {u.get('title', 'link')}: {u.get('url', '')}")
                lines.append("")

        for count, res in enumerate(readable_results, start=1):
            title = res.get("title", "").strip()
            result_url = res.get("url", "")
            content = res.get("content", "").strip()
            engine_name = res.get("engine", "")
            published = res.get("publishedDate", "")

            lines.append(f"[{count}] {title or '(no title)'}")
            if result_url:
                lines.append(f"    URL: {result_url}")
            if content:
                snippet = content[:280] + ("..." if len(content) > 280 else "")
                lines.append(f"    Snippet: {snippet}")
            if result_url in inline_texts:
                lines.append(f"    Page content: {inline_texts[result_url]}")
                lines.append(f"    Fetched: {_fetched_label()}")
            meta = []
            if engine_name:
                meta.append(f"via {engine_name}")
            if published:
                meta.append(published[:10])
            if meta:
                lines.append(f"    ({', '.join(meta)})")
            lines.append("")

        if suggestions and len(readable_results) < max_results:
            lines.append("Related searches:")
            for sug in suggestions[:5]:
                lines.append(f"  • {sug}")
            lines.append("")

        output = _search_text(lines, start, bool(domain_capped))
        _cache_set(search_cache, cache_key, output, search_cache_ttl)
        return output

    # ── web_extract provider waterfall ─────────────────────────────

    def _extract_result(
        *,
        requested_url: str,
        backend: str,
        title: str = "",
        content: str = "",
        final_url: str = "",
        error: str | None = None,
    ) -> dict:
        return {
            "url": final_url or requested_url,
            "title": title,
            "content": content,
            "backend": backend,
            "error": error,
        }

    def _align_api_results(
        urls: list[str],
        backend: str,
        items: object,
        *,
        content_keys: tuple[str, ...],
        failed_items: object = None,
    ) -> list[dict]:
        successful = [item for item in items or [] if isinstance(item, dict)] if isinstance(items, list) else []
        failed = [item for item in failed_items or [] if isinstance(item, dict)] if isinstance(failed_items, list) else []
        by_url = {
            str(item.get("url") or item.get("id") or ""): item
            for item in successful
            if item.get("url") or item.get("id")
        }
        failed_by_url = {
            str(item.get("url") or item.get("id") or ""): item
            for item in failed
            if item.get("url") or item.get("id")
        }
        unclaimed = [item for item in successful if item not in by_url.values() or str(item.get("url") or item.get("id") or "") not in urls]
        aligned = []
        for url in urls:
            item = by_url.get(url)
            if item is None and unclaimed:
                item = unclaimed.pop(0)
            if item is not None:
                content = next(
                    (str(item.get(key) or "") for key in content_keys if item.get(key)),
                    "",
                )
                if not content and isinstance(item.get("excerpts"), list):
                    content = "\n\n".join(str(value) for value in item["excerpts"] if value)
                if content:
                    aligned.append(_extract_result(
                        requested_url=url,
                        backend=backend,
                        title=str(item.get("title") or ""),
                        content=content,
                        final_url=str(item.get("url") or url),
                    ))
                    continue
            failure = failed_by_url.get(url) or {}
            error = (
                failure.get("error")
                or failure.get("content")
                or failure.get("message")
                or f"{backend} returned no content"
            )
            aligned.append(_extract_result(
                requested_url=url,
                backend=backend,
                error=str(error),
            ))
        return aligned

    async def _tavily_extract(urls: list[str], _max_chars: int) -> list[dict]:
        api_key = os.getenv("TAVILY_API_KEY", "").strip()
        if not api_key:
            return [_extract_result(requested_url=url, backend="tavily", error="TAVILY_API_KEY is not configured") for url in urls]
        data, error = await _http_post_json(
            f"{tavily_api_url}/extract",
            {
                "urls": urls,
                "extract_depth": os.getenv("TAVILY_EXTRACT_DEPTH", "basic").strip().lower() or "basic",
                "format": "markdown",
                "include_images": False,
            },
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            extract_api_timeout,
        )
        if error or not data:
            return [_extract_result(requested_url=url, backend="tavily", error=error or "empty Tavily response") for url in urls]
        return _align_api_results(
            urls,
            "tavily",
            data.get("results"),
            content_keys=("raw_content", "content"),
            failed_items=data.get("failed_results"),
        )

    async def _exa_extract(urls: list[str], _max_chars: int) -> list[dict]:
        api_key, _ = resolve_exa_api_key()
        if not api_key:
            return [_extract_result(requested_url=url, backend="exa", error="EXA_API_KEY is not configured") for url in urls]
        data, error = await _http_post_json(
            f"{exa_api_url}/contents",
            {"urls": urls, "text": True},
            {"x-api-key": api_key, "Content-Type": "application/json"},
            extract_api_timeout,
        )
        if error or not data:
            return [_extract_result(requested_url=url, backend="exa", error=error or "empty Exa response") for url in urls]
        return _align_api_results(
            urls,
            "exa",
            data.get("results"),
            content_keys=("text", "content"),
        )

    async def _parallel_extract(urls: list[str], max_chars: int) -> list[dict]:
        api_key = os.getenv("PARALLEL_API_KEY", "").strip()
        if not api_key:
            return [_extract_result(requested_url=url, backend="parallel", error="PARALLEL_API_KEY is not configured") for url in urls]
        data, error = await _http_post_json(
            f"{parallel_api_url}/v1/extract",
            {"urls": urls, "max_chars_total": max_chars * len(urls)},
            {"x-api-key": api_key, "Content-Type": "application/json"},
            extract_api_timeout,
        )
        if error or not data:
            return [_extract_result(requested_url=url, backend="parallel", error=error or "empty Parallel response") for url in urls]
        return _align_api_results(
            urls,
            "parallel",
            data.get("results"),
            content_keys=("full_content", "content"),
            failed_items=data.get("errors"),
        )

    async def _firecrawl_scrape(url: str, _max_chars: int) -> dict:
        endpoint = f"{firecrawl_url}/v1/scrape"
        payload = {
            "url": url,
            "formats": ["markdown"],
            "onlyMainContent": True,
        }
        headers = {"Content-Type": "application/json"}
        if firecrawl_api_key:
            headers["Authorization"] = f"Bearer {firecrawl_api_key}"
        data, request_error = await _http_post_json(
            endpoint,
            payload,
            headers,
            firecrawl_timeout,
        )
        if request_error or not data:
            return _extract_result(
                requested_url=url,
                backend="firecrawl",
                error=request_error or "empty Firecrawl response",
            )

        if not isinstance(data, dict) or not data.get("success"):
            error = (
                data.get("error", "Firecrawl returned an unsuccessful response")
                if isinstance(data, dict)
                else "Invalid Firecrawl response"
            )
            return _extract_result(requested_url=url, backend="firecrawl", error=str(error))

        page = data.get("data") or {}
        metadata = page.get("metadata") or {}
        content = page.get("markdown") or page.get("content") or ""
        return _extract_result(
            requested_url=url,
            backend="firecrawl",
            final_url=page.get("url") or metadata.get("sourceURL") or url,
            title=metadata.get("title") or page.get("title") or "",
            content=content,
            error=None if content else "Firecrawl returned no content",
        )

    async def _firecrawl_extract(urls: list[str], max_chars: int) -> list[dict]:
        return await asyncio.gather(*(_firecrawl_scrape(url, max_chars) for url in urls))

    async def _deepseek_fetch(url: str) -> dict:
        if len(url) > _DEEPSEEK_FETCH_URL_MAX_CHARS:
            return _extract_result(
                requested_url=url,
                backend="deepseek",
                error=f"URL is longer than the {_DEEPSEEK_FETCH_URL_MAX_CHARS} characters DeepSeek Fetch accepts",
            )
        data, error = await _deepseek_post("fetch", {"url": url}, extract_api_timeout)
        if error or data is None:
            return _extract_result(requested_url=url, backend="deepseek", error=error or "empty DeepSeek response")
        content = data.get("content")
        if not isinstance(content, str):
            return _extract_result(requested_url=url, backend="deepseek", error="invalid DeepSeek response")
        # Fetch reports no final URL, so the page stands under the requested one.
        return _extract_result(
            requested_url=url,
            backend="deepseek",
            title=str(data.get("title") or ""),
            content=content,
            error=None if content.strip() else "DeepSeek returned no content",
        )

    async def _deepseek_extract(urls: list[str], _max_chars: int) -> list[dict]:
        if not deepseek_tools_configured():
            return [
                _extract_result(requested_url=url, backend="deepseek", error="DEEPSEEK_API_KEY is not configured")
                for url in urls
            ]
        return await asyncio.gather(*(_deepseek_fetch(url) for url in urls))

    async def _http_extract(urls: list[str], _max_chars: int) -> list[dict]:
        async def extract_one(url: str) -> dict:
            # Direct fallback must not follow an approved public URL into a
            # different origin where the original SSRF decision no longer applies.
            body, error = await _page_get(
                url,
                url_timeout,
                require_same_origin=True,
            )
            if error or not body:
                return _extract_result(
                    requested_url=url,
                    backend="http",
                    error=error or "empty HTTP response",
                )
            content = body if isinstance(body, TextDownload) else _html_to_markdown(body)
            if _looks_like_spa_or_antibot(body, content):
                result = _extract_result(
                    requested_url=url,
                    backend="http",
                    error="Static HTTP content is empty/minimal or requires JavaScript",
                )
                # A short JSON or plain-text body is the whole response. It is
                # still an error for the waterfall; web_extract returns it only
                # when nothing else read the URL.
                plain_body = _plain_body(body)
                if plain_body:
                    result["plain_body"] = plain_body
                return result
            return _extract_result(
                requested_url=url,
                backend="http",
                content=content,
            )

        return await asyncio.gather(*(extract_one(url) for url in urls))

    extractors = {
        "tavily": _tavily_extract,
        "exa": _exa_extract,
        "parallel": _parallel_extract,
        "firecrawl": _firecrawl_extract,
        "http": _http_extract,
        "deepseek": _deepseek_extract,
    }

    def _extract_provider_chain(requested: str) -> list[str]:
        order = ["tavily", "exa", "parallel", "firecrawl", "http"]
        # Named only: DeepSeek Fetch is never part of the automatic order.
        named_only = ["deepseek"]
        requested = (requested or "auto").strip().lower()
        if requested not in order + named_only:
            # "auto" (the tool's default) means the configured first backend.
            requested = configured_extract_provider
        if requested not in {"auto", *order, *named_only}:
            requested = "auto"
        availability = {
            "tavily": bool(os.getenv("TAVILY_API_KEY", "").strip()),
            "exa": bool(resolve_exa_api_key()[0]),
            "parallel": bool(os.getenv("PARALLEL_API_KEY", "").strip()),
            "firecrawl": bool(firecrawl_url),
            "http": True,
            "deepseek": deepseek_tools_configured(),
        }
        if requested in named_only:
            # The named backend goes first, then the usual order as for any other choice.
            return [backend for backend in [requested, *order] if availability[backend]]
        start = 0 if requested == "auto" else order.index(requested)
        return [backend for backend in order[start:] if availability[backend]]

    def _replace_base64_images(content: str) -> str:
        content = re.sub(
            r"!\[([^\]]*)\]\(data:image/[^;,]+;base64,[^)]+\)",
            lambda match: f"[IMAGE: {match.group(1) or 'inline image'}]",
            content,
            flags=re.IGNORECASE,
        )
        return re.sub(
            r"data:image/[^;,]+;base64,[A-Za-z0-9+/=\s]+",
            "[IMAGE: inline image]",
            content,
            flags=re.IGNORECASE,
        )

    def _truncate_and_store(url: str, content: str, max_chars: int) -> tuple[str, str]:
        content = _replace_base64_images(content)
        if len(content) <= max_chars:
            return _WebText(content, content), ""
        if background_guard is not None:
            return _WebText(content[:max_chars] + "\n[… truncated …]", content[:max_chars]), ""

        cache_path = extract_cache_dir.resolve() / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:20]}.md"
        stored_path = ""
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_suffix(f".{os.getpid()}.{time.time_ns()}.tmp")
            temporary.write_text(content, encoding="utf-8")
            temporary.replace(cache_path)
            stored_path = str(cache_path)
        except OSError:
            stored_path = ""

        head_chars = max(1, int(max_chars * 0.75))
        tail_chars = max(1, max_chars - head_chars)
        head = content[:head_chars].rsplit("\n", 1)[0] or content[:head_chars]
        tail = content[-tail_chars:].split("\n", 1)[-1] or content[-tail_chars:]
        footer = "\n\n... (middle truncated)"
        if stored_path:
            footer += (
                f"\n\nFull content saved to: {stored_path}"
                f'\nUse read_file with {{"path": "{stored_path}", "offset": 0, "limit": 200}} to page through it.'
            )
        # Keep the displayed ends even if the saved page exceeds the public text budget.
        parts = (content, head, tail) if stored_path else (head, tail)
        return _WebText(f"{head}{footer}\n\n{tail}", *parts), stored_path

    async def _attempt_extract_candidates(
        candidates: dict[int, str],
        chain: list[str],
        max_chars: int,
    ) -> tuple[dict[int, dict], dict[int, str], dict[int, list[str]], dict[int, dict]]:
        """Run one bounded provider waterfall for one candidate per result slot.

        The last value notes, per slot, whether a failure can pass on a retry
        and the short plain body the last backend received, if any.
        """

        completed: dict[int, dict] = {}
        pending = dict(candidates)
        errors = {index: [] for index in candidates}
        notes: dict[int, dict] = {index: {} for index in candidates}
        for backend in chain:
            if not pending:
                break
            indexes = list(pending)
            policy = active_policy()
            if backend != "http" and policy:
                domain_rule = next((r for r in policy.rules() if r.kind == "domain"), None)
                if domain_rule:
                    raise PolicyDenied(domain_rule.id, "uncontrolled_transport")
            batch_results = await extractors[backend](
                [pending[index] for index in indexes],
                max_chars,
            )
            for index, result in zip(indexes, batch_results):
                content = str(result.get("content") or "")
                if result.get("error") or not content:
                    detail = str(result.get("error") or "empty content")
                    errors[index].append(
                        f"{backend}: {detail[:500]}"
                    )
                    # A Firecrawl nobody configured is tried at its default local
                    # address; that none runs there is not changed by a retry.
                    if _retryable(result.get("error")) and (backend != "firecrawl" or firecrawl_configured):
                        notes[index]["retryable"] = True
                    notes[index]["plain_body"] = result.get("plain_body") or ""
                    if getattr(result.get("error"), "non_text", False):
                        notes[index].update(non_text=True, retryable=False)
                    continue

                final_url = str(result.get("url") or pending[index])
                if not await _is_safe_public_url(final_url):
                    # The check above decides; this second look only picks the
                    # wording, as for the requested URLs in web_extract.
                    problem = await _public_url_problem(final_url)
                    if problem == "unresolved":
                        reason = f"could not resolve the host name of the final URL {final_url[:200]}"
                    elif problem == "scheme":
                        reason = f"the final URL is not a full http:// or https:// URL: {final_url[:200]}"
                    else:
                        reason = "redirected to an unsafe/private URL"
                    errors[index].append(f"{backend}: {reason}")
                    continue

                final_content, stored_path = _truncate_and_store(
                    final_url,
                    content,
                    max_chars,
                )
                result["content"] = final_content
                result["fallback_from"] = [
                    item.split(":", 1)[0] for item in errors[index]
                ]
                if stored_path:
                    result["full_content_path"] = stored_path
                completed[index] = result
                pending.pop(index, None)
        return completed, pending, errors, notes

    def _fallback_labels(errors: list[str]) -> list[str]:
        labels = []
        for error in errors:
            label = (
                "search"
                if error.startswith(("search candidate ", "search recovery:"))
                else error.split(":", 1)[0]
            )
            if label and label not in labels:
                labels.append(label)
        return labels

    def _recovery_search_query(url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        path_parts = [
            urllib.parse.unquote(part)
            for part in parsed.path.split("/")
            if part
        ]
        topic = " ".join(path_parts[-2:]) or parsed.hostname or url
        topic = re.sub(r"[-_]+", " ", topic).strip()[:160]
        return f'"{topic}" {parsed.hostname or ""}'.strip()

    async def _recovery_candidates(url: str) -> list[str]:
        search_output = await _search_web(
            _recovery_search_query(url),
            max_results=5,
            include_content=False,
            provider="auto",
        )
        if not isinstance(search_output, str):
            return []
        original = urllib.parse.urldefrag(url)[0]
        original_host = (urllib.parse.urlparse(url).hostname or "").lower()
        guarded_origin = (
            normalized_origin(url) if registry.approval_handler is not None else ""
        )
        candidates: list[str] = []
        for match in _SEARCH_RESULT_URL_RE.finditer(search_output):
            candidate = urllib.parse.urldefrag(
                match.group(1).rstrip(".,;)")
            )[0]
            if candidate == original or candidate in candidates:
                continue
            candidate_host = (urllib.parse.urlparse(candidate).hostname or "").lower()
            if candidate_host != original_host:
                continue
            if guarded_origin and normalized_origin(candidate) != guarded_origin:
                continue
            if not await _is_safe_public_url(candidate):
                continue
            candidates.append(candidate)
            if len(candidates) >= _WEB_EXTRACT_RECOVERY_CANDIDATES:
                break
        return candidates

    def _extract_failure(
        failed: list[dict],
        chain: list[str],
        not_processed: list[str],
        retryable: bool,
    ) -> ToolFailure:
        """No URL of a web_extract call was read: name each one with its reason."""
        lines = []
        for result in failed:
            reason = " ".join(str(result.get("error") or "no content").split())
            if len(reason) > 500:
                reason = reason[:500] + "..."
            lines.append(f"- {str(result.get('url') or '')[:200]}: {reason}")
        count = len(failed)
        subject = "the URL" if count == 1 else f"any of the {count} URLs"
        message = f"web_extract could not read {subject}:\n" + "\n".join(lines)
        if not_processed:
            message += f"\n{len(not_processed)} more URLs were not tried (at most 5 per call)."
        rejected = [result for result in failed if result.get("backend") in {"blocked", "none"}]
        hints = []
        if retryable:
            hints.append("A timeout or server error may pass on a retry.")
        if len(rejected) < count:
            hints.append(
                "A page that needs JavaScript or a login can be opened with the browser tools; "
                "search_web may find another source."
            )
        if rejected:
            hints.append("Only full public http:// or https:// URLs are read; correct or drop the others.")
        details: dict = {"provider_chain": chain}
        if not_processed:
            details["not_processed"] = not_processed
        return ToolFailure(
            code="extract_failed",
            message=message,
            retryable=retryable,
            recovery_hint=" ".join(hints),
            details=details,
        )

    async def _web_extract(
        urls: list[str],
        max_chars: int = 15000,
        provider: str = "auto",
    ) -> str | ToolFailure:
        if isinstance(urls, list):
            urls = [str(url).strip() for url in urls if str(url).strip()]
        if not isinstance(urls, list) or not urls:
            return ToolFailure(
                code="invalid_arguments",
                message="urls must be a non-empty list of URLs",
                retryable=False,
                recovery_hint="Pass urls as a list of one to five full http:// or https:// URLs.",
            )
        urls, not_processed = urls[:5], urls[5:]
        max_chars = min(max(int(max_chars), 500), 50000)
        results: list[dict | None] = [None] * len(urls)
        initial_candidates: dict[int, str] = {}
        for index, url in enumerate(urls):
            if await _is_safe_public_url(url):
                initial_candidates[index] = url
                continue
            # The check above decides; this second look only picks the wording,
            # so a mistyped host or scheme is not reported as a private address.
            problem = await _public_url_problem(url)
            if problem == "scheme":
                backend, error = "none", "Not fetched: only full http:// or https:// URLs are supported"
            elif problem == "unresolved":
                backend, error = "none", "Not fetched: could not resolve the host name; check the URL"
            else:
                backend, error = "blocked", "Blocked: URL targets localhost, credentials, or a private/internal address"
            results[index] = {
                "url": url,
                "title": "",
                "content": "",
                "backend": backend,
                "error": error,
            }

        policy = active_policy()
        guarded = policy and any(r.kind == "domain" for r in policy.rules())
        chain = ["http"] if guarded else _extract_provider_chain(provider)
        completed, pending, fallback_errors, extract_notes = await _attempt_extract_candidates(
            initial_candidates,
            chain,
            max_chars,
        )
        for index, result in completed.items():
            results[index] = result

        for index in list(pending):
            url = pending[index]
            plain_body = str(extract_notes.get(index, {}).get("plain_body") or "")
            if plain_body and await _is_safe_public_url(url):
                # What the http backend received is a whole short answer (JSON
                # or plain text), not a page that needs rendering. Return it
                # before search recovery could swap it for another page.
                content, stored_path = _truncate_and_store(url, plain_body, max_chars)
                plain_result = {
                    "url": url,
                    "title": "",
                    "content": content,
                    "backend": "http",
                    "error": None,
                    "fallback_from": [
                        label for label in _fallback_labels(fallback_errors[index]) if label != "http"
                    ],
                }
                if stored_path:
                    plain_result["full_content_path"] = stored_path
                results[index] = plain_result
                del pending[index]

        # An automatic extraction may fail because a search result points at a
        # moved or stale page. Recover only after the complete provider chain
        # fails, and keep both the retry count and candidate provenance visible.
        recoverable = [index for index in pending if not extract_notes[index].get("non_text")]
        if recoverable and background_guard is None and (provider or "auto").strip().lower() == "auto":
            candidate_lists = await asyncio.gather(
                *(_recovery_candidates(urls[index]) for index in recoverable)
            )
            recovery_by_index = dict(zip(recoverable, candidate_lists))
            for rank in range(_WEB_EXTRACT_RECOVERY_CANDIDATES):
                round_candidates = {
                    index: candidates[rank]
                    for index, candidates in recovery_by_index.items()
                    if index in pending and rank < len(candidates)
                }
                if not round_candidates:
                    continue
                recovered, _, recovery_errors, _ = await _attempt_extract_candidates(
                    round_candidates,
                    chain,
                    max_chars,
                )
                for index, errors in recovery_errors.items():
                    candidate = round_candidates[index]
                    fallback_errors[index].append(
                        f"search candidate {candidate}: "
                        + ("; ".join(errors) or "no content")
                    )
                for index, result in recovered.items():
                    candidate = round_candidates[index]
                    result["requested_url"] = urls[index]
                    result["recovery"] = {
                        "method": "search",
                        "candidate_url": candidate,
                        "rank": rank + 1,
                    }
                    result["fallback_from"] = list(
                        dict.fromkeys([
                            *_fallback_labels(fallback_errors[index]),
                            "search",
                            *result.get("fallback_from", []),
                        ])
                    )
                    results[index] = result
                    pending.pop(index, None)

            for index in pending:
                if index in recovery_by_index and not recovery_by_index[index]:
                    fallback_errors[index].append(
                        "search recovery: no safe alternative URLs found"
                    )

        retryable = False
        for index, url in pending.items():
            note = extract_notes.get(index, {})
            retryable = retryable or bool(note.get("retryable"))
            results[index] = {
                "url": url,
                "title": "",
                "content": "",
                "backend": chain[-1] if chain else "none",
                "fallback_from": _fallback_labels(fallback_errors[index][:-1]),
                "error": "; ".join(fallback_errors[index]) or "No extract backend is available",
            }

        completed_results = [result for result in results if isinstance(result, dict)]
        success = any(
            not result.get("error") and result.get("content")
            for result in completed_results
        )
        if not success:
            # Errors of single URLs stay in the result when another URL was read.
            return _extract_failure(completed_results, chain, not_processed, retryable)
        payload: dict = {
            "success": success,
            "provider_chain": chain,
            "results": completed_results,
        }
        if not_processed:
            payload["not_processed"] = {
                "reason": "web_extract reads at most 5 URLs per call; call it again with these URLs",
                "urls": not_processed,
            }
        output = json.dumps(payload, ensure_ascii=False, indent=2)
        parts = []
        for item in completed_results:
            if item.get("error") or not item.get("content"):
                continue
            parts.append(str(item.get("title") or ""))
            parts.extend(_public_parts(item["content"]))
        return (_PartialWebText if not_processed else _WebText)(output, *parts)

    # ── fetch_url ───────────────────────────────────────────────────

    async def _search_status() -> str:
        exa_ready, exa_source = exa_configuration_status()
        lines = [
            f"Default search provider: {search_provider_state.provider}",
            f"Extract provider: {configured_extract_provider}",
            f"Extract chain: {' -> '.join(_extract_provider_chain('auto'))}",
            f"Exa: {'configured' if exa_ready else 'not configured'} ({exa_source})",
            # Not probed: every successful DeepSeek request is billed.
            "DeepSeek Search/Fetch: "
            f"{'configured' if deepseek_tools_configured() else 'not configured'} (DEEPSEEK_API_KEY)",
            f"SearXNG URL: {searxng_url}",
            f"Firecrawl URL: {firecrawl_url}",
        ]

        config_body, config_err = await _http_get(f"{searxng_url}/config", min(search_timeout, 5))
        if config_err or not config_body:
            lines.append(f"SearXNG: error ({config_err or 'empty response'})")
        else:
            lines.append("SearXNG: ok")
            try:
                config = json.loads(config_body)
                formats = config.get("search", {}).get("formats", [])
                if formats:
                    lines.append(f"Formats: {', '.join(str(item) for item in formats)}")
            except json.JSONDecodeError:
                lines.append("Formats: unknown")

        params = urllib.parse.urlencode({"q": "test", "format": "json"})
        search_body, search_err = await _http_get(f"{searxng_url}/search?{params}", min(search_timeout, 5))
        if search_err or not search_body:
            lines.append(f"JSON search: error ({search_err or 'empty response'})")
        else:
            try:
                data = json.loads(search_body)
                results = data.get("results", [])
                lines.append(f"JSON search: ok ({len(results)} results)")
            except json.JSONDecodeError:
                lines.append("JSON search: error (invalid JSON)")

        firecrawl_body, firecrawl_err = await _http_get(f"{firecrawl_url}/", min(firecrawl_timeout, 5))
        if firecrawl_err or not firecrawl_body:
            lines.append(f"Firecrawl: error ({firecrawl_err or 'empty response'})")
        else:
            lines.append("Firecrawl: ok")

        browser_ok, browser_detail = await _browser_extract_status()
        if browser_ok:
            lines.append(f"Browser extractor: ok ({browser_detail})")
        else:
            lines.append(f"Browser extractor: error ({browser_detail})")
        return "\n".join(lines)

    def _invalid_url_failure() -> ToolFailure:
        return ToolFailure(
            code="invalid_url",
            message="URL must start with http:// or https://",
            retryable=False,
            recovery_hint="Pass the full URL with its scheme, for example https://example.com/page.",
        )

    def _fetch_failure(url: str, err: str | None) -> ToolFailure:
        if getattr(err, "non_text", False):
            return ToolFailure(
                code="non_text_response", message=f"{err} from {url}", retryable=False,
                recovery_hint="Use a text or HTML URL, or open the file with a reader for its format.",
            )
        if not err:
            return ToolFailure(
                code="empty_response",
                message=f"Empty content: {url} answered with an empty body",
                retryable=False,
                recovery_hint="Check the URL. If the page shows content in a browser, try web_extract or the browser tools.",
            )
        if err.startswith("Cross-origin redirect blocked"):
            return ToolFailure(
                code="redirect_blocked",
                message=err,
                retryable=False,
                recovery_hint=(
                    "The URL redirects to another site, which was not read. "
                    "Call fetch_url with the destination URL if that site is the one to read."
                ),
            )
        retryable = _retryable(err)
        return ToolFailure(
            code="fetch_failed",
            message=f"Could not fetch {url}: {err}",
            retryable=retryable,
            recovery_hint=(
                "The request timed out, was refused or got a server error. Retry later; "
                "if it keeps failing, try web_extract or the browser tools."
                if retryable else
                "Check the URL. A page that blocks plain requests may still open with web_extract or the browser tools."
            ),
        )

    async def _page_permission(args: dict) -> dict | None:
        return await page_permission(args, timeout=min(3, url_timeout))

    async def _fetch_url(url: str, max_length: int = 8000) -> str | ToolFailure:
        """Fetch and extract text from a URL (static HTML only)."""
        if not url.startswith(("http://", "https://")):
            return _invalid_url_failure()

        max_length = min(max(max_length, 500), 50000)
        body, err = await _cached_url_text(url)
        if err or not body:
            return _fetch_failure(url, err)

        text = _html_to_text(body)
        if len(text) < 50 and _looks_like_spa_or_antibot(body, text, minimum=50):
            # A short JSON or plain-text body is the whole response; only
            # markup that yields almost no text points at JavaScript or a block.
            raw = _plain_body(body)
            if raw:
                return _format_content(url, raw, max_length)
            found = f'only this text: "{text}"' if text else "no text"
            return ToolFailure(
                code="no_static_text",
                message=(
                    f"Empty/minimal content: the static HTML of {url} has {found}. "
                    "The page may require JavaScript or is behind anti-bot protection."
                ),
                retryable=False,
                recovery_hint="Try web_extract, or browser_open and browser_snapshot.",
            )

        return _format_content(url, text, max_length)

    # ── extract_url ─────────────────────────────────────────────────

    async def _extract_url(
        url: str,
        max_length: int = 12000,
        browser_first: bool = False,
        min_static_chars: int = 500,
    ) -> str | ToolFailure:
        """Extract content with browser fallback for JS/anti-bot pages."""
        if not url.startswith(("http://", "https://")):
            return _invalid_url_failure()

        max_length = min(max(max_length, 500), 50000)
        min_static_chars = min(max(min_static_chars, 50), 5000)

        static_problem = ""
        static_retryable = False
        if not browser_first:
            body, err = await _cached_url_text(url)
            if getattr(err, "non_text", False):
                return _fetch_failure(url, err)
            if body:
                text = _html_to_text(body)
                if isinstance(body, TextDownload) or (
                    len(text) >= min_static_chars and not _looks_like_spa_or_antibot(body, text)
                ):
                    return _format_content(url, text, max_length)
                static_problem = f"found too little text ({len(text)} characters)"
            else:
                static_problem = f"failed ({err or 'empty response'})"
                static_retryable = _retryable(err)

        extracted = await _browser_extract(url, max_length)
        if extracted.startswith(("[Browser Error]", "[Extract Error]")):
            # The extractor reports failures as text, which the browser tools read.
            reason = extracted.split("]", 1)[1].strip().rstrip(".")
            return ToolFailure(
                code="browser_extract_failed",
                message=f"Could not extract {url}: {reason}."
                + (f" The static attempt before it {static_problem}." if static_problem else ""),
                retryable=static_retryable or extracted == _BROWSER_EXTRACT_TIMEOUT,
                recovery_hint="Use web_extract to read the page, or browser_open to render it.",
            )
        return extracted

    # ── Register all tools ──────────────────────────────────────────

    async def _image_pages(query: str, limit: int) -> tuple[dict | None, str | ToolFailure | None]:
        key, _ = resolve_exa_api_key()
        if not key:
            return None, ToolFailure(
                code="exa_not_configured",
                message="search_images is unavailable in this setup: EXA_API_KEY is not configured",
                retryable=False,
                recovery_hint=(
                    "Image search works only with an Exa API key, which this setup does not have, so "
                    "every call fails the same way; do not retry. Use search_web to find pages that "
                    "show such images, and tell the user that search_images needs EXA_API_KEY."
                ),
            )
        data, error = await _http_post_json(
            f"{exa_api_url}/search",
            {"query": query, "numResults": max(10, limit), "type": exa_search_type,
             "contents": {"extras": {"imageLinks": 3}}},
            {"x-api-key": key, "Content-Type": "application/json"},
            exa_timeout,
        )
        if not error:
            return data, None
        retryable = _retryable(error)
        return data, ToolFailure(
            code="image_search_failed",
            message="Exa image search failed; check connectivity and Exa configuration.",
            retryable=retryable,
            recovery_hint=(
                ("The request timed out, was refused or got a server error. Retry later, or use" if retryable else "Use")
                + " search_web to find pages that show such images."
            ),
        )

    async def _image_preview_available(url: str) -> bool:
        # Check headers only. Never download image bodies into the tool context.
        if httpx is None:
            return False
        try:
            for _ in range(3):
                if not await _is_safe_public_url(url):
                    return False
                proxy_url = active_proxy_for_url(url)
                client_key = proxy_url or "direct"
                if client_key not in shared_clients:
                    shared_clients[client_key] = httpx.AsyncClient(**_client_kwargs(3, proxy_url))
                response = await shared_clients[client_key].head(url, timeout=3, follow_redirects=False)
                if response.is_redirect:
                    url = urllib.parse.urljoin(url, response.headers.get("location", ""))
                    continue
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                length = response.headers.get("content-length", "")
                return (response.status_code == 200 and content_type in {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
                        and (not length.isdigit() or int(length) >= 2048))
        except Exception:
            return False
        return False

    def _image_client(url: str):
        if httpx is None:
            raise ValueError("Image loading requires httpx.")
        proxy_url = active_proxy_for_url(url)
        client_key = proxy_url or "direct"
        if client_key not in shared_clients:
            shared_clients[client_key] = httpx.AsyncClient(**_client_kwargs(6, proxy_url))
        return shared_clients[client_key]

    async def _load_search_image(url: str) -> Path:
        if httpx is None:
            raise ValueError("Image loading requires httpx.")
        return await load_search_image(
            url, registry.artifact_dir / "search-images", _is_safe_public_url, _image_client,
            _is_transient_error,
        )

    if exa_configuration_status()[0]:
        register_image_search(registry, _image_pages, _is_safe_public_url, search_cache_ttl,
                              _image_preview_available, _load_search_image)

    registry.register(ToolDef(
        name="search_web",
        description=(
            "通过 Exa、SearXNG 或 DeepSeek 搜索网页并返回轻量候选链接（标题、URL、摘要）。"
            "provider=auto 时 category=news 或 science 优先使用 Exa，其余先用 SearXNG，两者间故障回退；"
            "page、engine 及 science/news 以外的 category 只在 SearXNG 生效，auto 下设置它们会改走 SearXNG；"
            "language、include_content 在 Exa 上不生效。"
            "DeepSeek 只在 provider=deepseek 或用户设为默认时使用，只用 query（最长 128 字符）和 max_results，"
            "query 支持 site:、-site:、-词、\"短语\"、lang:zh,en、after:/before: 等运算符。"
            "由 Exa 或 DeepSeek 返回的结果会注明未生效的参数。"
            "多个独立查询可同轮并行。摘要足以回答时直接引用；仅在摘要不足或需要核实原文时使用 web_extract。"
            "若仍缺关键证据，可主动使用浏览器访问原站或交互搜索补查，按信息需要自主选择，无需用户点名浏览器。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
                "max_results": {
                    "type": "integer",
                    "description": "最多返回条数 1-50，默认 5；SearXNG 每个站点最多 2 条，查询含 site: 时不限",
                    "default": 5,
                },
                "provider": {
                    "type": "string",
                    "enum": ["auto", "exa", "searxng", "deepseek"],
                    "description": "搜索后端；auto 自动路由并允许故障回退",
                    "default": "auto",
                },
                "language": {
                    "type": "string",
                    "enum": ["auto", "zh", "en", "ja", "all"],
                    "description": "语言：auto(自动检测), zh, en, all；仅 SearXNG 生效",
                    "default": "auto",
                },
                "category": {
                    "type": "string",
                    "enum": ["general", "science", "news", "it", "images", "social media"],
                    "description": "类别：general；science(论文、研究、基准)；news(新闻、最新动态、新发布)；其余类别仅 SearXNG 生效",
                },
                "engine": {
                    "type": "string",
                    "description": "指定引擎：google, baidu, bing, arxiv, wikipedia 等；仅 SearXNG 生效",
                },
                "page": {"type": "integer", "description": "翻页 1-5，默认 1；仅 SearXNG 生效", "default": 1},
                "include_content": {
                    "type": "boolean",
                    "description": "兼容选项：是否内联少量正文，默认 false；仅 SearXNG 生效，推荐使用 web_extract",
                    "default": False,
                },
                "content_results": {
                    "type": "integer",
                    "description": "兼容模式下内联正文的结果数，默认 2",
                    "default": 2,
                },
                "content_max_length": {
                    "type": "integer",
                    "description": "每个结果内联正文最大字符数，默认 1200",
                    "default": 1200,
                },
            },
            "required": ["query"],
        },
        fn=_search_web, risk="network", approval="never", idempotent=True, parallel_safe=True, public_web_read=True,
        public_web_text=_public_parts,
        sandboxed=True, group="web",
    ))

    registry.register(ToolDef(
        name="web_extract",
        description=(
            "通过可配置后端瀑布流读取网页并返回干净 Markdown。auto 按 Tavily、Exa、Parallel、"
            "Firecrawl、直接 HTTP 的顺序选择并逐 URL 故障回退；整条链失败时会从搜索结果中"
            "有界重试最多 2 个公开候选，并在结果中标明恢复来源。DeepSeek Fetch 只在 provider=deepseek "
            "或用户配置为首选时使用，失败后接上述顺序。一次最多 5 个公开 URL，"
            "超出的不会读取，并列在结果的 not_processed 中。"
            "提取成功不代表问题已回答；遇到折叠 FAQ、动态内容或需站内搜索等信息缺口，可主动用浏览器交互补查。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 5,
                    "description": "需要读取的完整公开网页 URL，最多 5 个",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "每个网页最多返回字符数 500-50000，默认 15000；超出时保存全文并返回头尾窗口",
                    "default": 15000,
                },
                "provider": {
                    "type": "string",
                    "enum": ["auto", "tavily", "exa", "parallel", "firecrawl", "http", "deepseek"],
                    "description": "首选提取后端；默认 auto",
                    "default": "auto",
                },
            },
            "required": ["urls"],
        },
        checks_network_hops=lambda args: args.get("provider", "auto") in {"auto", "http"},
        fn=_web_extract, risk="network", approval="never", idempotent=True, parallel_safe=True, public_web_read=True,
        public_web_text=_public_parts,
        sandboxed=True,
        timeout=None,
        group="web",
    ))

    registry.register(ToolDef(
        name="fetch_url",
        description=(
            "抓取静态 HTML 并返回清洗后的文本，不返回原始 HTML，也不执行 JS；script/style 等内容会被移除。"
            "结果未包含答案不代表源 HTML 没有答案。结果带 URL 缓存；需渲染时可用 web_extract，需展开或站内查询时可用浏览器交互。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "完整 URL（需 http/https 开头）"},
                "max_length": {
                    "type": "integer",
                    "description": "返回最大字符数 500-50000，默认 8000；超出时截断并注明全文长度",
                    "default": 8000,
                },
            },
            "required": ["url"],
        },
        checks_network_hops=True,
        fn=_fetch_url, risk="network", approval="never", idempotent=True, parallel_safe=True,
        public_web_text=_public_parts,
        permission_check=_page_permission, permission_grant=grant_page, permission_authoritative=True,
        sandboxed=True, group="web",
    ))

    registry.register(ToolDef(
        name="search_status",
        description="检查联网链路：SearXNG JSON 搜索、Firecrawl 网页提取及跨平台 browser extractor（浏览器提取器）。",
        parameters={"type": "object", "properties": {}},
        fn=_search_status, risk="network", approval="never", idempotent=True,
        sandboxed=True, group="web",
        # Diagnostics only; opt in with AGENT_TOOL_EXPOSE=search_status.
        expose_by_default=False, allow_hidden_execution=True,
    ))

    registry.register(ToolDef(
        name="extract_url",
        description=(
            "提取网页内容；默认先异步静态抓取，遇到 SPA/反爬/短正文自动降级到浏览器。"
            "可传 browser_first=true 直接走浏览器。浏览器提取器优先用 JSON BROWSER_EXTRACT_ARGV 配置；"
            "legacy BROWSER_EXTRACT_CMD 优先于 WSL_EXTRACT_CMD 回退。自定义状态命令由 "
            "BROWSER_EXTRACT_STATUS_CMD 配置；未配置时只检查 executable/wrapper readiness。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "完整 URL"},
                "max_length": {"type": "integer", "description": "最大字符数，默认 12000", "default": 12000},
                "browser_first": {"type": "boolean", "description": "是否跳过静态抓取直接走浏览器", "default": False},
                "min_static_chars": {
                    "type": "integer",
                    "description": "静态正文少于该字符数时走浏览器，默认 500",
                    "default": 500,
                },
            },
            "required": ["url"],
        },
        fn=_extract_url, risk="network", approval="never", idempotent=True,
        sandboxed=True, group="web",
        # fetch_url and web_extract read pages, the browser tools render them;
        # opt in with AGENT_TOOL_EXPOSE=extract_url.
        expose_by_default=False, allow_hidden_execution=True,
    ))

    return search_provider_state


async def _close_httpx_clients(clients: dict) -> None:
    pending = list(clients.values())
    clients.clear()
    for client in pending:
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()


def _close_httpx_clients_sync(clients: dict) -> None:
    if not clients:
        return
    try:
        asyncio.run(_close_httpx_clients(clients))
    except RuntimeError:
        # Interpreter shutdown or an already-running loop can make atexit cleanup
        # best-effort. Normal tool execution keeps using the shared clients.
        clients.clear()


def _http_get_urllib(
    url: str,
    timeout: int,
    http_proxy: str | None,
    require_same_origin: bool = False,
) -> tuple[str | None, str | None]:
    handlers = []
    if http_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": http_proxy, "https": http_proxy}))
    opener = urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
            )
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            if require_same_origin:
                final_url = str(resp.geturl() or "")
                if normalized_origin(final_url) != normalized_origin(url):
                    return None, f"Cross-origin redirect blocked: {url} -> {final_url or '(unknown)'}"
            return resp.read().decode("utf-8", errors="replace"), None
    except Exception as e:
        return None, _transport_error(e)


def _http_post_json_urllib(
    url: str,
    payload: dict,
    timeout: int,
    headers: dict[str, str] | None = None,
    http_proxy: str | None = None,
) -> dict:
    request_headers = {
        "Content-Type": "application/json",
        "User-Agent": "Agent-System/0.2",
        **(headers or {}),
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    handlers = []
    if http_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": http_proxy, "https": http_proxy}))
    opener = urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Answer a redirect as an HTTP error, so request headers never reach another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_post_status_urllib(
    url: str,
    payload: dict,
    timeout: int,
    headers: dict[str, str],
    http_proxy: str | None = None,
) -> tuple[int, str]:
    """POST JSON without following redirects; returns (status, body) for any HTTP answer."""
    handlers: list[urllib.request.BaseHandler] = [_RefuseRedirects()]
    if http_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": http_proxy, "https": http_proxy}))
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"User-Agent": "Agent-System/0.2", **headers},
        method="POST",
    )
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return exc.code, body
