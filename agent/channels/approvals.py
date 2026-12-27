"""Collect a tool decision from the person whose chat requested it.

WeChat presents one numbered card at a time to each sender. The reply window
starts when iLink accepts the card or when delivery finally fails. The desktop
can answer during that window and while the card is queued.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent.runtime.tools.consequence import (
    DRAFT_TEXT_FIELDS, LABELS, complete_approval_draft, draft_approval_choices, needs_exact_arguments,
    whole_exact_arguments,
)
from agent.channels.approval_display import visible_approval_text
from agent.channels.base import ChannelMessage
from agent.runtime.approval_inbox import ApprovalError

logger = logging.getLogger(__name__)

APPROVAL_SECONDS = 300.0
_CLEANUP_SECONDS = 5.0
_chat_presentations: set[asyncio.Task[None]] = set()
_APPROVE = frozenset({"同意", "批准", "允许", "执行", "可以", "好", "好的", "行", "发送", "发", "yes", "y", "ok", "approve",
                      "/approve", "send"})
_TASK = frozenset({"本任务", "这次任务", "本次任务", "这件事都行", "任务内都行", "task"})
_SESSION = frozenset({"本会话", "都同意", "全部同意", "这个对话都行", "会话内都行", "session"})
_ALWAYS = frozenset({"以后都允许", "以后都行", "总是允许", "always"})
_DENY = frozenset({"拒绝", "不同意", "不行", "不要", "不", "别", "取消", "丢弃", "不发", "no", "n", "deny", "/deny", "discard"})
# Credentials hidden from the request the person reads; the rest of the command stays readable.
_QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_PYTHON_STRING = r"(?:\"\"\"[\s\S]*?(?:\"\"\"|\Z)|'''[\s\S]*?(?:'''|\Z)|" + _QUOTED + ")"
_ARG_VALUE = rf"""(?:{_QUOTED}|[^\s"';&|]+)"""
# Keep an already-redacted known key prefix readable on existing WeChat cards.
_ENV_VALUE = rf"(?![^\s;&|]*…(?=[\s;&|]|$)){_ARG_VALUE}"
# Python's \b counts Chinese characters as word characters, so a key written right after Chinese text
# (密钥sk-…) had no boundary; known key prefixes, bearer/basic, export and os.environ start after anything but an
# ASCII letter, digit or _.
_KEY_START = r"(?<![A-Za-z0-9_])"
# An sk- key whose first five characters hold - or _ (sk-ant-api03-, sk-proj-, sk-None-, sk-or-v1-) needs at
# least 32 characters after sk- and an uppercase letter or digit among the first 64, so lowercase hyphenated
# names stay readable.
_SK_LABELLED = r"sk-(?=[A-Za-z0-9_-]{32})(?=[A-Za-z0-9_-]{0,63}?[A-Z0-9])[A-Za-z0-9_-]{5}"
_HIDE = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
                               re.DOTALL), "[私钥]"),
    ("authorization", re.compile(r"(?i)" + _KEY_START + r"(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 …"),
    ("key_prefix", re.compile(_KEY_START + r"(sk-[A-Za-z0-9]{5}|" + _SK_LABELLED
                              + r"|ghp_|gho_|github_pat_|xox[abprs]-|AKIA)[A-Za-z0-9_-]{8,}"), r"\1…"),
    ("url_credentials", re.compile(r"(://[^/\s:@]+:)[^@\s/]+@"), r"\1…@"),
    ("python_env", re.compile(rf"""({_KEY_START}os\.environ\s*\[\s*{_QUOTED}\s*\]\s*=\s*)"""
                              rf"[rubfRUBF]*{_PYTHON_STRING}"), r"\1…"),
    # The name before = is a whole run of word characters holding a keyword. Checking the run once keeps this linear;
    # \w*(?:token|…)\w* rescanned the rest of a long run at every keyword in it.
    ("python_literal", re.compile(rf"(?i)(\b(?=\w*?(?:token|secret|key|password))\w+\s*(?::\s*str\s*)?=\s*)"
                                  rf"[rubf]*{_PYTHON_STRING}"), r"\1…"),
    ("cli_flag", re.compile(rf"(?i)(?<![A-Za-z0-9_-])(--(?:password|token|api-key)(?:[ \t]+|=)){_ARG_VALUE}"),
     r"\1…"),
    # A name starts where its run of name characters starts; without that, every later position of a long run
    # was tried again and the time grew with the square of the run's length.
    ("credential_assignment", re.compile(
        rf"""(?i)(?<![A-Za-z0-9_-])([A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password|passwd|pwd)["']?\s*[:=]\s*)"""
        rf"{_ARG_VALUE}"),
     r"\1…"),
    ("shell_export", re.compile(rf"({_KEY_START}export[ \t]+[A-Za-z_]\w*[ \t]*=[ \t]*){_ENV_VALUE}"), r"\1…"),
    ("shell_assignment", re.compile(rf"(?m)((?:^|[;&|])[ \t]*[A-Za-z_]\w*=){_ENV_VALUE}(?=[ \t]+[^ \t\r\n#])"),
     r"\1…"),
    ("dotenv", re.compile(rf"(?m)^([ \t]*[A-Za-z_]\w*[ \t]*=[ \t]*){_ENV_VALUE}(?=[ \t]*(?:#[^\r\n]*)?$)"),
     r"\1…"),
)
_TARGET_CHARS = 300
_DRAFT_CHARS = 800
_DRAFT_LABELS = {"to": "发给", "cc": "抄送", "bcc": "密送", "destination": "目标位置", "subject": "主题", "via": "通过"}
_CHAT_PROMPT_BYTES = 2_000  # Conservative budget for one unsplit plain-text message.
_DESKTOP_DRAFT = "无法在当前聊天中完整展示这份草稿。请在桌面端核对，或回复“丢弃”取消。"
_CREDENTIAL_WARNING = "此操作可能向外发送凭证，请核对接收方。"


# Approval summaries may quote a shell, a Windows command or ordinary prose.
# Work on spans so surrounding quoting, line breaks and non-credential text survive.
_CURL_NAME = re.compile(r"\bcurl(?:\.exe)?\b", re.I | re.ASCII)
# Only switches without their own argument can precede u/U in one word.
_CURL_FLAGS = r"(?<!\S)(?:--(?:proxy-user|user)(?:=|(?=\s|$))|-[012346aBfgGiIjJklLMnNOpqRsSvVZ#]*[uU])"
_CURL_OPTION = re.compile(_CURL_FLAGS)
_CURL_CONFIG_FLAG = re.compile(r"(?<!\S)(?:-K|--config(?:=|(?=\s|$)))")
_CURL_STDIN_ARG = r"(?<!\S)(?:-K[ \t]*|--config(?:[ \t]+|=))-(?=[\s<]|$)"
_CURL_CONFIG_FIELD = r"[ \t]*(?:--)?(?:proxy-)?user(?:[ \t]*[=:][ \t]*|[ \t]+)(?=\S)"
_CURL_CONFIG_USER = re.compile("^" + _CURL_CONFIG_FIELD, re.I | re.M)
_CURL_CONFIG_OPTIONS = re.compile(
    rf"(?P<entry>^(?i:{_CURL_CONFIG_FIELD}))|(?P<stdin>{_CURL_STDIN_ARG})"
    rf"""|(?P<literal>(?<!\S)["'](?=(?i:{_CURL_CONFIG_FIELD})))|{_CURL_FLAGS}""",
    re.M,
)
_CURL_STDIN = re.compile(_CURL_STDIN_ARG)
_CURL_CONFIG_URL = re.compile(r"""^[ \t]*url[ \t]*=[ \t]*["']?[a-z][a-z0-9+.-]*://""", re.I | re.M)
_CURL_HERE_STRING = re.compile(r"[ \t]*<<<[ \t]*")
_CURL_HERE_DOC = re.compile(r"""[ \t]*<<(-?)[ \t]*(["']?)([A-Za-z_][A-Za-z0-9_]*)\2[ \t]*\r?\n""")
_CURL_SPACE = re.compile(r"(?:\s|\\\r?\n)*")
_CURL_BARE = re.compile(r"""(?:\\[ \t]|[^\s"'$;&|)\x60]|\$(?![({]|IFS))+""")
_CURL_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)
_CURL_UNCLOSED_BOUNDARY = re.compile(r"[\r\n]|[ \t]+(?=[a-z][a-z0-9+.-]*://)", re.I)
_CURL_DOUBLE_QUOTE_OR_ESCAPE = re.compile(r'["\\]')
_CURL_QUOTE_LIMIT = 200


def _curl_quote(text: str, start: int, *, config: bool) -> str:
    ch = text[start : start + 1]
    if ch in {"'", '"'}:
        return ch
    return r'\"' if config and text.startswith(r'\"', start) else ""


def _closing_curl_quote(text: str, start: int, end: int, quote: str) -> int:
    if quote != '"':
        return text.find(quote, start, end)
    while match := _CURL_DOUBLE_QUOTE_OR_ESCAPE.search(text, start, end):
        if match[0] == '"':
            return match.start()
        start = match.end() + 1
    return -1


def _curl_field(
    text: str, start: int, *, config=False, limit: int | None = _CURL_QUOTE_LIMIT, username=False,
) -> tuple[int, int, int]:
    """Locate the value segment and the next scan position."""
    quote = _curl_quote(text, start, config=config)
    if not quote:
        match = _CURL_BARE.match(text, start)
        end = match.end() if match else start
        return start, end, end
    left = start + len(quote)
    if limit is None:
        end = len(text)
    else:
        end = min(len(text), left + limit)
        if username and (colon := text.find(":", left, end)) >= 0:
            end = min(len(text), colon + 1 + limit)
    closing = _closing_curl_quote(text, left, min(len(text), end + len(quote)), quote)
    if closing >= 0:
        return left, closing, closing + len(quote)
    if limit is None:
        end = min(len(text), left + _CURL_QUOTE_LIMIT)
    # A malformed quote must not consume a later line or an obvious destination.
    if boundary := _CURL_UNCLOSED_BOUNDARY.search(text, left, end):
        end = boundary.start()
    return left, end, end


def _curl_password_spans(text, left, end, following, *, quoted, config):
    spans = [(left, end)] if left < end else []
    remaining = _CURL_QUOTE_LIMIT - (end - left)
    while quoted and following > end and remaining > 0 and _curl_quote(text, following, config=config):
        left, end, following = _curl_field(text, following, config=config, limit=remaining)
        if left < end:
            spans.append((left, end))
            remaining -= end - left
    return spans, following


def _curl_mask_spans(text: str, start: int, *, config=False):
    if text[start : start + 1] in {"-", "<"}:
        return [], start
    left, end, following = _curl_field(text, start, config=config, username=True)
    if _CURL_SCHEME.match(text, left, end):
        return [], following
    colon = text.find(":", left, end)
    quoted = left > start
    if colon >= 0:
        if colon + 1 < end:
            return _curl_password_spans(text, colon + 1, end, following, quoted=quoted, config=config)
        user_end = colon
        password_start = following
        if quoted and (following == end or not _curl_quote(text, following, config=config)):
            return ([(left, user_end)] if left < user_end else []), following
    elif following > end and text.startswith(":", following):
        # The username and password can have separate quotes.
        user_end = end
        password_start = following + 1
    else:
        return [], following
    pw_left, pw_end, following = _curl_field(text, password_start, config=config)
    if pw_left < pw_end or following > pw_end:
        spans, following = _curl_password_spans(
            text, pw_left, pw_end, following, quoted=pw_left > password_start, config=config
        )
        if spans:
            return spans, following
    return ([(left, user_end)] if left < user_end else []), following


def _inline_curl_config(text: str, start: int) -> tuple[int, int, int] | None:
    """Locate literal stdin config in the supplied text."""
    if marker := _CURL_HERE_STRING.match(text, start):
        return _curl_field(text, marker.end(), limit=None)
    marker = _CURL_HERE_DOC.match(text, start)
    if marker is None:
        return None
    pos = marker.end()
    while pos < len(text):
        end = text.find("\n", pos)
        if end == -1:
            end = len(text)
        line = text[pos:end].removesuffix("\r")
        if (line.lstrip("\t") if marker[1] else line) == marker[3]:
            return marker.end(), pos, end
        pos = end + 1
    return marker.end(), len(text), len(text)


def _config_masks(config: str, offset: int):
    for line in config.splitlines(keepends=True):
        if entry := _CURL_CONFIG_USER.match(line):
            spans, _ = _curl_mask_spans(line, entry.end(), config=True)
            if spans:
                yield [(offset + left, offset + right) for left, right in spans]
        offset += len(line)


def _hide_curl_users(text: str) -> tuple[str, int]:
    if _CURL_NAME.search(text) is None:
        return text, 0
    config = _CURL_CONFIG_FLAG.search(text) is not None
    options = _CURL_CONFIG_OPTIONS if config else _CURL_OPTION
    chunks, copied, hits = [], 0, 0
    pos = 0
    while option := options.search(text, pos):
        pos = option.end()
        kind = option.lastgroup
        if kind in {"stdin", "literal"}:
            payload = (
                _inline_curl_config(text, pos) if kind == "stdin" else _curl_field(text, pos - 1, limit=None)
            )
            if payload is None:
                continue
            begin, end, pos = payload
            masks = _config_masks(text[begin:end], begin)
        elif kind == "entry":
            newline = text.find("\n", pos)
            end = newline if newline >= 0 else len(text)
            spans, following = _curl_mask_spans(text[pos:end], 0, config=True)
            masks = ([(pos + left, pos + right) for left, right in spans],)
            pos += following
        else:
            space = _CURL_SPACE.match(text, pos)
            assert space is not None
            spans, pos = _curl_mask_spans(text, space.end())
            masks = (spans,)
        for spans in masks:
            if spans:
                hits += 1
                for left, right in spans:
                    chunks.extend((text[copied:left], "…"))
                    copied = right
    return "".join([*chunks, text[copied:]]) if hits else text, hits


def _curl_destination_lines(text: str) -> set[int]:
    """Identify URL assignments in literal stdin config or next to a supplied user entry."""
    starts: set[int] = set()
    if "://" not in text:
        return starts
    for entry in _CURL_CONFIG_USER.finditer(text):
        if entry.start():
            previous = text.rfind("\n", 0, entry.start() - 1) + 1
            if _CURL_CONFIG_URL.match(text, previous):
                starts.add(previous)
        newline = text.find("\n", entry.end())
        if newline >= 0 and _CURL_CONFIG_URL.match(text, newline + 1):
            starts.add(newline + 1)
    pos = 0
    while option := _CURL_STDIN.search(text, pos):
        pos = option.end()
        payload = _inline_curl_config(text, pos)
        if payload is not None:
            begin, end, pos = payload
            starts.update(begin + match.start() for match in _CURL_CONFIG_URL.finditer(text[begin:end]))
    return starts


def _mask_assignment_values(text, pattern, replacement):
    if _CURL_NAME.search(text) is None or _CURL_CONFIG_FLAG.search(text) is None:
        return pattern.subn(replacement, text)
    destinations = _curl_destination_lines(text)
    kept = 0

    def mask(match):
        nonlocal kept
        field = match[0]
        entry = _CURL_CONFIG_USER.match(field)
        if entry:
            spans, _ = _curl_mask_spans(field, entry.end(), config=True)
            if spans and field[spans[0][0]] == "…":
                kept += 1
                return field
        if match.start() in destinations:
            kept += 1
            return field
        return match.expand(replacement)

    masked, matches = pattern.subn(mask, text)
    return masked, matches - kept


def hide_credentials(text: str, *, counts: dict[str, int] | None = None, language: str = "") -> str:
    text, hits = _hide_curl_users(text)
    if counts is not None and hits:
        counts["curl_user"] = counts.get("curl_user", 0) + hits
    for category, pattern, replacement in _HIDE:
        if language == "python" and category in {"shell_assignment", "shell_export", "dotenv"}:
            continue
        if category in {"shell_assignment", "dotenv"}:
            text, matched = _mask_assignment_values(text, pattern, replacement)
        else:
            text, matched = pattern.subn(replacement, text)
        if counts is not None and matched:
            counts[category] = counts.get(category, 0) + matched
    return text


def _display(value: object) -> str:
    return visible_approval_text(hide_credentials(str(value))).strip()


@dataclass
class ChatApprovalOutcome:
    """The inbox terminal state, also available after the channel releases the waiting turn."""

    state: str = ""
    resolving: bool = False
    human_reply_pending: bool = False
    # The host releases the next WeChat presentation after the pending request
    # has finished its persistence/cancellation path, even if voting closed earlier.
    finished: asyncio.Future[None] | None = None
    # An independent worker has no foreground task end to dismiss its local approval card.
    worker_card: bool = False

    @property
    def unanswered(self) -> bool:
        return self.state in {"timed_out", "cancelled", "orphaned"}


@dataclass(eq=False)
class ChatApproval:
    """Identity of one registration, even if two calls came from the same message."""

    message: ChannelMessage
    resolve: Callable[[str], object]
    delivered: bool = False
    closed: bool = False
    ending: bool = False

    resolve_delivery: Callable[[str, str], object] | None = None
    reject_late: Callable[[str, str], None] | None = None
    outcome: ChatApprovalOutcome = field(default_factory=ChatApprovalOutcome)
    code: str = ""
    withdrawn: Callable[[], bool] | None = None
    on_delivery: Callable[[], None] | None = None

    @property
    def can_present(self) -> bool:
        return not (self.closed or self.outcome.resolving or self.outcome.state
                    or (self.withdrawn and self.withdrawn()))

    def mark_delivered(self) -> None:
        if not self.delivered:
            self.delivered = True
            if self.on_delivery is not None:
                self.on_delivery()

    def __call__(self, choice: str, delivery_id: str = "") -> object:
        if self.closed:
            if self.reject_late:
                self.reject_late(choice, delivery_id)
            return False
        accepted = self.resolve_delivery(choice, delivery_id) if self.resolve_delivery else self.resolve(choice)
        if accepted is not False:
            self.outcome.human_reply_pending = True
            self.closed = True
        return accepted


class ChatApprover(Protocol):
    async def ask_approval(self, message: ChannelMessage, prompt: str, answer: ChatApproval) -> bool | None: ...

    async def end_approval(self, owner: ChatApproval, notice: str = "") -> None: ...


def approval_reply(text: str) -> str | None:
    """The decision a chat message gives, if it is nothing but an approval word."""
    word = text.strip().strip("。.!！~～ ").lower()
    for words, decision in ((_APPROVE, "once"), (_TASK, "task"), (_SESSION, "session"), (_ALWAYS, "always"),
                            (_DENY, "deny")):
        if word in words:
            return decision
    return None


def approval_prompt(request: Mapping[str, Any], timeout: float, *, reply_code: str = "") -> str:
    """What the person reads: the action, its target with credentials hidden, and how to answer."""
    return _chat_offer(request, timeout, private=True, limit=_CHAT_PROMPT_BYTES, reply_code=reply_code)[0]


def _mcp_lines(request: Mapping[str, Any]) -> list[str] | None:
    """A chat may only accept a consequential call after displaying the original values."""
    if needs_exact_arguments(request) and "once" not in draft_approval_choices(request):
        return None
    if not whole_exact_arguments(request):
        return ["有参数没有完整显示"]
    items = request["exact_arguments"]
    draft = request.get("draft")
    text = draft.get("text") if isinstance(draft, Mapping) else None
    lines = []
    if isinstance(text, str) and text:
        if any(_display(line) != line for line in text.split("\n")):
            return None
        lines.extend(["正文：", text])
    lines.append(f"全部参数（{len(items)} 项）")
    for item in items:
        name, value = item["name"], item["value"]
        if _display(name) != name or _display(value) != value:
            return None
        if text and json.loads(value) == text:
            value = f"见上方正文（{len(text)} 字）"
        lines.append(f"{name} = {value}")
    return lines


def _chat_offer(request: Mapping[str, Any], timeout: float, *, private: bool, limit: int,
                reply_code: str = "") -> tuple[str, bool]:
    footer = f"\n卡号 #{reply_code}" if reply_code else ""
    warning = _CREDENTIAL_WARNING if request.get("credential_outbound") is True else ""
    desktop_draft = _DESKTOP_DRAFT + ("\n" + warning if warning else "") + footer
    mcp = request.get("kind") == "mcp_side_effect"
    exact = needs_exact_arguments(request)
    if exact:
        desktop_draft = "请在桌面端核对，或回复“拒绝”。" + footer
    draft = None if mcp else request.get("draft")
    if not mcp and "draft" in request:
        if (not private or request.get("risk") == "secret" or not isinstance(draft, Mapping)
                or not complete_approval_draft(draft)):
            return desktop_draft, False
        for key in DRAFT_TEXT_FIELDS:
            if key not in draft:
                continue
            text = draft[key]
            if (len(text) > (_DRAFT_CHARS if key == "text" else 500) or hide_credentials(text) != text
                    or any(not c.isprintable() and not (c == "\n" and key == "text") for c in text)):
                return desktop_draft, False
            parts = text.split("\n") if key == "text" else [text]
            if any(visible_approval_text(part) != part for part in parts):
                return desktop_draft, False
    title = _display(request.get("approval_title") or request.get("operation") or f"使用工具 {request.get('tool_name') or ''}")
    target_value = request.get("target") or ""
    arguments = request.get("arguments")
    if (not target_value and request.get("tool_name") in ("execute_shell", "bash") and isinstance(arguments, Mapping)
            and isinstance(arguments.get("command"), str) and arguments["command"]):
        target_value = arguments["command"]
    target = _display(target_value)
    if exact and (not private or target != str(target_value) or len(target) > _TARGET_CHARS):
        return desktop_draft, False
    if len(target) > _TARGET_CHARS:
        half = _TARGET_CHARS // 2
        target = f"{target[:half]}〔预览省略 {len(target) - 2 * half} 字〕{target[-half:]}"
    reason = _display(request.get("agent_reason") or request.get("reason") or "")
    lines = [f"需要你批准：{title}"]
    memory_card = str(request.get("kind") or "").startswith("memory_")
    if memory_card:
        summary = _display(request.get("approval_summary") or "")
        if summary:
            lines.append("对象：" + (summary[:200] + "…" if len(summary) > 200 else summary))
        if scope := _display(request.get("scope") or ""):
            lines.append(f"范围：{scope}")
    category = str(request.get("consequential") or "")
    if category:
        lines.append(f"{LABELS.get(category, '高影响')}类操作：每次都会单独问你，之前给过的授权不覆盖它。")
    if draft is not None:
        fields = [f"{label}：{draft[key]}" for key, label in _DRAFT_LABELS.items() if key in draft]
        lines.append(f"要发出去的内容（{len(fields)} 项发送信息，随后是正文）：")
        lines.extend(fields)
        lines.append(draft["text"])
    if request.get("action_label"):
        lines.append(f"将点击：{_display(request['action_label'])}")
    if target:
        lines.append(target)
    if mcp:
        details = _mcp_lines(request) if private else None
        if exact and not details:
            return desktop_draft, False
        lines.extend(details or ["有参数没有完整显示"])
    if reason:
        lines.append(f"原因：{reason}")
    minutes = max(1, round(timeout / 60))
    raw_choices = request.get("choices")
    choices = [str(choice) for choice in raw_choices] if isinstance(raw_choices, (list, tuple)) and raw_choices \
        else ["once", "deny"]
    if draft is not None or exact:
        if "once" not in choices:
            return desktop_draft, False
        choices = ["once", "deny"]
    session_reply = "“本会话”这个对话里都允许"
    if request.get("kind") == "computer_foreground_takeover":
        arguments = request.get("arguments")
        if isinstance(arguments, Mapping) and arguments.get("present_result") is True:
            lines.append("仅限本次操作：成功后将结果窗口保留在前台。")
        elif "session" in choices:
            session_reply = "“本会话”仅限本对话借用同一窗口执行普通操作，最多 2 分钟"
            lines.append("每批操作结束时，若你未切换焦点，会尝试切回之前的应用。")
    replies = [reply for choice, reply in (
        ("once", "“发送”发出" if draft is not None else "“同意”执行一次"),
        ("task", "“本任务”这件事里都允许"),
        ("session", session_reply),
        ("always", "“以后都允许”以后不再问"),
        ("deny", "“丢弃”不发" if draft is not None else "“拒绝”取消"),
    ) if choice in choices]
    ending = f"\n回复{'，'.join(replies)}；{minutes} 分钟内没回复就不执行。" + footer
    if warning:
        ending = "\n" + warning + ending
    if request.get("kind") == "native_network":
        facts = request.get("guard_summary") or request.get("approval_summary")
        boundary = request.get("approval_boundary")
        if private and isinstance(facts, str) and facts.strip() and isinstance(boundary, str) and boundary.strip():
            summary = "\n".join(_display(line) for line in facts.split("\n"))
            prompt = "\n".join([title, summary, _display(boundary)]) + ending
            if len(prompt) <= limit and len(prompt.encode("utf-8")) <= _CHAT_PROMPT_BYTES:
                return prompt, True
        return "请到桌面核对完整的联网请求，或回复“拒绝”。" + footer, False
    if "guard_summary" in request:
        guard = request["guard_summary"]
        if isinstance(guard, str) and guard.strip():
            facts = "\n".join(_display(line) for line in guard.split("\n"))
            prompt = f"需要你批准：{title}\n{facts}" + ending
            compact = facts + ("\n" + warning if warning else "") + f"\n{minutes} 分钟内回复“同意”或“拒绝”。" + footer
            for offer in (prompt, compact):
                if len(offer) <= limit and len(offer.encode("utf-8")) <= _CHAT_PROMPT_BYTES:
                    return offer, True
        return "当前聊天无法完整显示安全摘要。请到桌面核对，或回复“拒绝”。" + footer, False
    body = "\n".join(lines)
    prompt = body + ending
    if len(prompt) > limit or len(prompt.encode("utf-8")) > _CHAT_PROMPT_BYTES:
        if draft is not None or exact:
            return desktop_draft, False
        # Keep the warning, voting instructions and card number together after escaping.
        marker = "〔预览已截断，完整内容见桌面〕"
        if len(marker + ending) >= limit:
            compact_choices = {"once": "同意", "task": "本任务", "session": "本会话", "always": "以后都允许", "deny": "拒绝"}
            if request.get("kind") == "computer_foreground_takeover":
                compact_choices["session"] = "本会话（同窗口2分钟）"
            labels = "、".join(label for key, label in compact_choices.items() if key in choices)
            ending = ("\n" + warning if warning else "") + f"\n{minutes} 分钟内回复：{labels}" + footer
        ending = marker + ending
        body = body[:max(0, limit - len(ending))]
        budget = max(0, _CHAT_PROMPT_BYTES - len(ending.encode("utf-8")))
        prompt = body.encode("utf-8")[:budget].decode("utf-8", errors="ignore") + ending
    return prompt, True


async def await_chat_approval(
    approver: ChatApprover | None,
    message: ChannelMessage | None,
    request: Mapping[str, Any],
    decision: asyncio.Future,
    resolve: Callable[[str], object],
    *,
    timeout: float = APPROVAL_SECONDS,
    deadline: float | None = None,
    on_deadline: Callable[[float], None] | None = None,
    expire: Callable[[], bool] | None = None,
    outcome: ChatApprovalOutcome | None = None,
    resolve_delivery: Callable[[str, str], object] | None = None,
    reject_late: Callable[[str, str], None] | None = None,
) -> str:
    """Wait for a human decision, with a distinct host-only deadline outcome."""
    loop = asyncio.get_running_loop()
    wait_for_send = deadline is None and (
        on_deadline is not None or (message is not None and message.channel == "weixin"))
    if deadline is None and not wait_for_send:
        deadline = loop.time() + timeout
    reply_deadline: asyncio.Future[float] = loop.create_future()
    caller = asyncio.current_task()

    def withdrawn() -> bool:
        return decision.done() or (caller is not None and caller.cancelling() > 0)

    def start_reply_clock() -> None:
        if deadline is None and not reply_deadline.done() and not decision.done():
            cutoff = loop.time() + timeout
            if on_deadline is not None:
                on_deadline(cutoff)
            reply_deadline.set_result(cutoff)

    notice = ""
    finished = asyncio.Event()
    sending = True
    presentation = None
    owner = None
    if approver is not None and message is not None and not decision.done():
        network = request.get("kind") == "native_network"
        requires_disclosure = "draft" in request or "guard_summary" in request or network or needs_exact_arguments(request)
        can_send = False

        def answer(choice: str, delivery_id: str = "") -> object:
            offered = choice == "once" or (network and "guard_summary" not in request
                       and choice in {"task", "session"} and choice in request.get("choices", ()))
            if decision.done() or (requires_disclosure and choice != "deny"
                                   and not (offered and registration.delivered and can_send)):
                return False
            if resolve_delivery is not None and delivery_id:
                return resolve_delivery(choice, delivery_id)
            return resolve(choice)

        registration = owner = ChatApproval(message, answer, resolve_delivery=answer, reject_late=reject_late,
                                           outcome=outcome or ChatApprovalOutcome(finished=loop.create_future()),
                                           withdrawn=withdrawn, on_delivery=start_reply_clock)

        async def present() -> None:
            nonlocal sending, can_send
            try:
                try:
                    allocate_code = getattr(approver, "allocate_approval_code", None)
                    if allocate_code is not None:
                        registration.code = allocate_code(message)
                    reply_code = registration.code
                    private = not message.is_group and bool(message.sender_id) and message.sender_id == message.conversation_id
                    prompt, can_send = _chat_offer(request, timeout, private=private,
                        limit=getattr(approver, "approval_prompt_limit", _CHAT_PROMPT_BYTES), reply_code=reply_code)
                    if await approver.ask_approval(message, prompt, registration) is not False:
                        registration.mark_delivered()
                except Exception:
                    logger.exception("could not ask for approval in the %s chat", message.channel)
                sending = False
                if registration.delivered or not wait_for_send:
                    await finished.wait()
            finally:
                if not registration.delivered and registration.can_present:
                    # The attempt ended without a receipt. Arm desktop expiry before
                    # channel cleanup while keeping this card ineligible for a chat vote.
                    start_reply_clock()
                # If a cancelled send is still unwinding, *it* keeps its slot. A later
                # request must not receive a reply to that late prompt or clear its listener.
                try:
                    async with asyncio.timeout(_CLEANUP_SECONDS):
                        await approver.end_approval(registration, notice)
                except Exception:
                    logger.exception("could not close the approval in the %s chat", message.channel)

        presentation = asyncio.create_task(present())
        _chat_presentations.add(presentation)
        presentation.add_done_callback(_chat_presentations.discard)
    else:
        # No adapter or originating message is available to attempt delivery.
        start_reply_clock()

    def close_presentation() -> None:
        if presentation is not None and owner is not None and not finished.is_set():
            owner.closed = True
            finished.set()
            if sending:
                presentation.cancel()

    try:
        if deadline is None:
            await asyncio.wait({decision, reply_deadline}, return_when=asyncio.FIRST_COMPLETED)
            if reply_deadline.done():
                deadline = reply_deadline.result()
        while deadline is not None and not decision.done() and (remaining := deadline - loop.time()) > 0:
            await asyncio.wait({decision}, timeout=remaining)
        if deadline is not None and not decision.done():
            # Timeout competes for the same decision as chat and desktop. If a
            # reply already won, its receipt may still be waiting on persistence.
            if expire is None:
                decision.set_exception(ApprovalError("approval_timeout"))
            else:
                expire()
            # Stop accepting votes now. The committed result below determines
            # whether the chat actually receives a timeout notice.
            if owner is not None:
                owner.closed = True
                if not owner.delivered and sending:
                    close_presentation()
        choice = await decision
        if owner is not None and outcome is None:
            owner.outcome.state = "denied" if choice == "deny" else "approved"
        return choice
    except ApprovalError as exc:
        if exc.code == "approval_timeout":
            if owner is not None and outcome is None:
                owner.outcome.state = "timed_out"
            if outcome is None or outcome.state == "timed_out":
                notice = f"{max(1, round(timeout / 60))} 分钟没等到回复，这一步没有执行。"
        raise
    except asyncio.CancelledError:
        # Match the desktop wait: a cancelled caller cannot publish a late grant.
        decision.cancel()
        if owner is not None and outcome is None and decision.cancelled():
            owner.outcome.state = "cancelled"
        raise
    finally:
        close_presentation()
        if owner is not None and outcome is None and owner.outcome.finished is not None:
            owner.outcome.finished.set_result(None)
        if presentation is not None:
            await asyncio.wait({presentation}, timeout=min(timeout, _CLEANUP_SECONDS))
