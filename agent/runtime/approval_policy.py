"""Installation-owned hard rules and bounded user preferences for approval reviews."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import os
import posixpath
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import sys
import threading
import unicodedata
from typing import TYPE_CHECKING, TypeGuard
from urllib.parse import urlsplit

from .json_preferences import unique_object
from .tool_failure import ToolFailure

if TYPE_CHECKING:
    from .tools.files import FilesystemPolicy, FilesystemRoot

ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
KINDS = {"tool", "command_prefix", "command_program", "path_prefix", "domain"}
EXECUTION = {"execute_shell", "bash", "execute_python", "run_code", "notebook_execute"}


class PolicyDenied(Exception):
    def __init__(self, rule_id: str, cause: str = "matched"):
        self.rule_id = rule_id
        self.cause = cause
        super().__init__(f"Installation policy denied this call ({rule_id}, {cause}).")

    def failure(self):
        return ToolFailure("policy_denied", str(self), False, details={"rule_id": self.rule_id, "cause": self.cause})


def safe_id(value: object) -> TypeGuard[str]:
    from agent.channels.approvals import hide_credentials

    return isinstance(value, str) and ID.fullmatch(value) is not None and hide_credentials(value) == value


def hostname(value: str) -> str:
    value = value.rstrip(".")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        host = value.encode("idna").decode("ascii").lower()
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
        ):
            raise ValueError("Invalid domain name.")
        return host


def _path_key(path: Path) -> Path:
    text = unicodedata.normalize("NFC", os.path.normpath(path))
    return Path(text.casefold() if sys.platform == "darwin" or os.name == "nt" else text)


def _forms(path: Path):
    return {_path_key(path), _path_key(path.resolve())}


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    pattern: str
    words: tuple[str, ...]
    enforce_in_yolo: bool
    windows_words: tuple[str, ...] = ()


def rules_from(settings: dict) -> tuple[Rule, ...]:
    rows = settings.get("approval_deny_rules", [])
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("Invalid approval_deny_rules.")
    rules, ids = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"id", "kind", "pattern", "enforce_in_yolo", "reason"}:
            raise ValueError("Invalid deny rule fields.")
        identity, kind, pattern = (row.get(k) for k in ("id", "kind", "pattern"))
        yolo = row.get("enforce_in_yolo", True)
        reason = row.get("reason", "")
        if (
            not safe_id(identity)
            or identity in ids
            or not isinstance(kind, str)
            or kind not in KINDS
            or type(yolo) is not bool
            or not isinstance(reason, str)
            or len(reason) > 512
            or not isinstance(pattern, str)
            or not pattern.strip()
            or len(pattern) > 4096
            or "\x00" in pattern
        ):
            raise ValueError("Invalid deny rule ID, pattern, reason or tier.")
        words = windows_words = ()
        if kind == "domain":
            pattern = hostname(pattern)
        elif kind == "path_prefix":
            path = Path(pattern).expanduser()
            if not path.is_absolute():
                raise ValueError("A denied path must be absolute or start with ~/.")
            pattern = str(path)
        elif kind == "command_prefix":
            words = tuple(shlex.split(pattern))
            lexer = shlex.shlex(pattern, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = lexer.escape = ""
            windows_words = tuple(lexer)
            if not words or not words[0]:
                raise ValueError("A command prefix needs a program.")
        elif kind == "command_program":
            if not re.fullmatch(r"[A-Za-z0-9_./+: \\-]+", pattern) or (
                "/" not in pattern and "\\" not in pattern and " " in pattern
            ):
                raise ValueError("Choose a literal program.")
            words = (pattern,)
        elif not re.fullmatch(r"[\w.:-]+", pattern):
            raise ValueError("Choose a literal tool name.")
        ids.add(identity)
        rules.append(Rule(identity, kind, pattern, words, yolo, windows_words))
    return tuple(rules)


class InstallationRules:
    """Cache decoded settings by file identity. Failed reads never install an empty policy."""

    def __init__(self, path: Path, *, required_file=False, presence: Path | None = None):
        self.presence = presence
        self.required_file = required_file
        self.path = path.absolute()
        self._stamp = None
        self._last: tuple[Rule, ...] = ()
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            observed = False
            try:
                st = self.path.stat()
                observed = True
                stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                if self._stamp != stamp:
                    with self.path.open("rb") as reader:
                        settings = json.load(reader, object_pairs_hook=unique_object)
                        if not isinstance(settings, dict):
                            raise ValueError("Invalid settings object.")
                        rules = rules_from(settings)
                    end = self.path.stat()
                    if (end.st_dev, end.st_ino, end.st_mtime_ns, end.st_ctime_ns, end.st_size) != stamp:
                        raise PolicyDenied("settings", "configuration_changed")
                    if rules and self.presence is not None:
                        # Remember only that this installation has enforced rules, never their contents.
                        self.presence.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        try:
                            self.presence.touch(mode=0o600, exist_ok=False)
                        except FileExistsError:
                            pass
                    self._last, self._stamp = rules, stamp
            except FileNotFoundError:
                was_configured = self.required_file or observed or self._stamp is not None or self.path.is_symlink()
                if not was_configured and self.presence is not None:
                    try:
                        self.presence.lstat()
                        was_configured = True
                    except FileNotFoundError:
                        pass
                    except OSError:
                        raise PolicyDenied("settings", "configuration_unavailable") from None
                if was_configured:
                    raise PolicyDenied("settings", "configuration_unavailable") from None
                self._stamp = None
            except (ValueError, OSError, RuntimeError, RecursionError):
                raise PolicyDenied("settings", "configuration_invalid") from None
            return self._last


@lru_cache(maxsize=64)
def _store(path: Path, state: Path) -> InstallationRules:
    key = hashlib.sha256(os.fsencode(_path_key(path))).hexdigest()
    return InstallationRules(path, presence=state / "approval-policy" / (key + ".required"))


def installation(path: Path) -> InstallationRules:
    from .paths import state_dir

    return _store(path.absolute(), state_dir())


def preferences(settings: dict):
    """Validate IDs and fields before redaction. Raw text never enters approval storage."""
    raw = settings.get("auto_review_smart_policy", {})
    if not isinstance(raw, dict) or set(raw) - {"environment", "allow_guidance", "deny_guidance"}:
        raise ValueError("Invalid smart_policy fields.")
    env = raw.get("environment", "")
    if not isinstance(env, str) or len(env) > 16000:
        raise ValueError("Invalid smart_policy environment.")
    data: dict = {"environment": env}
    seen = set()
    for key in ("deny_guidance", "allow_guidance"):
        rows = raw.get(key, [])
        if not isinstance(rows, list) or len(rows) > 32:
            raise ValueError("Invalid smart_policy guidance.")
        for row in rows:
            if (
                not isinstance(row, dict)
                or set(row) != {"id", "text"}
                or not safe_id(row["id"])
                or row["id"] in seen
                or not isinstance(row["text"], str)
                or not row["text"].strip()
                or len(row["text"]) > 16000
            ):
                raise ValueError("Invalid or duplicate smart_policy preference.")
            seen.add(row["id"])
        data[key] = rows
    return data


def preference_version(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def projected_preferences(data, scrub):
    # Keep whole deny instructions. A truncated negation changes their meaning.
    result: dict = {
        k: [{"id": row["id"], "text": scrub(row["text"])[0]} for row in data[k]]
        for k in ("deny_guidance", "allow_guidance")
        if data[k]
    }
    if data["environment"]:
        result["environment"] = scrub(data["environment"])[0]
    return result


def policy_characters(projected):
    return len(json.dumps(projected, ensure_ascii=False, separators=(",", ":")))


def outbound_preferences(data, scrub):
    result = projected_preferences(data, scrub)
    if policy_characters(result) > 2000:
        raise ValueError("The redacted smart policy exceeds 2000 characters.")
    return result


class Effects:
    """Only executable positions and identified operation operands. The data stays in-process."""

    def __init__(self):
        self.items: list[tuple] = []
        self.overflow = False

    def add(self, kind, *args):
        if len(self.items) < 4096:
            self.items.append((kind, *args))
        else:
            self.overflow = True

    def extend(self, other):
        self.overflow |= other.overflow
        for item in other.items:
            self.add(*item)

    def path(self, raw, cwd, dialect, namespace, paths, *, tree=False):
        self.add("path_prefix", raw, cwd, dialect, namespace, paths, tree)

    def may_use_network(self) -> bool:
        return self.overflow or any(
            item[0] == "domain" or item[0] == "unknown" and "domain" in item[1:]
            for item in self.items
        )

    def names_network(self) -> bool:
        return self.overflow or any(item[0] == "domain" for item in self.items)

    def check(self, rules):
        effect_rules = [r for r in rules if r.kind != "tool"]
        if not effect_rules:
            return
        # Bound filesystem lookups as well as the number of operands retained from the parser.
        if self.overflow or len(self.items) * len(effect_rules) > 16384:
            raise PolicyDenied(effect_rules[0].id, "unresolved_effect")
        for kind, *args in self.items:
            for rule in effect_rules:
                if kind == "command" and rule.kind.startswith("command_"):
                    words, windows = args
                    if not words or any(c in words[0] for c in "$%`*?"):
                        raise PolicyDenied(rule.id, "unresolved_program")
                    program = words[0].replace("\\", "/") if windows else words[0]
                    configured = rule.windows_words if windows and rule.windows_words else rule.words
                    expected = configured[0].replace("\\", "/") if windows else configured[0]
                    if "/" not in expected:
                        program = program.rsplit("/", 1)[-1]
                    else:
                        program, expected = posixpath.normpath(program), posixpath.normpath(expected)
                    if windows:
                        expected, program = (
                            expected.casefold().removesuffix(".exe"),
                            program.casefold().removesuffix(".exe"),
                        )
                    uncertain = (
                        "/" in expected
                        and not (PureWindowsPath(program).is_absolute() if windows else program.startswith("/"))
                        and program.rsplit("/", 1)[-1] == expected.rsplit("/", 1)[-1]
                    )
                    if program == expected or uncertain:
                        prefix = configured[1:]
                        params = tuple(words[1 : 1 + len(prefix)])
                        if windows:
                            prefix, params = tuple(w.casefold() for w in prefix), tuple(w.casefold() for w in params)
                        if params == prefix:
                            raise PolicyDenied(rule.id, "unresolved_program" if uncertain else "matched")
                        if len(params) == len(prefix) and any(any(c in w for c in "$%`*?") for w in params):
                            raise PolicyDenied(rule.id, "unresolved_arguments")
                elif rule.kind == kind == "path_prefix":
                    raw, cwd, dialect, ns, paths, tree = args
                    if raw is None or not raw or any(c in raw for c in "$%`*?[]{}"):
                        raise PolicyDenied(rule.id, "unresolved_path")
                    try:
                        if raw.startswith(("~/", "~\\")) and (ns is None or ns.host_home):
                            raw = str(Path(raw).expanduser())
                        logical, host = paths._binding(raw, cwd, dialect, ns)
                        if not logical.is_absolute():
                            raise ValueError()
                        # A POSIX guest has its own logical namespace even for paths outside a bind mount.
                        if (
                            ns
                            and not ns.host_home
                            and isinstance(logical, PurePosixPath)
                            and rule.pattern.startswith("/")
                        ):
                            guest = PurePosixPath(unicodedata.normalize("NFC", posixpath.normpath(str(logical))))
                            prefix = PurePosixPath(unicodedata.normalize("NFC", posixpath.normpath(rule.pattern)))
                            if guest.is_relative_to(prefix) or tree and prefix.is_relative_to(guest):
                                raise PolicyDenied(rule.id)
                        names = [host] if host is not None else []
                        if ns and logical.is_relative_to(ns.visible_root):
                            names.append(ns.host_root.joinpath(*logical.relative_to(ns.visible_root).parts))
                        if not names and (ns is None or ns.host_home):
                            raise ValueError()
                        for path in names:
                            check_path(rule, Path(path), tree)
                    except (ValueError, OSError, RuntimeError):
                        raise PolicyDenied(rule.id, "unresolved_path") from None
                elif rule.kind == kind == "domain":
                    url, controlled = args
                    check_domain(rule, url)
                    if not controlled:
                        raise PolicyDenied(rule.id, "uncontrolled_transport")
                elif kind == "unknown" and rule.kind in args:
                    raise PolicyDenied(rule.id, "unresolved_effect")


def check_path(rule: Rule, path: Path, tree=False, *, lexical_only=False):
    try:
        denied = {_path_key(Path(rule.pattern))} if lexical_only else _forms(Path(rule.pattern))
        actual = {_path_key(path)} if lexical_only else _forms(path)
    except (OSError, RuntimeError, ValueError):
        raise PolicyDenied(rule.id, "unresolved_path") from None
    if any(p.is_relative_to(q) or tree and q.is_relative_to(p) for p in actual for q in denied):
        raise PolicyDenied(rule.id)


def check_domain(rule, url):
    try:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.scheme not in {"http", "https", "ftp", "ssh", "git"} or "\\" in parsed.netloc:
            raise ValueError()
        host = hostname(parsed.hostname)
    except (ValueError, TypeError, UnicodeError, AttributeError):
        raise PolicyDenied(rule.id, "unresolved_domain") from None
    if host == rule.pattern or host.endswith("." + rule.pattern):
        raise PolicyDenied(rule.id)


@dataclass
class CallPolicy:
    store: InstallationRules
    tier: Callable[[], str]
    tool: str
    risk: str
    root: Path
    targets: Callable | None = None
    guarded_network: bool | Callable[[dict], bool] = False
    effects: Effects | None = None
    ready: bool = False
    read_intent: object | None = None
    approved_file: tuple | None = None
    read_target: tuple[Path, os.stat_result] | None = None
    review_current: Callable[[], bool] | None = None
    private_egress: Callable[[], bool] | None = None
    approved_upload: tuple[str, int] | None = field(default=None, init=False, repr=False)
    pending_network_paths: frozenset[str] = field(default_factory=frozenset, init=False, repr=False)
    # One call can use a separate file policy for browser uploads.
    file_grants: dict[FilesystemPolicy, dict[str, FilesystemRoot]] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )

    def rules(self):
        return tuple(r for r in self.store.load() if r.enforce_in_yolo or self.tier() != "yolo")

    def tool_rules(self):
        rules = self.rules()
        for rule in rules:
            if rule.kind == "tool" and rule.pattern == self.tool:
                raise PolicyDenied(rule.id)
        return rules

    def check(self, args, *, cached_file_origin: str | None = None):
        rules = self.tool_rules()
        if not rules:
            return
        path_rules = [rule for rule in rules if rule.kind == "path_prefix"]
        if path_rules:
            targets = (
                self.targets(args)
                if self.targets is not None
                else [
                    (
                        args[k],
                        self.tool in {"search_files", "search_text"}
                        or self.tool == "str_replace_editor"
                        and args.get("command") == "view",
                    )
                    for k in ("path", "file_path", "source_path", "target_path", "destination", "output_path")
                    if isinstance(args.get(k), str) and args[k]
                ]
            )
            if self.tool in {"search_files", "search_text"} and not args.get("path"):
                targets = [(".", True)]
            if cached_file_origin is not None:
                from .review_sources import file_origin
                requested = args.get("path", ".")
                try:
                    target = (self.root / Path(requested).expanduser()).resolve(strict=True)
                except (TypeError, ValueError, RuntimeError, OSError):
                    raise PolicyDenied(path_rules[0].id, "unverified_cached_path") from None
                if file_origin(target) != cached_file_origin:
                    raise PolicyDenied(path_rules[0].id, "unverified_cached_path")
                # Check the same physical name used for the receipt even if an alias moves again.
                targets = [*targets, (str(target), any(tree for _, tree in targets))]
            for raw, tree in targets:
                for rule in path_rules:
                    check_path(rule, self.root / Path(raw).expanduser(), tree,
                               lexical_only=raw in self.pending_network_paths)
        for rule in rules:
            if rule.kind == "domain" and (
                self.risk == "network"
                or self.tool.startswith("browser_")
                and self.tool not in {"browser_stop", "browser_tabs", "browser_status"}
            ):
                urls = args.get("urls", ())
                for url in ([args["url"]] if "url" in args else []) + (urls if isinstance(urls, list) else []):
                    check_domain(rule, url)
                guarded = self.guarded_network(args) if callable(self.guarded_network) else self.guarded_network
                if not guarded:
                    raise PolicyDenied(rule.id, "uncontrolled_transport")
        if self.effects is not None:
            self.effects.check(rules)
        elif self.ready and self.tool in EXECUTION:
            relevant = next((r for r in rules if r.kind != "tool"), None)
            if relevant:
                raise PolicyDenied(relevant.id, "unresolved_execution")


_CURRENT: ContextVar[CallPolicy | None] = ContextVar("installation_call_policy", default=None)


@contextmanager
def active(call: CallPolicy):
    token = _CURRENT.set(call)
    try:
        yield
    finally:
        # A worker may still hold a copy of this context after cancellation.
        call.approved_upload = None
        call.file_grants.clear()
        _CURRENT.reset(token)


def current():
    return _CURRENT.get()


def path_boundary(path, *, tree=False):
    scope = current()
    if scope is not None:
        for rule in scope.rules():
            if rule.kind == "path_prefix":
                check_path(rule, Path(path), tree)


def url_boundary(url):
    scope = current()
    if scope is not None:
        for rule in scope.rules():
            if rule.kind == "domain":
                check_domain(rule, url)


@contextmanager
def supervised(handoff):
    record = handoff.get("policy") if isinstance(handoff, dict) else None
    if record is None:
        yield
        return
    presence = record.get("presence")
    store = InstallationRules(
        Path(record["path"]), required_file=record["required_file"], presence=Path(presence) if presence else None
    )
    scope = CallPolicy(store, lambda: record["tier"], record["tool"], "execute", Path(handoff["workspace"]))
    scope.check({})
    with active(scope):
        yield
