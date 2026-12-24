"""Bounded lexical analysis for shell approval and execution checks."""

from __future__ import annotations

import hashlib
import re
import threading
from bisect import bisect_right
from contextlib import contextmanager
from contextvars import ContextVar
from collections import OrderedDict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from io import StringIO
from itertools import takewhile
from pathlib import Path
from typing import Literal


Stage = Literal["hard", "review"]
Dialect = Literal["bash", "sh", "wsl", "cmd", "powershell"]


@dataclass(frozen=True)
class ParserLimits:
    base_steps: int
    steps_per_char: int
    max_steps: int
    max_bytes: int
    max_depth: int


HARD_LIMITS = ParserLimits(2_000_000, 16, 4_000_000, 256 * 1024, 16)
REVIEW_LIMITS = ParserLimits(512_000, 16, 1_500_000, 256 * 1024, 3)


class ParserBudgetExceeded(Exception):
    """Distinct from grammar errors: legacy ValueError fallbacks must never swallow this."""

    def __init__(self, stage: Stage, reason: str, used: int, limit: int):
        self.stage, self.reason, self.used, self.limit = stage, reason, used, limit
        super().__init__(f"{stage} shell scan exceeded {reason} limit of {limit}")


class ScanCancelled(Exception):
    pass


@dataclass
class ParserBudget:
    stage: Stage
    limit: int
    limits: ParserLimits
    cache: bool
    stop: threading.Event | None
    used: int = 0
    deepest: int = 0
    frames: int = 0

    def charge(self, steps: int = 1) -> None:
        if self.stop is not None and self.stop.is_set():
            raise ScanCancelled("Shell scan cancelled")
        if steps > self.limit - self.used:
            self.used = self.limit
            raise ParserBudgetExceeded(self.stage, "steps", self.used, self.limit)
        self.used += steps

    def input(self, text: str) -> None:
        # Check code-point length before allocating an encoded copy of untrusted input.
        if len(text) > self.limits.max_bytes or len(text.encode("utf-8", "surrogatepass")) > self.limits.max_bytes:
            raise ParserBudgetExceeded(self.stage, "input bytes", self.used, self.limits.max_bytes)
        self.charge(len(text) + 1)

    def depth(self, level: int) -> None:
        self.deepest = max(self.deepest, level)
        if level > self.limits.max_depth:
            raise ParserBudgetExceeded(self.stage, "nesting", self.used, self.limits.max_depth)


_BUDGET: ContextVar[ParserBudget | None] = ContextVar("shell_parser_budget", default=None)


@contextmanager
def parser_budget(
    command: str,
    *,
    stage: Stage = "hard",
    limits: ParserLimits | None = None,
    cache: bool = True,
    stop: threading.Event | None = None,
) -> Iterator[ParserBudget]:
    """One allowance per phase and invocation, including all recursive scans."""
    parent = _BUDGET.get()
    if parent is not None:
        parent.input(command)
        yield parent
        return
    limits = limits or (HARD_LIMITS if stage == "hard" else REVIEW_LIMITS)
    budget = ParserBudget(
        stage, min(limits.max_steps, limits.base_steps + limits.steps_per_char * len(command)), limits, cache, stop
    )
    token = _BUDGET.set(budget)
    try:
        budget.input(command)
        yield budget
    finally:
        _BUDGET.reset(token)


def charge(steps: int = 1) -> None:
    if budget := _BUDGET.get():
        budget.charge(steps)


def check_depth(level: int) -> None:
    if budget := _BUDGET.get():
        budget.depth(level)


_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


@dataclass(frozen=True)
class _WrapperOptions:
    flags: str = ""
    values: str = ""
    optional: str = ""
    long_flags: tuple[str, ...] = ()
    long_values: tuple[str, ...] = ()
    long_optional: tuple[str, ...] = ()
    info_flags: bool = False


_SHELL_WRAPPERS = {
    "env": _WrapperOptions(
        "0iv",
        "uCPSa",
        long_flags=("null", "ignore-environment", "debug", "list-signal-handling"),
        long_values=("unset", "chdir", "split-string", "argv0"),
        long_optional=("block-signal", "default-signal", "ignore-signal"),
        info_flags=True,
    ),
    "command": _WrapperOptions("pvV"),
    "exec": _WrapperOptions("cl", "a"),
    "time": _WrapperOptions(
        "alhpqvV",
        "of",
        long_flags=("append", "portability", "quiet", "verbose"),
        long_values=("format", "output"),
        info_flags=True,
    ),
    "nohup": _WrapperOptions(info_flags=True),
    "nice": _WrapperOptions(values="n", long_values=("adjustment",), info_flags=True),
    "timeout": _WrapperOptions(
        "fpv",
        "ks",
        long_flags=("foreground", "preserve-status", "verbose"),
        long_values=("kill-after", "signal"),
        info_flags=True,
    ),
    "xargs": _WrapperOptions(
        "0oprtx",
        "adEIJLnPRSs",
        "eil",
        long_flags=("null", "open-tty", "interactive", "no-run-if-empty", "show-limits", "verbose", "exit"),
        long_values=("arg-file", "delimiter", "max-args", "max-procs", "max-chars", "process-slot-var"),
        long_optional=("eof", "replace", "max-lines"),
        info_flags=True,
    ),
    "caffeinate": _WrapperOptions("dimsu", "tw"),
    "taskpolicy": _WrapperOptions("bBas", "dgctlSmjp"),
    "stdbuf": _WrapperOptions(values="ioe", long_values=("input", "output", "error"), info_flags=True),
    "builtin": _WrapperOptions(),
    "sudo": _WrapperOptions(
        "AbEHnPS",
        "ughpCT",
        long_flags=("non-interactive", "set-home"),
        long_values=("user", "group", "host", "prompt", "command-timeout"),
    ),
    "ionice": _WrapperOptions("t", "cn", long_flags=("ignore",), long_values=("class", "classdata")),
}
# Programs that start another one and mean the same on Windows, where Git for Windows installs
# most of them. ``time`` and ``timeout`` are different Windows commands.
_NATIVE_SHELL_WRAPPERS = frozenset({"xargs", "nohup", "nice", "stdbuf", "sudo"})
_ARCH_FLAGS = frozenset({"-32", "-64", "-c", "-h", "-i386", "-x86_64", "-x86_64h", "-arm64", "-arm64e", "-arm64_32"})
_ARCH_VALUES = frozenset({"-arch", "-d", "-e"})
_NICE_ADJUSTMENT = re.compile(r"-[-+]?[0-9]+")
_SHELL_PREFIXES = frozenset({"!", "{", "}", "if", "then", "elif", "else", "while", "until", "do", "fi", "done", "esac"})
_SHELL_HEADERS = frozenset({"for", "select", "case"})
_ARRAY_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]+\])?\+?=")
_SHELL_OPERATORS = ";&|<>()"
_SHELL_SUBSTITUTION = re.compile(r"[$<>](?:\\\n)*\(")
_SHELL_HEREDOC = re.compile(r"<(?:\\\n)*<(?:\\\n)*[<-]?")
_ANSI_QUOTE = r"\$'(?:\\[\s\S]|[^'\\])*'"
_SHELL_QUOTED = _ANSI_QUOTE + r"""|'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]"""
_SHELL_QUOTING = re.compile(_SHELL_QUOTED)
_SHELL_LEXEME = re.compile(
    r"(?P<redirection>&>>|&>|<<<|<<-|<<|<>|<&|<|>>|>\||>&|>)"
    r"|(?P<separator>;;&|;&|&&|\|\||\|&|[;&|()\n])"
    rf"""|(?P<word>(?:{_SHELL_QUOTED}|[^ \t\r\n;&|()<>'"\\])+)"""
)
_FIND_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_GIT_SWITCHES = frozenset(
    {
        "-p",
        "--paginate",
        "-P",
        "--no-pager",
        "--no-replace-objects",
        "--no-lazy-fetch",
        "--no-optional-locks",
        "--no-advice",
        "--bare",
        "--literal-pathspecs",
        "--no-literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
    }
)
_GIT_VALUE_OPTIONS = frozenset({"--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"})
_GIT_SEPARATE_OPTIONS = frozenset({"-C", "-c", "--shallow-file"})
_GIT_INFO_OPTIONS = frozenset(
    {
        "--html-path",
        "--man-path",
        "--info-path",
        "--exec-path",
        "-v",
        "--version",
        "-h",
        "--help",
    }
)
_QUOTED_VARIABLE = re.compile(r'"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})"')


@dataclass(frozen=True)
class Script:
    path: str
    text: str
    kind: str
    cwd: Path | None

    @property
    def shell(self) -> bool:
        return self.kind == "shell"


@dataclass(frozen=True)
class Redirection:
    operator: str
    target: str
    descriptor: str
    raw_target: str = field(default="", compare=False, repr=False)


class DoubleQuotedVariable(str):
    """A normalized operand whose entire source word was one double-quoted variable."""


_ShellSyntaxRole = Literal["data", "pattern_group"]


@dataclass(frozen=True)
class HereDocument:
    delimiter: str
    quoted: bool
    strip_tabs: bool
    body: str


@dataclass
class ShellCommand:
    words: list[str]
    redirections: list[Redirection]
    substitutions: tuple[int, ...] = ()
    script: Script | None = None
    temporary_targets: frozenset[str] = frozenset()
    operators_before: tuple[str, ...] = ()
    next_pipe_stage: ShellCommand | None = field(default=None, repr=False)
    script_blocker: str | None = None
    syntax: _ShellSyntaxRole | None = None
    # Offsets of literal operands and child substitutions, kept only for commands that mix them.
    source_positions: dict[str | int, int] | None = field(default=None, repr=False, compare=False)
    inline: ShellText | None = field(default=None, repr=False)
    nested_programs: list[ShellText] = field(default_factory=list, repr=False)
    documents: tuple[HereDocument, ...] = ()
    raw_words: tuple[str, ...] = ()
    word_spans: tuple[tuple[int, int], ...] = field(default=(), repr=False, compare=False)
    start: int = 0
    end: int = 0

    @property
    def piped(self) -> bool:
        return any(op in {"|", "|&"} for op in self.operators_before)


@dataclass
class ShellText:
    commands: list[ShellCommand] = field(default_factory=list)
    substitutions: list[ShellText] = field(default_factory=list)
    heredocs: list[str] = field(default_factory=list)
    background: bool = False
    source: str = ""
    dialect: Dialect = "bash"
    arithmetic: bool = False
    documents: list[HereDocument] = field(default_factory=list)


@dataclass(frozen=True)
class _Heredoc:
    delimiter: str
    quoted: bool
    strip_tabs: bool
    offset: int


_ANSI_ESCAPE = re.compile(r"""\\([abefnrtvE\\'"?]|[0-7]{1,3}|x[0-9a-fA-F]{1,2}|[uU][0-9a-fA-F]{1,8}|c.)""")
_ANSI_ESCAPE_CHARS = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}
_ESCAPED_CHARACTER = re.compile(r"\\[\s\S]")


def _ansi_character(escape: re.Match[str]) -> str:
    value = escape[1]
    if value in _ANSI_ESCAPE_CHARS:
        return _ANSI_ESCAPE_CHARS[value]
    if value.startswith("c"):
        return chr(ord(value[1]) & 31)
    if value[0] in "01234567":
        return chr(int(value, 8) & 255)
    return chr(int(value[1:], 16))


def _shell_word(raw: str) -> str:
    if not any(mark in raw for mark in ("'", '"', "\\")):
        return raw
    parts: list[str] = []
    start = 0

    def unescape(match: re.Match[str]) -> str:
        char = match[0][1]
        if char == "\n":
            return ""
        return char if char in {'"', "\\", "$", chr(96)} else match[0]

    for match in _SHELL_QUOTING.finditer(raw):
        charge(1 + match.end() - match.start())
        parts.append(raw[start : match.start()])
        token = match[0]
        if token.startswith("$'"):
            parts.append(_ANSI_ESCAPE.sub(_ansi_character, token[2:-1]).partition("\0")[0])
        elif token.startswith("'"):
            parts.append(token[1:-1])
        elif token.startswith('"'):
            parts.append(_ESCAPED_CHARACTER.sub(unescape, token[1:-1]))
        elif token != "\\\n":
            parts.append(token[1:])
        start = match.end()
    parts.append(raw[start:])
    return "".join(parts)


def split_argument_words(value: str) -> list[str]:
    """Split wrapper option text like POSIX shlex, with bounded work and no shell execution."""
    charge(len(value))
    result: list[str] = []
    word: list[str] = []
    quote = ""
    started = False
    i = 0
    while i < len(value):
        charge()
        c = value[i]
        i += 1
        if not quote and c in " \t\r\n":
            if started:
                result.append("".join(word))
                word.clear()
                started = False
        elif c == quote:
            quote = ""
        elif not quote and c in {"'", '"'}:
            quote, started = c, True
        elif c == "\\" and quote != "'":
            if i >= len(value):
                raise ValueError("Unclosed wrapper escape")
            escaped = value[i]
            i += 1
            if quote and escaped not in {quote, "\\"}:
                word.append("\\")
            word.append(escaped)
            started = True
        else:
            word.append(c)
            started = True
    if quote:
        raise ValueError("Unclosed wrapper quote")
    if started:
        result.append("".join(word))
    return result


def _prefix_words(words: list[str]) -> bool:
    if not words:
        return True
    charge()
    if words[0] not in _SHELL_PREFIXES:
        return False
    # Prefix-heavy input revisits earlier words. Charge bounded chunks before
    # each scan so the watchdog cost does not dominate the work it measures.
    for start in range(1, len(words), 64):
        block = words[start : start + 64]
        charge(len(block))
        if not all(word in _SHELL_PREFIXES for word in block):
            return False
    return True


@dataclass
class _ShellSyntax:
    """Track data regions while the lexer still knows the spelling and adjacency of tokens."""

    data_depth: int = 0
    cases: list[Literal["subject", "in", "pattern", "body"]] = field(default_factory=list)
    case_pattern_start: bool = False
    case_pattern_depth: int = 0
    test_expression: bool = False
    array_open: int = -1
    case_group_open: int = -1

    @property
    def in_data(self) -> bool:
        return bool(self.data_depth or (self.cases and self.cases[-1] != "body"))

    def end_case_without_in(self, word: str) -> bool:
        if self.cases and self.cases[-1] == "in" and word != "in":
            self.cases.pop()
            return True
        return False

    def word_role(self, raw: str, words: list[str], *, target: bool, adjacent_open: int) -> _ShellSyntaxRole | None:
        if self.data_depth:
            return "data"
        head = not target and _prefix_words(words)
        if raw == "[[" and head and not self.in_data:
            self.test_expression = True
        if self.test_expression:
            if raw == "]]":
                self.test_expression = False
            return None
        if self.cases:
            phase = self.cases[-1]
            if phase == "subject":
                self.cases[-1] = "in"
                return "data"
            if phase == "in":
                self.cases[-1] = "pattern"
                self.case_pattern_start = True
                return "data"
            if raw == "esac" and (self.case_pattern_start if phase == "pattern" else head):
                self.cases.pop()
                return "data"
            if phase == "pattern":
                self.case_pattern_start = False
                self.case_group_open = adjacent_open
                return "data"
        if raw == "case" and head:
            self.cases.append("subject")
            return "data"
        if adjacent_open >= 0:
            if not target and _ARRAY_ASSIGNMENT.fullmatch(raw):
                self.array_open = adjacent_open
                charge(len(words))
                prefix_only = all(word in _SHELL_PREFIXES or _ASSIGNMENT.match(word) for word in words)
                return "data" if prefix_only else None
            function_name = words[-1:] == ["function"] and _prefix_words(words[:-1])
            if target or (words and not function_name):
                return "pattern_group"
        return None

    def separator(self, op: str, start: int, text: str, arithmetic_starts: set[int]) -> None:
        if self.data_depth:
            self.data_depth += (op == "(") - (op == ")")
        elif self.cases and self.cases[-1] == "pattern":
            if op == "(":
                self.case_pattern_start = False
                if start == self.case_group_open:
                    self.case_pattern_depth += 1
            elif op == ")":
                if self.case_pattern_depth:
                    self.case_pattern_depth -= 1
                else:
                    self.cases[-1] = "body"
        elif not self.test_expression:
            if op == "(" and (start == self.array_open or start in arithmetic_starts):
                self.data_depth = 1
            elif self.cases and (op in {";&", ";;&"} or (op == ";" and text.startswith(";;", start))):
                self.cases[-1] = "pattern"
                self.case_pattern_start = True


# Cache only immutable lexemes. Call sites always get new commands and new filesystem observations.
_LEXER_VERSION = 1
_CACHE_ENTRIES = 64
_CACHE_SOURCE = 8192
_CACHE_TOKENS = 256
_Lexeme = tuple[str, str, int, int]
_LEX_CACHE: OrderedDict[tuple[int, Dialect, bytes, bytes], tuple[tuple[str, int, int], ...]] = OrderedDict()
_CACHE_LOCK = threading.Lock()


def clear_shell_cache() -> None:
    with _CACHE_LOCK:
        _LEX_CACHE.clear()


def _lexemes(text: str, source: str, dialect: Dialect) -> Iterator[_Lexeme]:
    # Charge identically on hits and misses, including regex work and hashing.
    charge(len(text) + len(source))
    budget = _BUDGET.get()
    key = None
    if budget and budget.cache and max(len(source), len(text)) <= _CACHE_SOURCE:
        src_bytes, out_bytes = source.encode("utf-8", "surrogatepass"), text.encode("utf-8", "surrogatepass")
        if max(len(src_bytes), len(out_bytes)) <= _CACHE_SOURCE:
            key = (_LEXER_VERSION, dialect, hashlib.sha256(src_bytes).digest(), hashlib.sha256(out_bytes).digest())
    if key is not None:
        with _CACHE_LOCK:
            cached = _LEX_CACHE.get(key)
            if cached is not None:
                _LEX_CACHE.move_to_end(key)
        if cached is not None:
            for kind, start, end in cached:
                charge()
                yield kind, text[start:end], start, end
            return
    tokens = []
    for match in _SHELL_LEXEME.finditer(text):
        charge()
        token = (match.lastgroup or "", match[0], match.start(), match.end())
        if key is not None:
            if len(tokens) < _CACHE_TOKENS:
                tokens.append((token[0], token[2], token[3]))
            else:
                key = None
        yield token
    if key is not None:
        with _CACHE_LOCK:
            _LEX_CACHE[key] = tuple(tokens)
            _LEX_CACHE.move_to_end(key)
            if len(_LEX_CACHE) > _CACHE_ENTRIES:
                _LEX_CACHE.popitem(last=False)


def _shell_commands(
    text: str,
    substitution_offsets: list[int],
    continuations: set[int],
    arithmetic_starts: set[int],
    scope: ShellText,
    original,
) -> tuple[list[ShellCommand], bool]:
    commands: list[ShellCommand] = []
    words: list[str] = []
    raw_words: list[str] = []
    word_spans: list[tuple[int,int]] = []
    first_token: int | None = None
    redirections: list[Redirection] = []
    word_positions: dict[str | int, int] = {}
    pending: str | None = None
    descriptor = ""
    descriptor_end = -1
    offsets = deque(sorted(enumerate(substitution_offsets), key=lambda item: item[1]))
    operators: list[str] = []
    background = False
    syntax = _ShellSyntax()
    role: _ShellSyntaxRole | None = None

    def finish(end: int) -> None:
        nonlocal words, raw_words, word_spans, first_token, redirections, role, descriptor_end, word_positions
        if not (words or redirections or role):
            return
        indices = []
        while offsets and offsets[0][1] < end:
            indices.append(offsets.popleft()[0])
        cmd = ShellCommand(
            words,
            redirections,
            tuple(indices),
            operators_before=tuple(operators),
            syntax=role,
            raw_words=tuple(raw_words), word_spans=tuple(word_spans),
            start=original(first_token or 0),
            end=original(end),
        )
        raw_words, word_spans, first_token = [], [], None
        if indices:
            word_positions.update((i, substitution_offsets[i]) for i in indices)
            cmd.source_positions = word_positions
            word_positions = {}
        else:
            word_positions.clear()
        if cmd.piped and commands:
            commands[-1].next_pipe_stage = cmd
        commands.append(cmd)
        operators.clear()
        words, redirections = [], []
        role = None
        descriptor_end = -1

    # Keep source offsets until redirections are removed. Quoted operators
    # are words, and a file descriptor must touch its redirection operator.
    for kind, raw, start, end in _lexemes(text, scope.source, scope.dialect):
        if kind != "separator" and first_token is None:
            first_token = start
        if kind == "word":
            if syntax.end_case_without_in(raw):
                finish(start)
            adjacent = end if text.startswith("(", end) and end not in continuations else -1
            role = syntax.word_role(raw, words, target=pending is not None, adjacent_open=adjacent) or role
            charge(len(raw) + 1)
            word = _shell_word(raw)
            if substitution_offsets:
                word_positions.setdefault(word, start)
            if pending is None:
                if continuations and _QUOTED_VARIABLE.fullmatch(raw):
                    charge(len(continuations))
                if _QUOTED_VARIABLE.fullmatch(raw) and not any(start <= i <= end for i in continuations):
                    word = DoubleQuotedVariable(word)
                words.append(word)
                left, right = original(start), original(end)
                charge(right - left)
                raw_words.append(scope.source[left:right])
                word_spans.append((left, right))
                descriptor_end = end if raw.isascii() and raw.isdecimal() else -1
            else:
                redirections.append(Redirection(pending, word, descriptor, scope.source[original(start):original(end)]))
                pending = None
                descriptor_end = -1
        elif pending is not None:
            raise ValueError("Shell redirection has no target")
        elif kind == "redirection":
            if syntax.in_data:
                role = "data"
            else:
                descriptor = words.pop() if descriptor_end == start else ""
                if descriptor:
                    raw_words.pop()
                    word_spans.pop()
                pending = raw
        else:
            finish(start)
            syntax.separator(raw, start, text, arithmetic_starts)
            operators.append(raw)
            background |= raw == "&"
    if pending is not None:
        raise ValueError("Shell redirection has no target")
    finish(len(text))
    return commands, background


def _ambiguous_arithmetic_offsets(text: str) -> list[int]:
    """Index quotes, escapes, and parameter expansions that are unsafe to treat as arithmetic."""
    ambiguous: list[int] = []
    parameters: list[int] = []
    charge(len(text))
    for pos, char in enumerate(text):
        if char == "$" and text.startswith("${", pos):
            parameters.append(pos)
        elif char == "}" and parameters:
            parameters.pop()
        elif char in "()\\`'\"":
            # Every still-open expansion crosses this parenthesis, quote or escape.
            ambiguous.extend(parameters)
            parameters.clear()
            if char not in "()":
                ambiguous.append(pos)
    ambiguous.extend(parameters)
    return ambiguous


class _ShellScanner:
    """Find expansions before splitting simple commands and their redirections."""

    def __init__(self, text: str, dialect: Dialect = "bash") -> None:
        self.dialect: Dialect = dialect
        self.text = text
        self.index = 0
        self._paired_closings: dict[int, int | None] = {}
        self._ambiguous_offsets: list[int] | None = None

    def _arithmetic_open(self, first: int) -> bool:
        """Recognize arithmetic only when the raw region is unambiguous for both bash and zsh."""
        if not self.text.startswith("((", first):
            return False
        second = first + 1
        if second not in self._paired_closings:
            self._match_arithmetic_closings(second)
        close = self._paired_closings[second]
        if close is None or not self.text.startswith(")", close + 1):
            return False
        if self._ambiguous_offsets is None:
            self._ambiguous_offsets = _ambiguous_arithmetic_offsets(self.text)
        mark = bisect_right(self._ambiguous_offsets, second)
        return mark == len(self._ambiguous_offsets) or self._ambiguous_offsets[mark] >= close

    def _match_arithmetic_closings(self, second: int) -> None:
        # Each group owns its closing delimiter. Remember nested parenthesis matches for later lookaheads.
        pending = [(second, ")")]
        index = second + 1
        while pending and index < len(self.text):
            charge()
            opening, closing = pending[-1]
            pos = index
            char = self.text[pos]
            index += 1
            if char == "\\":
                index += 1
            elif char == closing:
                pending.pop()
                if closing == ")":
                    self._paired_closings[opening] = pos
            elif closing == "`":
                continue
            elif char in {'"', "`"}:
                pending.append((pos, char))
            elif char == "$" and self.text.startswith(("(", "{"), index):
                pending.append((index, ")" if self.text[index] == "(" else "}"))
                index += 1
            elif closing == '"':
                continue
            elif char == "'" or self.text.startswith("$'", pos):
                quoted = _SHELL_QUOTING.match(self.text, pos)
                if quoted is None:
                    break
                index = quoted.end()
            elif char == "(" and closing == ")":
                pending.append((pos, ")"))
        for opening, closing in pending:
            if closing == ")":
                self._paired_closings[opening] = None

    def scan(self, depth: int = 0, *, parenthesized: bool = False, arithmetic: bool = False) -> ShellText:
        budget = _BUDGET.get()
        if budget is None:
            raise RuntimeError("Missing parser budget")
        # Arithmetic can contain more arithmetic without increasing executable depth.
        if budget.frames >= 64:
            raise ParserBudgetExceeded(budget.stage, "parser frames", budget.used, 64)
        budget.frames += 1
        try:
            return self._scan_scope(depth, parenthesized=parenthesized, arithmetic=arithmetic)
        finally:
            budget.frames -= 1

    def _scan_scope(self, depth: int, *, parenthesized: bool, arithmetic: bool) -> ShellText:
        check_depth(depth)
        start = self.index
        parsed = ShellText(dialect=self.dialect, arithmetic=arithmetic)
        remaining = StringIO()
        # The expansion placeholders and omitted comments change lexer offsets.
        # Each discontinuity maps a normalized offset back to this original scope.
        offsets, origins = [0], [start]

        def resume_source():
            pos = remaining.tell()
            if offsets[-1] == pos:
                origins[-1] = self.index
            else:
                offsets.append(pos)
                origins.append(self.index)

        substitution_offsets: list[int] = []
        continuations: set[int] = set()
        arithmetic_starts: set[int] = set()
        heredocs: list[_Heredoc] = []
        balance = int(parenthesized)
        arithmetic_depth = 0
        double_quoted = False
        word_start = True
        while self.index < len(self.text):
            charge()
            char = self.text[self.index]
            opening = None
            if char in "$<>" and (not double_quoted or char == "$"):
                opening = _SHELL_SUBSTITUTION.match(self.text, self.index)
            if char == "\\":
                escaped = self.text[self.index : self.index + 2]
                if len(escaped) == 1:
                    raise ValueError("Unclosed shell escape")
                self.index += 2
                if escaped != "\\\n":
                    remaining.write(escaped)
                    word_start = False
                else:
                    continuations.add(remaining.tell())
                    resume_source()
                continue
            if char == '"':
                double_quoted = not double_quoted
            elif not double_quoted and (char == "'" or self.text.startswith("$'", self.index)):
                if char == "$" and self.dialect == "sh":
                    raise ValueError("Cannot verify ANSI quoting in an unspecified /bin/sh")
                remaining.write(self._verbatim_quote(ansi=char == "$"))
                word_start = False
                continue
            elif not double_quoted and char == "#" and word_start and not (arithmetic or arithmetic_depth):
                comment_start = self.index
                end = self.text.find("\n", self.index)
                self.index = len(self.text) if end < 0 else end
                charge(self.index - comment_start)
                resume_source()
                continue
            elif char == "`" or opening is not None:
                if opening is not None and char in "<>" and self.dialect == "sh":
                    raise ValueError("Cannot verify process substitution in an unspecified /bin/sh")
                substitution_offsets.append(remaining.tell())
                remaining.write(f"$__substitution_{len(parsed.substitutions)}__")
                parsed.substitutions.append(self._substitution(depth + 1, opening))
                resume_source()
                word_start = False
                continue
            elif not double_quoted:
                # A shift inside (( ... )) is not the start of a here-document.
                if char == "(":
                    if arithmetic_depth:
                        arithmetic_depth += 1
                    elif self._arithmetic_open(self.index):
                        arithmetic_starts.add(remaining.tell())
                        arithmetic_depth = 1
                elif char == ")" and arithmetic_depth:
                    arithmetic_depth -= 1
                if char == "<" and (match := _SHELL_HEREDOC.match(self.text, self.index)):
                    operator = match[0].replace("\\\n", "")
                    self.index = match.end()
                    if operator == "<<<" or arithmetic or arithmetic_depth:
                        remaining.write(operator)
                    else:
                        header, heredoc = self._heredoc_header(operator, remaining.tell())
                        remaining.write(header)
                        heredocs.append(heredoc)
                        resume_source()
                    word_start = True
                    continue
                if char == "\n" and heredocs:
                    remaining.write(char)
                    self.index += 1
                    self._heredoc_bodies(heredocs, parsed, depth, substitution_offsets)
                    heredocs.clear()
                    resume_source()
                    word_start = True
                    continue
                if parenthesized:
                    if char == "(":
                        balance += 1
                    elif char == ")":
                        balance -= 1
                        if balance == 0:
                            break
            remaining.write(char)
            self.index += 1
            word_start = not double_quoted and (char.isspace() or char in _SHELL_OPERATORS)

        if double_quoted or balance:
            raise ValueError("Unclosed shell quote or substitution")
        # A here-document with no terminating line consumes the rest of the text.
        parsed.heredocs.extend("" for _ in heredocs)
        parsed.documents.extend(HereDocument(h.delimiter, h.quoted, h.strip_tabs, "") for h in heredocs)
        charge(self.index - start)
        parsed.source = self.text[start : self.index]
        if not arithmetic:

            def original(pos: int) -> int:
                index = bisect_right(offsets, pos) - 1
                return origins[index] - start + pos - offsets[index]

            parsed.commands, parsed.background = _shell_commands(
                remaining.getvalue(), substitution_offsets, continuations, arithmetic_starts, parsed, original
            )
            doc_index = 0
            for cmd in parsed.commands:
                count = sum(r.operator in {"<<", "<<-"} for r in cmd.redirections)
                if count:
                    cmd.documents = tuple(parsed.documents[doc_index : doc_index + count])
                    doc_index += count
            if doc_index != len(parsed.documents):
                raise ValueError("Cannot associate here-document with its command")
        return parsed

    def _verbatim_quote(self, *, ansi: bool) -> str:
        start = self.index
        self.index += 2 if ansi else 1
        while self.index < len(self.text):
            charge()
            char = self.text[self.index]
            self.index += 1
            if char == "'":
                return self.text[start : self.index]
            if ansi and char == "\\":
                self.index += 1
        raise ValueError("Unclosed shell quote")

    def _substitution(self, depth: int, opening: re.Match[str] | None) -> ShellText:
        if opening is None:
            self.index += 1
            start = self.index
            while self.index < len(self.text) and self.text[self.index] != "`":
                charge()
                self.index += 2 if self.text[self.index] == "\\" else 1
            if self.index >= len(self.text):
                raise ValueError("Unclosed shell backtick")
            body = self.text[start : self.index].replace("\\`", "`")
            parsed = _ShellScanner(body, self.dialect).scan(depth)
        else:
            start = self.index = opening.end()
            arithmetic = opening[0][0] == "$" and self._arithmetic_open(start - 1)
            parsed = self.scan(depth - int(arithmetic), parenthesized=True, arithmetic=arithmetic)
            body = self.text[start : self.index]
        charge(len(body))
        if any(cmd.syntax == "data" and "case" in cmd.raw_words for cmd in parsed.commands):
            raise ValueError("Cannot match the closing parenthesis of a shell case substitution")
        self.index += 1
        return parsed

    def _heredoc_header(self, operator: str, offset: int) -> tuple[str, _Heredoc]:
        while self.index < len(self.text):
            charge()
            if self.text.startswith("\\\n", self.index):
                self.index += 2
            elif self.text[self.index] in " \t\r":
                self.index += 1
            else:
                break
        match = _SHELL_LEXEME.match(self.text, self.index)
        if not match or match.lastgroup != "word" or match[0].startswith("#"):
            raise ValueError("Missing shell heredoc delimiter")
        raw = match[0]
        delimiter = _shell_word(raw)
        if not delimiter:
            raise ValueError("Empty shell heredoc delimiter")
        self.index = match.end()
        quoted = any(mark in raw.replace("\\\n", "") for mark in ("'", '"', "\\"))
        return operator + raw, _Heredoc(delimiter, quoted, operator == "<<-", offset)

    def _heredoc_bodies(
        self, heredocs: list[_Heredoc], parsed: ShellText, depth: int, substitution_offsets: list[int]
    ) -> None:
        for heredoc in heredocs:
            start = self.index
            while self.index < len(self.text):
                charge()
                line_start = self.index
                end = self.text.find("\n", line_start)
                line_end = len(self.text) if end < 0 else end
                charge(line_end - line_start)
                line = self.text[line_start:line_end]
                self.index = len(self.text) if end < 0 else end + 1
                if (line.lstrip("\t") if heredoc.strip_tabs else line) == heredoc.delimiter:
                    body = self.text[start:line_start]
                    break
            else:
                body = self.text[start:]
            if not heredoc.quoted:
                for nested in _ShellScanner(body, self.dialect)._heredoc_substitutions(depth + 1):
                    substitution_offsets.append(heredoc.offset)
                    parsed.substitutions.append(nested)
            parsed.heredocs.append(body)
            parsed.documents.append(HereDocument(heredoc.delimiter, heredoc.quoted, heredoc.strip_tabs, body))

    def _heredoc_substitutions(self, depth: int) -> Iterator[ShellText]:
        while self.index < len(self.text):
            charge()
            char = self.text[self.index]
            if char == "`":
                yield self._substitution(depth, None)
            elif char == "$" and (opening := _SHELL_SUBSTITUTION.match(self.text, self.index)):
                yield self._substitution(depth, opening)
            else:
                self.index += 2 if char == "\\" else 1


@dataclass
class GitInvocation:
    params: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)
    config: list[tuple[str, str | None]] = field(default_factory=list)
    unseen_exec_path: bool = False


def _required_git_value(remaining: Iterator[str]) -> str:
    value = next(remaining, None)
    if value is None:
        raise ValueError("Missing Git option value")
    return value


def _git_config_entry(raw: str, *, from_env: bool = False) -> tuple[str, str | None]:
    key, equals, value = raw.partition("=")
    if from_env:
        return key, None
    return key, value if equals else "true"


def _parse_git(params: list[str]) -> GitInvocation:
    parsed = GitInvocation()
    remaining = iter(params)
    for option in remaining:
        charge()
        if not option.startswith("-"):
            parsed.params = [option, *remaining]
            return parsed
        if option in _GIT_SWITCHES:
            continue
        name, equals, value = option.partition("=")
        if option in _GIT_INFO_OPTIONS or (name == "--list-cmds" and equals):
            return parsed
        if name == "--exec-path" and equals:
            parsed.unseen_exec_path = True
            continue
        if name not in _GIT_VALUE_OPTIONS and option not in _GIT_SEPARATE_OPTIONS:
            raise ValueError("Unsupported Git global option")
        if not equals:
            value = _required_git_value(remaining)
        if name in {"-C", "--work-tree"}:
            parsed.directories.append(value)
        elif name in {"-c", "--config-env"}:
            parsed.config.append(_git_config_entry(value, from_env=name == "--config-env"))
    return parsed


@dataclass
class Invocation:
    words: list[str] = field(default_factory=list)
    assignments: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)
    git: GitInvocation | None = None
    wrappers: list[str] = field(default_factory=list)
    dialect: Dialect = "bash"

    @property
    def program(self) -> str:
        if not self.words:
            return ""
        if self.dialect in {"cmd", "powershell"}:
            return self.words[0].replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")
        return self.words[0].rsplit("/", 1)[-1]


def _wrapper_options(wrapper: str, remaining: deque[str], invocation: Invocation) -> bool:
    """Consume wrapper options and indicate whether it invokes its operand."""
    if wrapper == "arch":
        while remaining and remaining[0].startswith("-"):
            charge()
            option = remaining.popleft()
            charge(len(option))
            if option in _ARCH_VALUES and remaining:
                value = remaining.popleft()
                if option == "-e" and _ASSIGNMENT.match(value):
                    invocation.assignments.append(value)
            elif option not in _ARCH_FLAGS:
                raise ValueError("Unsupported arch option")
        return True

    options = _SHELL_WRAPPERS[wrapper]
    while remaining and remaining[0].startswith("-"):
        charge()
        option = remaining[0]
        charge(len(option))
        if option == "-" and wrapper != "env":
            break
        remaining.popleft()
        if option == "--":
            break
        if option == "-":
            continue  # env treats a lone dash like -i.
        if wrapper == "nice" and _NICE_ADJUSTMENT.fullmatch(option):
            continue

        if option.startswith("--"):
            name, equals, value = option[2:].partition("=")
            if not equals and options.info_flags and name in {"help", "version"}:
                return False
            if name in options.long_values:
                if not equals:
                    if not remaining:
                        raise ValueError("Missing shell wrapper option value")
                    value = remaining.popleft()
            elif name not in options.long_optional and (equals or name not in options.long_flags):
                raise ValueError("Unsupported shell wrapper option")
            value_option = name
        else:
            query = False
            value_option = ""
            value = ""
            for index, flag in enumerate(option[1:], 2):
                if flag in options.flags:
                    query |= wrapper == "command" and flag in "vV"
                elif flag in options.values or flag in options.optional:
                    value = option[index:]
                    if not value and flag in options.values:
                        if not remaining:
                            raise ValueError("Missing shell wrapper option value")
                        value = remaining.popleft()
                    value_option = flag
                    break
                else:
                    raise ValueError("Unsupported shell wrapper option")
            if query:
                return False
        if wrapper == "env":
            if value_option in {"S", "split-string"}:
                if invocation.dialect in {"cmd", "powershell"}:
                    raise ValueError("Cannot verify env split-string dispatch in a Windows shell")
                charge(len(value))
                remaining.extendleft(reversed(split_argument_words(value)))
            elif value_option in {"C", "chdir"}:
                invocation.directories.append(value)
    return True


def unwrap_command(words: list[str]) -> Invocation:
    """Find the executable and assignments after grammar and wrapper prefixes."""
    charge(len(words))
    remaining = deque(words)
    invocation = Invocation()
    while remaining:
        charge()
        prefix = remaining[0]
        if _ASSIGNMENT.match(prefix):
            invocation.assignments.append(remaining.popleft())
        elif prefix in _SHELL_PREFIXES:
            remaining.popleft()
        elif prefix == "function":
            remaining.popleft()
            if remaining:
                remaining.popleft()
        elif prefix in _SHELL_HEADERS:
            break
        elif prefix == "coproc":
            raise ValueError("Unsupported shell coprocess")
        else:
            wrapper = prefix.rsplit("/", 1)[-1]
            if wrapper not in _SHELL_WRAPPERS and wrapper != "arch":
                invocation.words = list(remaining)
                if wrapper == "git":
                    invocation.git = _parse_git(invocation.words[1:])
                return invocation
            invocation.wrappers.append(remaining.popleft())
            if not _wrapper_options(wrapper, remaining, invocation):
                break
            if wrapper == "env":
                while remaining and "=" in remaining[0] and not remaining[0].startswith(("=", "-")):
                    charge(len(remaining[0]) + 1)
                    invocation.assignments.append(remaining.popleft())
            elif wrapper == "timeout" and remaining:
                remaining.popleft()
    return invocation


def _shell_command_option(option: str) -> bool:
    return option.startswith("-") and not option.startswith("--") and "c" in option[1:]


def _posix_inline_index(params: list[str]) -> tuple[bool, int]:
    inline = False
    index = 0
    while index < len(params):
        charge()
        option = params[index]
        if option in {"-", "--"}:
            return inline, index + 1
        if not option.startswith(("-", "+")):
            break
        if option in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
            index += 2
        else:
            inline |= _shell_command_option(option)
            index += 1
    return inline, index


def inline_posix_command(params: list[str]) -> tuple[bool, str | None]:
    inline, index = _posix_inline_index(params)
    return inline, params[index] if inline and index < len(params) else None


def _transport_expands(raw: str, dialect: Dialect) -> bool:
    """Can the outer shell change a string before handing it to an interpreter?"""
    charge(len(raw))
    if dialect == "cmd":
        return re.search(r"%[^%\r\n]+%|![^!\r\n]+!|%[0-9~*%]", raw) is not None
    ps = dialect == "powershell"
    escape = chr(96) if ps else chr(92)
    quote = ""
    index = 0
    while index < len(raw):
        char = raw[index]
        if quote == "ansi":
            if char == chr(92):
                index += 2
                continue
            if char == "'":
                quote = ""
        elif char == escape and quote != "'":
            index += 2
            continue
        elif char == quote:
            if ps and raw.startswith(char * 2, index):
                index += 2
                continue
            quote = ""
        elif not quote and char in {"'", '"'}:
            quote = char
        elif not ps and not quote and raw.startswith("$'", index):
            quote = "ansi"
            index += 2
            continue
        elif quote != "'" and (char == "$" and index + 1 < len(raw) or not ps and char == chr(96)):
            return True
        index += 1
    return False


def find_starting_paths(params: list[str]) -> list[str]:
    charge(2 * len(params))
    start = next((i for i, word in enumerate(params) if not word.startswith("-")), len(params))
    return list(takewhile(lambda word: not word.startswith("-") and word not in {"!", "("}, params[start:])) or ["."]


def find_actions(params: Iterable[str]) -> Iterator[list[str] | None]:
    words = iter(params)
    for word in words:
        charge()
        if word in _FIND_ACTIONS:
            operands = []
            for part in words:
                charge()
                if part in {";", "+"}:
                    break
                operands.append(part)
            yield operands
        elif word == "-delete":
            yield None


class _NativeScanner:
    """CMD and PowerShell have different quoting, escaping and comment rules from Bash."""

    def __init__(self, text: str, dialect: Dialect):
        self.text = text
        self.dialect: Dialect = dialect
        self.ps = dialect == "powershell"
        self.index = 0

    def _expansion(self, tree: ShellText, depth: int) -> str:
        self.index += 2
        child = self.scan(depth + 1, closing=True)
        tree.substitutions.append(child)
        return f"$__substitution_{len(tree.substitutions) - 1}__"

    def _here_string(self, tree: ShellText, depth: int, quote: str) -> str:
        text = self.text
        self.index += 2
        if not text.startswith(("\n", "\r\n"), self.index):
            raise ValueError("PowerShell here-string header requires a newline")
        self.index = text.index("\n", self.index) + 1
        out = StringIO()
        while self.index < len(text):
            charge()
            i = self.index
            if text[i - 1] == "\n" and text.startswith(quote + "@", i):
                self.index += 2
                return out.getvalue()
            if quote == '"' and text.startswith("$(", i):
                out.write(self._expansion(tree, depth))
            elif quote == '"' and text[i] == chr(96) and i + 1 < len(text):
                out.write(text[i + 1])
                self.index += 2
            else:
                out.write(text[i])
                self.index += 1
        raise ValueError("Unclosed PowerShell here-string")

    def scan(self, depth: int, *, closing: bool = False) -> ShellText:
        check_depth(depth)
        text = self.text
        base = self.index
        tree = ShellText(dialect=self.dialect)
        words: list[str] = []
        spelling: list[str] = []
        redirects: list[Redirection] = []
        ops: list[str] = []
        children: list[int] = []
        string = StringIO()
        quote = ""
        pending = descriptor = ""
        start = -1
        first = -1
        last_word_end = -1
        groups: list[str] = []

        def word() -> None:
            nonlocal start, string, pending, descriptor, last_word_end
            if start < 0:
                return
            value = string.getvalue()
            if pending:
                redirects.append(Redirection(pending, value, descriptor, text[start:self.index]))
                pending = descriptor = ""
                last_word_end = -1
            else:
                words.append(value)
                spelling.append(text[start : self.index])
                last_word_end = self.index
            start, string = -1, StringIO()

        def finish() -> None:
            nonlocal words, spelling, redirects, children, ops, first, last_word_end
            word()
            if pending:
                raise ValueError("Native shell redirection has no target")
            if words or redirects:
                cmd = ShellCommand(
                    words,
                    redirects,
                    tuple(children),
                    operators_before=tuple(ops),
                    raw_words=tuple(spelling),
                    start=first - base,
                    end=self.index - base,
                )
                if cmd.piped and tree.commands:
                    tree.commands[-1].next_pipe_stage = cmd
                tree.commands.append(cmd)
                words, spelling, redirects, children, ops = [], [], [], [], []
                first = last_word_end = -1

        while self.index < len(text):
            charge()
            i = self.index
            c = text[i]
            if not quote:
                if self.ps and text.startswith("<#", i):
                    word()
                    self.index += 2
                    nesting = 1
                    while nesting and self.index < len(text):
                        charge()
                        token = text[self.index : self.index + 2]
                        if token in {"<#", "#>"}:
                            nesting += 1 if token == "<#" else -1
                            self.index += 2
                        else:
                            self.index += 1
                    if nesting:
                        raise ValueError("Unclosed PowerShell block comment")
                    continue
                if self.ps and start < 0 and text.startswith("--%", i):
                    raise ValueError("Cannot verify PowerShell stop-parsing input")
                if self.ps and c == "#" and start < 0:
                    end = text.find("\n", i)
                    self.index = end if end >= 0 else len(text)
                    charge(self.index - i)
                    continue
                if c == ")" and closing and not groups:
                    finish()
                    tree.source = text[base:i]
                    self.index += 1
                    return tree
                if c in " \t\r":
                    word()
                    self.index += 1
                    continue
                if c in "<>":
                    word()
                    if pending:
                        raise ValueError("Native shell redirection has no target")
                    if first < 0:
                        first = i
                    if last_word_end == i and spelling[-1].isascii() and spelling[-1].isdecimal():
                        descriptor = words.pop()
                        spelling.pop()
                    self.index += 1
                    if text.startswith(c, self.index) or text.startswith("&", self.index):
                        self.index += 1
                    pending = text[i : self.index]
                    continue
                if c in "&|()\n" or self.ps and c in ";{}":
                    finish()
                    if c == "(" or self.ps and c == "{":
                        groups.append(")" if c == "(" else "}")
                    elif c == ")" or self.ps and c == "}":
                        if not groups or groups.pop() != c:
                            raise ValueError("Unmatched native shell closing delimiter")
                    self.index += 1
                    if c in "&|" and text.startswith(c, self.index):
                        self.index += 1
                    ops.append(text[i : self.index])
                    continue

            if start < 0:
                start = i
            if first < 0:
                first = i
            if self.ps and not quote and text.startswith(("@'", '@"'), i):
                prev = len(tree.substitutions)
                string.write(self._here_string(tree, depth, text[i + 1]))
                children.extend(range(prev, len(tree.substitutions)))
            elif self.ps and quote != "'" and text.startswith("$(", i):
                children.append(len(tree.substitutions))
                string.write(self._expansion(tree, depth))
            elif c == (chr(96) if self.ps else "^") and (quote != "'" if self.ps else not quote):
                if i + 1 >= len(text):
                    raise ValueError("Unclosed native shell escape")
                self.index += 2
                if text[i + 1] == "\r" and text.startswith("\n", self.index):
                    self.index += 1
                elif text[i + 1] != "\n":
                    string.write(text[i + 1])
            elif c == quote:
                self.index += 1
                if self.ps and text.startswith(c, self.index):
                    string.write(c)
                    self.index += 1
                else:
                    quote = ""
            elif not quote and (c == '"' or self.ps and c == "'"):
                quote = c
                self.index += 1
            else:
                string.write(c)
                self.index += 1
        if quote or closing or groups:
            raise ValueError("Unclosed native shell quote or expression")
        finish()
        tree.source = text[base : self.index]
        return tree


def parse_shell(text: str, dialect: Dialect = "bash", *, depth: int = 0) -> ShellText:
    """Return a fresh syntax tree. A caller's budget covers every nested parser."""
    with parser_budget(text):
        if dialect in {"bash", "wsl", "sh"}:
            return _ShellScanner(text, dialect).scan(depth)
        if dialect in {"cmd", "powershell"}:
            return _NativeScanner(text, dialect).scan(depth)
        raise ValueError(f"Unsupported shell dialect: {dialect}")


_DYNAMIC_WORD = re.compile(r"\$(?=[{(a-zA-Z0-9_@*#?$!\-])|[`*?\[\]{}]")


_GIT_COMMAND_VALUE_OPTIONS = {
    "rebase": ("--exec",),
    "difftool": ("--extcmd",),
    "clone": ("--upload-pack", "--config", "--template"),
    "fetch": ("--upload-pack",),
    "pull": ("--upload-pack",),
    "ls-remote": ("--upload-pack",),
    "push": ("--receive-pack", "--exec"),
    "send-pack": ("--receive-pack", "--exec"),
    "archive": ("--exec",),
}


_GIT_COMMAND_SHORT_VALUES = {
    "rebase": {"x": "--exec"},
    "difftool": {"x": "--extcmd"},
    "clone": {"u": "--upload-pack", "c": "--config"},
}


_GIT_FILE_CONFIG = re.compile(r"core\.hookspath|include\.path|includeif\..+\.path|init\.templatedir")


_GIT_ALIAS_CONFIG = re.compile(r"alias\.(?:([^.]+)|(.+)\.command)")


_GIT_SUBMODULE_UPDATE = re.compile(r"submodule\..+\.update")


_GIT_COMMAND_CONFIG = re.compile(
    r"core\.(?:pager|sshcommand|fsmonitor|editor|askpass)|sequence\.editor"
    r"|diff\.(?:external|.+\.(?:textconv|command))|filter\..+\.(?:clean|smudge|process)|merge\..+\.driver"
    r"|credential(?:\..+)?\.helper|gpg(?:\..+)?\.program|pager\..+"
    r"|core\.(?:gitproxy|alternaterefscommand)|gpg\.ssh\.defaultkeycommand|interactive\.difffilter"
    r"|(?:difftool|mergetool|browser|man)\..+\.(?:cmd|path)|guitool\..+\.cmd|hook\..+\.command"
    r"|trailer\..+\.(?:cmd|command)|remote\..+\.(?:uploadpack|receivepack)"
    r"|sendemail\.(?:tocmd|cccmd|headercmd)|gc\.recentobjectshook"
)


_GIT_CONFIG_KEY = re.compile(r"GIT_CONFIG_KEY_([0-9]+)")


_GIT_CONFIG_FILES = frozenset({"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG"})


_NODE_PRELOAD_OPTIONS = frozenset({"-r", "--require", "--import", "--loader", "--experimental-loader"})


_CODE_ENV = frozenset(
    {
        "BASH_ENV",
        "ZDOTDIR",
        "LD_PRELOAD",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "PERL5OPT",
        "PERL5LIB",
        "RUBYOPT",
        "RUBYLIB",
        "GIT_EXEC_PATH",
        "GIT_TEMPLATE_DIR",
        "GIT_CONFIG_PARAMETERS",
    }
)


_SHELL_ENV = frozenset(
    {
        "GIT_SSH_COMMAND",
        "GIT_SSH",
        "GIT_EXTERNAL_DIFF",
        "GIT_EDITOR",
        "GIT_SEQUENCE_EDITOR",
        "GIT_PAGER",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "GIT_PROXY_COMMAND",
    }
)


_ASSIGNMENT_BUILTINS = frozenset({"export", "declare", "typeset", "local", "readonly"})


def _node_preloads(params: Iterable[str]) -> bool:
    return any(option.partition("=")[0] in _NODE_PRELOAD_OPTIONS for option in params)


def _dynamic_word(word: str) -> bool:
    charge(len(word))
    return word not in {"[", "[["} and _DYNAMIC_WORD.search(word) is not None


def _git_option_values(subcommand: str, remaining: Iterator[str]) -> Iterator[tuple[str, str]]:
    long_options = _GIT_COMMAND_VALUE_OPTIONS.get(subcommand, ())
    short_options = _GIT_COMMAND_SHORT_VALUES.get(subcommand, {})
    for option in remaining:
        charge(len(option) + 1)
        if option == "--":
            break
        if option.startswith("--"):
            name, equals, value = option.partition("=")
            if subcommand == "filter-branch" and (name.endswith("-filter") or name == "--setup"):
                yield name, value if equals else next(remaining, "")
            elif len(name) > 2:
                matched = next((candidate for candidate in long_options if candidate.startswith(name)), None)
                if matched is not None:
                    yield matched, value if equals else _required_git_value(remaining)
        elif option.startswith("-"):
            for index, flag in enumerate(option[1:], 2):
                if flag in short_options:
                    yield short_options[flag], option[index:] or _required_git_value(remaining)
                    break


_NestedExecution = str | list[str] | None


def _git_config_executions(key: str, value: str | None, params: list[str]) -> Iterator[_NestedExecution]:
    charge(len(key) + len(value or ""))
    key = key.lower()
    if _GIT_FILE_CONFIG.fullmatch(key):
        if value != "/dev/null":
            yield None
    elif alias := _GIT_ALIAS_CONFIG.fullmatch(key):
        if value is None:
            yield None
        elif value.startswith("!"):
            yield value[1:]
        else:
            words = split_argument_words(value)
            if params and (alias[1] or alias[2]) == params[0]:
                words.extend(params[1:])
            yield ["git", *words]
    elif _GIT_SUBMODULE_UPDATE.fullmatch(key):
        if value is None:
            yield None
        elif value.startswith("!"):
            yield value[1:]
    elif _GIT_COMMAND_CONFIG.fullmatch(key):
        yield value.removeprefix("!") if value is not None else None


def _git_executions(git: GitInvocation) -> Iterator[_NestedExecution]:
    charge(len(git.params) + len(git.config))
    for key, value in git.config:
        if _dynamic_word(key):
            yield None
        elif git.params:
            yield from _git_config_executions(key, value, git.params)
    if not git.params:
        return
    if git.unseen_exec_path or any(word.startswith("ext::") for word in git.params[1:]):
        yield None
    subcommand, *arguments = git.params
    remaining = iter(arguments)
    if subcommand == "bisect":
        if next(remaining, "") == "run":
            yield list(remaining)
    elif subcommand == "submodule":
        if "foreach" in remaining:
            command = next((word for word in remaining if word not in {"--recursive", "-q", "--quiet"}), "")
            yield " ".join([command, *remaining])
    else:
        for option, value in _git_option_values(subcommand, remaining):
            if option == "--config":
                key, setting = _git_config_entry(value)
                yield from _git_config_executions(key, setting, git.params)
            elif option == "--template":
                if value:
                    yield None
            else:
                yield value


def _assignment_executions(assignments: list[str], git_params: list[str]) -> Iterator[_NestedExecution]:
    charge(sum(len(word) + 1 for word in assignments))
    fields = [assignment.partition("=") for assignment in assignments]
    values = {name: value for name, _, value in fields}
    for name, _, value in fields:
        if name.startswith("BASH_FUNC_") or (name in _CODE_ENV and value):
            yield None
        elif name in _GIT_CONFIG_FILES and value not in {"", "/dev/null"}:
            yield None
        elif name in _SHELL_ENV:
            yield value
        elif name == "NODE_OPTIONS" and _node_preloads(split_argument_words(value)):
            yield None
        elif slot := _GIT_CONFIG_KEY.fullmatch(name):
            if _dynamic_word(value):
                yield None
            else:
                yield from _git_config_executions(value, values.get(f"GIT_CONFIG_VALUE_{slot[1]}"), git_params)


def _nested_executions(invocation: Invocation) -> Iterator[_NestedExecution]:
    assignments = invocation.assignments
    if invocation.program in _ASSIGNMENT_BUILTINS:
        assignments = [*assignments, *(word for word in invocation.words[1:] if _ASSIGNMENT.match(word))]
    git = invocation.git
    yield from _assignment_executions(assignments, git.params if git is not None else [])
    if git is not None:
        yield from _git_executions(git)


def command_invocation(command: ShellCommand, dialect: Dialect) -> Invocation:
    if command.syntax == "data":
        return Invocation()
    if dialect in {"cmd", "powershell"}:
        invocation = Invocation(command.words, dialect=dialect)
        if invocation.program in _NATIVE_SHELL_WRAPPERS:
            started = unwrap_command([invocation.program, *command.words[1:]])
            started.dialect = dialect
            return started
        if invocation.program == "git":
            invocation.git = _parse_git(invocation.words[1:])
        return invocation
    return unwrap_command(command.words)


def _nested_shell(command: ShellCommand, dialect: Dialect, invocation: Invocation) -> tuple[Dialect, str] | None:
    # Dispatch on the target interpreter even when it differs from the outer grammar.
    if not command.words or command.syntax == "data":
        return None
    native = dialect in {"cmd", "powershell"}
    words = invocation.words
    if not words:
        return None
    program = words[0].replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")
    args = words[1:]

    # Native quoting and paths do not give us a POSIX argument vector. Recognize
    # standalone queries without treating the wrapped program as verified.
    wrapper = program.lstrip("@") if dialect == "cmd" else program
    if native and args and wrapper in {"env", "command"}:
        if args in (["--help"], ["--version"]):
            return None
        remaining = deque(args)
        dispatch = _wrapper_options(wrapper, remaining, Invocation(dialect=dialect))
        if wrapper == "command" and not dispatch:  # -v and -V query names.
            return None
        if wrapper == "env":
            while remaining and _ASSIGNMENT.match(remaining[0]):
                charge(len(remaining.popleft()))
        if remaining:
            raise ValueError("Cannot verify a Windows shell wrapper. Invoke the program directly.")

    def static_tail(first: int, count: int) -> None:
        for index in range(first, first + count):
            raw_index = len(command.raw_words) - len(args) + index
            raw = command.raw_words[raw_index] if 0 <= raw_index < len(command.raw_words) else args[index]
            if _transport_expands(raw, dialect):
                raise ValueError("Cannot verify a dynamically constructed inline shell input")

    if program in {"bash", "sh", "dash", "ksh", "zsh"}:
        inline, index = _posix_inline_index(args)
        if inline:
            if index >= len(args):
                raise ValueError("Missing inline shell input")
            static_tail(index, 1)
            return ("sh" if program in {"sh", "dash"} else "bash"), args[index]
    if program == "eval" and not native:
        static_tail(0, len(args))
        return dialect, " ".join(args)
    if program in {"cmd", "powershell", "pwsh"}:
        for index, option in enumerate(args):
            charge()
            flag = option.casefold()
            if program != "cmd" and flag in {"-file", "-f"}:
                return None  # All following switches belong to the named script.
            if program == "cmd" and flag.startswith(("/c", "/k")) and len(flag) > 2:
                raise ValueError("Cannot verify an attached CMD command string")
            if program != "cmd" and (flag.startswith(("-enc", "-ec")) or flag in {"-e", "-en"}):
                raise ValueError("Cannot inspect encoded PowerShell input")
            if (program == "cmd" and flag in {"/c", "/k"}) or (
                program != "cmd" and len(flag) >= 2 and "-command".startswith(flag)
            ):
                tail = args[index + 1 :]
                if not tail:
                    raise ValueError("Missing inline shell input")
                # Quoting inside a single transported argument belongs to the
                # inner interpreter. Preserve operand spelling for a native tail.
                count = len(tail)
                static_tail(index + 1, count)
                script = tail[0] if count == 1 else " ".join(command.raw_words[-count:] if native else tail)
                return ("cmd" if program == "cmd" else "powershell"), script
    return None


def inspect_shell(text: str, dialect: Dialect = "bash", *, depth: int = 0) -> ShellText:
    """Check structural completeness, including explicitly nested interpreters."""

    def visit(scope: ShellText, level: int) -> None:
        for child in scope.substitutions:
            visit(child, level + int(not child.arithmetic))
        for command in scope.commands:
            charge(1 + len(command.words))
            invocation = command_invocation(command, scope.dialect)
            if command.documents and invocation.program in {"bash", "sh", "dash", "zsh", "ksh"}:
                if not invocation.words[1:] or invocation.words[1:] == ["-s"]:
                    kind: Dialect = "sh" if invocation.program in {"sh", "dash"} else "bash"
                    command.inline = inspect_shell(command.documents[-1].body, kind, depth=level + 1)
            for nested_operand in _nested_executions(invocation):
                if isinstance(nested_operand, str):
                    command.nested_programs.append(inspect_shell(nested_operand, scope.dialect, depth=level + 1))
                elif nested_operand:
                    check_depth(level + 1)
                    child = ShellText(commands=[ShellCommand(nested_operand, [])], dialect=scope.dialect)
                    visit(child, level + 1)
                    command.nested_programs.append(child)
            if invocation.program == "find" or invocation.words and invocation.words[0].startswith("-"):
                for operands in find_actions(invocation.words):
                    if operands:
                        check_depth(level + 1)
                        child = ShellText(commands=[ShellCommand(operands, [])], dialect=scope.dialect)
                        visit(child, level + 1)
                        command.nested_programs.append(child)
            if invocation.program in {"bash", "sh", "dash", "zsh", "ksh"}:
                for redirection in command.redirections:
                    if redirection.operator == "<<<" and redirection.descriptor in {"", "0"}:
                        command.nested_programs.append(
                            inspect_shell(redirection.target, scope.dialect, depth=level + 1)
                        )
            if nested := _nested_shell(command, scope.dialect, invocation):
                kind, source = nested
                command.inline = inspect_shell(source, kind, depth=level + 1)

    with parser_budget(text):
        tree = parse_shell(text, dialect, depth=depth)
        visit(tree, depth)
        return tree


def substitution_depth(text: str, dialect: Dialect = "bash") -> int:
    with parser_budget(text) as budget:
        inspect_shell(text, dialect)
        return budget.deepest
