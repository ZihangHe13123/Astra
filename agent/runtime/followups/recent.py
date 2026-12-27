"""What the owner and Astra lately said in the owner's other conversation, as background for this one.

The personal conversation and the owner's private WeChat chat keep separate histories. When the owner
speaks in one, the turn gets an excerpt of the other from the archive. The excerpt is a projection of the
request (RecentChatProjection): never a message, a memory or an authorization. Everything here is read-only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import sqlite3
import time
from pathlib import Path
from typing import NamedTuple

from agent.channels.approvals import hide_credentials
from agent.channels.weixin_marks import FILE_BODY_MARK, FILE_MARK, IMAGE_MARK, QUOTE_MARK, VIDEO_MARK, VOICE_MARK
from agent.cli.memory_consolidation_preferences import load_recent_chat
from agent.runtime.command_workflows import COMMAND_PREFIX, WORKFLOW_MARKER
from agent.runtime.context_index.sqlite_reader import open_readonly, remaining_read_ms
from agent.runtime.goal_verifier import GOAL_ROUND_PREFIX
from agent.runtime.paths import state_dir
from agent.runtime.runtime_context_projection import RecentChat, wrap_recent_chat
from agent.runtime.task_resume import RESUME_PREFIX

from .history import _legacy_delivery, _shorten, archive_path, weixin_chat
from .timing import local_zone, stamp
from .turns import _current

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 24 * 3600
MESSAGES = 20
MESSAGE_CHARS = 300
EXCERPT_CHARS = 6_000
READ_SECONDS = 0.3

# Texts the desktop host sends as the user; the archive has no field that says so.
QUESTION_ANSWER_PREFIX = "The user answered an earlier optional question. "
CONTINUE_SUGGESTION = "继续聊刚才这条建议，先一起看看下一步。"

_RETIRED = RecentChat(0, "")
_OTHER_SIDE = {"personal": "weixin", "weixin": "personal"}
_LABELS = {"personal": "个人对话", "weixin": "微信"}
_WEIXIN_MARKS = ((QUOTE_MARK, "引用"), (FILE_MARK, "文件"), (FILE_BODY_MARK, "文件"), (VIDEO_MARK, "视频"),
                 (IMAGE_MARK, "图片"), (VOICE_MARK, "语音"))
# What the archive holds for a message without words: /image without a prompt, or an image alone.
_NO_WORDS = frozenset({"Describe this image.", "(empty message)"})
_DROPPED_FILE = re.compile(r'"(?:/|~|\\\\|[A-Za-z]:[\\/])(?:[^"\\]|\\.)*"')
# What /retry leaves in place of an image, and what stands for a captured window in the person's words.
_SAVED_IMAGE = re.compile(r"\[(?:Image: .*|Appshot image|Appshot UI context)\]")
_APPSHOT = re.compile(r"\[Appshot #[1-9]\d{0,8}\]")
# A local image named by itself or before the words, as a terminal drop leaves it. Paths may hold spaces.
_IMAGE_END = r"\.(?:png|jpe?g|webp|gif)(?=[A-Za-z]:[\\/]|[^\w.\\/-]|[^\x00-\x7f]|$)"
_BARE_IMAGE = re.compile(r"(?:/|~/|[A-Za-z]:[\\/])[^\"'\r\n]*?" + _IMAGE_END, re.IGNORECASE)
_QUOTED_IMAGE = re.compile(r"""(["'])(?:/|~/|[A-Za-z]:[\\/])[^\r\n]*?\.(?:png|jpe?g|webp|gif)\1(?=\s|$)""", re.IGNORECASE)
# /image with an image over the size limit is kept whole, followed by these lines (agent/cli/images.py).
_IMAGE_COMMAND = re.compile(r"\A/image\s+", re.IGNORECASE)
_OVERSIZE_NOTE = re.compile(r"\[第 \d+ 张图片超过 [\d,]+ 字节，未上传。\]")
_COMMAND_IMAGE = re.compile(r"[^\r\n]*?" + _IMAGE_END, re.IGNORECASE)
_PROJECTION_MARK = re.compile(r"\[(?=\s*(?:END\s+)?(?:SYSTEM-SUPPLIED|SESSION\s+PLAN))", re.IGNORECASE)


class _Entry(NamedTuple):
    id: int
    at: float
    role: str
    words: str
    came_with: tuple[str, ...] = ()
    unprompted: bool = False


def other_side(place: str) -> str:
    """The conversation whose recent chat the one at ``place`` is given, or "" for none."""
    return _OTHER_SIDE.get(place, "")


def _session_ids(db: sqlite3.Connection, place: str, chat: str) -> list[str]:
    if place == "personal":
        return [row["id"] for row in db.execute("SELECT id FROM sessions WHERE source_session_key='personal'")]
    # /new continues the chat under a longer name. Other people on the same account are always "_chat_v1".
    return [row["id"] for row in db.execute(
        "SELECT id,source_session_key AS name FROM sessions WHERE source_session_key LIKE 'channel_weixin_private_%'")
        if (row["name"] == chat or row["name"].startswith(chat + "_")) and "_chat_v1" not in row["name"]]


def _program_message(row: sqlite3.Row) -> bool:
    """A message the program wrote and the archive holds as the user's."""
    text = row["content"] or ""
    return (text == CONTINUE_SUGGESTION or text.startswith((GOAL_ROUND_PREFIX, RESUME_PREFIX, QUESTION_ANSWER_PREFIX))
            or (text.startswith(COMMAND_PREFIX) and f"\n\n{WORKFLOW_MARKER}" in text) or _legacy_delivery(row))


def _weixin_words(text: str) -> tuple[str, list[str]]:
    """The person's own words, and the kinds of what came with them.

    Attachments follow the words, each on its own line. From the first one on nothing is the person's, and
    from a file's text on nothing even says what came: the text can hold any marker.
    """
    words: list[str] = []
    kinds: list[str] = []
    for line in text.split("\n"):
        kind = next((kind for mark, kind in _WEIXIN_MARKS if line.startswith(mark)), "")
        if kind:
            kinds.append(kind)
        elif not kinds:
            words.append(line)
        if line.startswith(FILE_BODY_MARK):
            break
    return "\n".join(words), kinds


def _without_images(text: str) -> str:
    """What follows the image paths at the start of ``text``."""
    while match := _QUOTED_IMAGE.match(text) or _BARE_IMAGE.match(text):
        text = text[match.end():].lstrip()
    return text


def _personal_words(text: str) -> tuple[str, list[str]]:
    """The window appends one quoted path per attachment after the draft, never a file's text.

    Only a path, a placeholder or a note says that something came along. Older messages lost an image's path
    and keep an empty line, which is also how a draft with a final line break looks, so it says nothing.
    """
    if text in _NO_WORDS:
        return "", ["图片"]
    lines = text.rstrip().split("\n")
    if _IMAGE_COMMAND.match(text) and _OVERSIZE_NOTE.fullmatch(lines[-1]):
        while _OVERSIZE_NOTE.fullmatch(lines[-1]):
            lines.pop()
        command = _IMAGE_COMMAND.sub("", "\n".join(lines), count=1)
        # The desktop drops the quotes, so the first path can hold spaces. One that cannot be told from the
        # words takes them along.
        first = _QUOTED_IMAGE.match(command) or _COMMAND_IMAGE.match(command)
        words = _without_images(command[first.end():].lstrip()) if first else ""
        return ("" if words in _NO_WORDS else words), ["图片"]
    kinds: list[str] = []
    while lines:
        line = lines[-1].strip()
        if _DROPPED_FILE.fullmatch(line):
            kind = (mimetypes.guess_type(line[1:-1])[0] or "").partition("/")[0]
            kinds.append({"image": "图片", "video": "视频"}.get(kind, "文件"))
        elif _SAVED_IMAGE.fullmatch(line):
            kinds.append("图片")
        else:
            break
        lines.pop()
    words = "\n".join(lines)
    rest = _without_images(words.strip())
    # Words after a path are a terminal's drop only where the message begins with "/": elsewhere it is prose.
    if rest != words.strip() and (not rest or words.lstrip().startswith("/")):
        words = rest
        kinds.append("图片")
    if _APPSHOT.search(words):
        kinds.append("图片")
        if not _APPSHOT.sub("", words).strip():
            words = ""
    return ("" if words in _NO_WORDS else words), kinds[::-1]


def _entries(db: sqlite3.Connection, place: str, chat: str, now: float, deadline: float) -> list[_Entry]:
    """Everything both sides said in the last 24 hours, oldest first."""
    own_words = _personal_words if place == "personal" else _weixin_words
    # Whether the last row of each session was one the person did not write.
    unprompted: dict[str, bool] = {}
    found = []
    for row in db.execute("""SELECT id,session_id,role,content,timestamp FROM messages
            WHERE session_id IN (SELECT value FROM json_each(?)) AND role IN ('user','assistant','system')
            AND timestamp BETWEEN ? AND ? ORDER BY timestamp,id""",
                          (json.dumps(_session_ids(db, place, chat)), now - WINDOW_SECONDS, now)).fetchall():
        remaining_read_ms(deadline)
        session = row["session_id"]
        if session not in unprompted:
            before = db.execute("""SELECT role,content FROM messages WHERE session_id=? AND id<?
                                AND role IN ('user','assistant','system') ORDER BY id DESC LIMIT 1""",
                                (session, row["id"])).fetchone()
            unprompted[session] = before is not None and _synthetic(before)
        triggered, unprompted[session] = unprompted[session], _synthetic(row)
        if unprompted[session]:
            continue
        kinds: list[str] = []
        words = row["content"] or ""
        if row["role"] == "user":
            words, kinds = own_words(words)
        if words.strip() or kinds:
            found.append(_Entry(row["id"], row["timestamp"], row["role"], words, tuple(dict.fromkeys(kinds)),
                                row["role"] == "assistant" and triggered))
    return found


def _synthetic(row: sqlite3.Row) -> bool:
    return row["role"] == "system" or (row["role"] == "user" and _program_message(row))


def _line(entry: _Entry) -> str:
    who = "主人" if entry.role == "user" else "Lyra（后台触发，不是在回主人）" if entry.unprompted else "Lyra"
    note = f"（带了{'、'.join(entry.came_with)}）" if entry.came_with else ""
    # Masked before it is cut, so a credential on the cut cannot show a part of itself.
    text = _shorten(hide_credentials(entry.words).strip(), MESSAGE_CHARS - len(note)) + note
    # Later lines are indented: none of them can pass for another message.
    text = "\n  ".join(_PROJECTION_MARK.sub("［", text).splitlines())
    return f"- {stamp(entry.at, local_zone())} {who}：{text}"


def _excerpt(entries: list[_Entry], place: str, deadline: float) -> str:
    lines = []
    for entry in entries[-MESSAGES:]:
        remaining_read_ms(deadline)
        lines.append(_line(entry))
    while True:
        left_out = len(entries) - len(lines)
        text = "\n".join([
            f"来自：{_LABELS[place]}，最近 24 小时。",
            *([f"这 24 小时内更早还有 {left_out} 条没附上，需要时用 session_search 查。"] if left_out else []),
            *lines])
        if len(wrap_recent_chat(text)) <= EXCERPT_CHARS:
            return text
        lines.pop(0)


def _read(home: Path, place: str, now: float, deadline: float) -> RecentChat:
    if not load_recent_chat():
        return _RETIRED
    chat = weixin_chat(home)
    if not chat:
        return _RETIRED  # One of the two conversations is gone, whichever side asks.
    with open_readonly(archive_path(home), remaining_read_ms(deadline)) as db:
        entries = _entries(db, place, chat, now, deadline)
    return RecentChat(entries[-1].id, _excerpt(entries, place, deadline)) if entries else _RETIRED


async def recent_chat(place: str | None = None) -> RecentChat | None:
    """The other side's excerpt for a turn the owner started, by default the current one.

    None keeps what the conversation already has: the turn is not the owner's, or the archive could not be
    read in time. The deadline reaches SQLite too, so no read goes on behind the turn.
    """
    if place is None:
        turn = _current.get()
        place = turn.place if turn is not None else ""
    other = other_side(place)
    if not other:
        return None
    deadline = time.perf_counter() + READ_SECONDS
    try:
        return await asyncio.wait_for(asyncio.to_thread(_read, state_dir(), other, time.time(), deadline), READ_SECONDS)
    except Exception as exc:
        logger.warning("recent chat of the other conversation unavailable: %s", type(exc).__name__)
        return None
