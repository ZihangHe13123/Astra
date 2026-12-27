"""Terminal rendering — markdown → ANSI, tool cards, stream renderer, status bar"""

import re
from typing import Literal


_CODE_MARKERS = re.compile(r"`+|~{3,}")
_FENCE_END = re.compile(r"[ \t]*(?:\r?\n|\Z)")
_Marker = tuple[str, Literal["inline", "opening", "fence"]]


def _isolate_code(
    text: str, marker: _Marker | None = None, prefix: str = "", *, final: bool = True,
) -> tuple[str, list[str], _Marker | None]:
    """Keep code literal while allowing emphasis on either side of an inline span."""
    pieces: list[str] = []
    protected: list[str] = []

    def append(part: str) -> None:
        if not part:
            return
        if marker:
            pieces.append("\0")
            protected.append(f"\033[36m{part}\033[0m")
        else:
            pieces.append(part)
            # A literal NUL in prose occupies its own slot too.
            protected.extend(["\0"] * part.count("\0"))

    start = 0
    for match in _CODE_MARKERS.finditer(text):
        run = match.group()
        pos = match.start()
        # Four characters distinguish the line margin (up to three spaces)
        # even when an earlier piece of this line has already been emitted.
        lead = (prefix + text[max(0, pos - 4):pos])[-4:].rsplit("\n", 1)[-1]
        margin = len(lead) <= 3 and not lead.strip(" ")
        if marker:
            delimiter, kind = marker
            if kind == "opening" and "\n" in text[start:pos]:
                marker = (delimiter, "fence")
                kind = "fence"
            if kind == "fence":
                if not margin or not run.startswith(delimiter) or not _FENCE_END.match(text, match.end()):
                    continue
            elif run != delimiter:
                continue
        elif run.startswith("~") and not margin:
            continue
        append(text[start:pos])
        if marker:
            marker = None
        elif margin and len(run) >= 3:
            # Backticks can still close an inline span on this very line.
            # Wait for the line break even when the opener spans chunks.
            marker = (run, "opening" if run[0] == "`" else "fence")
        else:
            marker = (run, "inline")
        start = match.end()
    if marker and marker[1] == "opening" and "\n" in text[start:]:
        marker = (marker[0], "fence")
    if final and marker and marker[1] == "inline" and start:
        # An unmatched inline backtick may be the character being described.
        start -= len(marker[0])
    append(text[start:])
    return "".join(pieces), protected, marker


# A delimiter in a name, URL, or path component is literal. Require an
# actual prose boundary, including when the preceding chunk ended mid-word.
_UNDERSCORE_EMPHASIS = re.compile(
    r"""(?<=[\s(\[{"'“‘（【，、；：])_(?!\s)([^_\n]+)(?<!\s)_(?![\w/\\]|\.\w)"""
)


def _styled(text: str, protected: list[str], prefix: str = "") -> str:
    text = re.sub(r'\*\*([^*]+)\*\*', r'\033[1m\1\033[0m', text)
    text = re.sub(r'(?<!\*)\*(?!\s)([^*\n]+)(?<!\s)\*(?!\*)', r'\033[3m\1\033[0m', text)
    text = _UNDERSCORE_EMPHASIS.sub(r'\033[3m\1\033[0m', (prefix[-1:] or " ") + text)[1:]
    literals = iter(protected)
    return re.sub("\0", lambda _: next(literals), text)


def render_text(text: str) -> str:
    prose, code, _ = _isolate_code(text)
    return _styled(prose, code)


def render_reasoning(text: str) -> str:
    """渲染思维链内容——灰色斜体，带 ▸ 前缀（用于非流式场景）"""
    lines = text.split("\n")
    rendered = []
    for line in lines:
        if line.strip():
            rendered.append(f"  \033[90m▸ {line}\033[0m")
        else:
            rendered.append("")
    return "\n".join(rendered)


class ReasoningRenderer:
    """流式思维链渲染器——只在完整行上加 ▸ 前缀，避免逐字碎片问题"""

    def __init__(self):
        self._buffer = ""

    def feed(self, chunk: str) -> str:
        self._buffer += chunk
        output = []

        while "\n" in self._buffer:
            idx = self._buffer.index("\n")
            line = self._buffer[:idx]
            self._buffer = self._buffer[idx + 1:]
            if line.strip():
                output.append(f"  \033[90m▸ {line}\033[0m")
            else:
                output.append("")

        return "\n".join(output) + ("\n" if output else "")

    def flush(self) -> str:
        if not self._buffer:
            return ""
        line = self._buffer.rstrip()
        self._buffer = ""
        if line:
            return f"  \033[90m▸ {line}\033[0m"
        return ""


def render_tool_block(name: str, code: str = "", output: str = "", error: str = "",
                      duration_ms: int = 0) -> str:
    width = 58

    # Status icon + duration
    if error:
        status = "\033[31m✗ FAILED\033[0m"
    elif output or code:
        status = "\033[32m✓ OK\033[0m"
    else:
        status = "\033[90m—\033[0m"

    duration_str = f" \033[90m{duration_ms}ms\033[0m" if duration_ms else ""
    header = f" {status} \033[1m{name}\033[0m{duration_str}"
    lines = [f"  \033[90m╭{'─' * width}╮\033[0m"]
    lines.append(f"  \033[90m│\033[0m {header:<{width + len(header) - len(strip_ansi(header))}} \033[90m│\033[0m")

    if code:
        lines.append(f"  \033[90m├─ code {'─' * max(0, width - 5)}┤\033[0m")
        for line in code.strip().split("\n"):
            lines.append(f"  \033[90m│\033[0m \033[36m{line[:width]:<{width}}\033[0m")

    sections = ([(output, False)] if output else []) + ([(error, True)] if error else [])
    for i, (content, is_error) in enumerate(sections):
        label = "stderr" if is_error else "output"
        lines.append(f"  \033[90m├─ {label} {'─' * max(0, width - len(label) - 1)}┤\033[0m")
        for line in content.strip().split("\n"):
            display = line[:width]
            if is_error:
                lines.append(f"  \033[90m│\033[0m \033[31m{display:<{width}}\033[0m")
            else:
                lines.append(f"  \033[90m│\033[0m {display:<{width}}")

    lines.append(f"  \033[90m╰{'─' * width}╯\033[0m")
    return "\n".join(lines)


def strip_ansi(text: str) -> str:
    return re.sub(r'\033\[[0-9;]*m', '', text)


class StreamRenderer:
    """Preserve literal code across chunks, including a split delimiter or a long code block."""

    def __init__(self, max_buffer: int = 240):
        self._buffer = ""
        self._max_buffer = max_buffer
        self._marker: _Marker | None = None
        self._prefix = ""

    def feed(self, chunk: str) -> str:
        self._buffer += chunk
        ready = self._buffer
        # The next chunk may extend a run of backticks or tildes.
        end = ready.rstrip(" \t\r")
        if end.endswith(("`", "~")):
            ready = end.rstrip(end[-1])
        elif ready.endswith("_"):
            # Wait for the character that distinguishes "_word_" from
            # "_word_name". Stream overlong ambiguous runs literally.
            start = ready.rfind("_", 0, len(ready) - 1)
            if start >= 0:
                ready = ready[:start] if len(ready) - start <= self._max_buffer else ready[:-1]
        if not ready:
            return ""
        prose, code, marker = _isolate_code(ready, self._marker, self._prefix, final=False)
        incomplete = marker is not None and end[len(ready):] != marker[0]
        split_bold = prose.endswith("*") and not prose.endswith("**")
        unclosed_bold = prose.count("**") % 2
        if len(self._buffer) < self._max_buffer and (incomplete or split_bold or unclosed_bold):
            return ""
        if marker is None and (split_bold or unclosed_bold):
            # A long code span can consume the buffer just as the next
            # emphasis begins. Release the code but retain that suffix.
            tail = prose[prose.rfind("**"):] if unclosed_bold else "*"
            if "\0" not in tail and len(tail) < self._max_buffer and ready.endswith(tail):
                ready = ready[:-len(tail)]
                prose, code, marker = _isolate_code(ready, self._marker, self._prefix, final=False)
        self._buffer = self._buffer[len(ready):]
        rendered = _styled(prose, code, self._prefix)
        self._prefix = (self._prefix + ready)[-4:]
        self._marker = marker
        return rendered

    def flush(self) -> str:
        prose, code, _ = _isolate_code(self._buffer, self._marker, self._prefix)
        rendered = _styled(prose, code, self._prefix)
        self._buffer = self._prefix = ""
        self._marker = None
        return rendered


# ── Status Bar ────────────────────────────────────────────────────

def render_status_bar(
    status: str,        # "ready" | "thinking"
    model: str,
    context_used: int = 0,       # 当前 prompt token 估计值
    context_limit: int = 100_000, # 上下文窗口 token 上限
    context_used_pct: float = 0,  # 当前上下文占用百分比
    session_tokens: int = 0,      # 会话累计总 token
) -> str:
    """渲染底部状态栏，显示模型、上下文用量和会话总 token。

    输出形如：
      ═══ ● ready ═══ model ═══ ctx 18.5K/128K 14% ═══ Σ 117.1K ═══
    """
    status_display = f"\033[32m● {status}\033[0m" if status == "ready" else f"\033[33m◐ {status}\033[0m"

    used_str = _fmt_token(context_used)
    limit_str = _fmt_token(context_limit)
    session_str = _fmt_token(session_tokens)

    if context_used_pct > 85:
        pct_color = "\033[31m"   # red
    elif context_used_pct > 60:
        pct_color = "\033[33m"   # yellow
    else:
        pct_color = "\033[32m"   # green

    pct_str = f"{pct_color}{context_used_pct:.0f}%\033[0m" if context_used_pct > 0 else "-"

    bar = (
        f"  \033[90m═══ {status_display} \033[90m═══"
        f" \033[36m{model}\033[0m"
        f" \033[90m═══\033[0m"
        f" ctx {used_str}\033[90m/{limit_str}\033[0m {pct_str}"
        f" \033[90m═══ Σ {session_str}\033[0m"
        f" \033[90m═══\033[0m"
    )
    return bar


def _fmt_token(n: int) -> str:
    """格式化 token 数：1,234 或 12.3K 或 1.2M"""
    if n < 10_000:
        return f"{n:,}"
    elif n < 1_000_000:
        return f"{n / 1000:.1f}K"
    else:
        return f"{n / 1_000_000:.1f}M"
