"""The person's own conversations as background for planning and research. Read-only.

Only the personal thread and the person's private WeChat chat are read, and only what the two sides said.
Everything returned is masked and names its speaker. None of it is evidence: a request still has to cite
the person's selected messages, so nothing here carries an ID that could be cited.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from itertools import zip_longest
from pathlib import Path

from agent.channels.approvals import hide_credentials
from agent.runtime.context_index.sqlite_reader import open_readonly
from agent.runtime.wiki.history import DELIVERY_PREFIX

from .timing import PLACES, local_zone, stamp

logger = logging.getLogger(__name__)

ROUNDS = 3
MESSAGE_CHARS = 1_200
BACKGROUND_CHARS = 12_000
REPLY_CHARS = 400
# One run, one search and one message beside a match.
SEARCH_CHARS = 20_000
RESULT_CHARS = 6_000
NEIGHBOUR_CHARS = 600
MATCHES = 5
# A message is archived at about the time it is recorded for planning.
_NEAR_SECONDS = 900
# ``FollowupStore.record_message`` keeps this much of a message.
_RECORDED_CHARS = 1_200
_READ_MS = 2_000

_Alignment = tuple[int, int, frozenset[tuple[int, str, int]]]


def archive_path(home: Path) -> Path:
    return Path(os.getenv("ASTRA_SESSION_RECALL_DB") or home / "sessions.db").expanduser()


def weixin_chat(home: Path) -> str:
    """The session name of the person's own WeChat chat, or "" while no account is logged in or readable."""
    from agent.channels.base import ChannelMessage
    from agent.channels.router import channel_session_name
    from agent.channels.weixin import WeixinStore

    account = WeixinStore(home / "channels" / "weixin").account()
    owner = account.user_id if account else ""
    # Other people can write to the same WeChat account. The name is derived from who is talking.
    return channel_session_name(ChannelMessage("weixin", owner, owner, "", local_tools=True)) if owner else ""


def _sessions(db: sqlite3.Connection, home: Path) -> dict[str, str]:
    """Archive sessions that belong to the person, with the place each one is."""
    chat = weixin_chat(home)
    found = {}
    for row in db.execute("SELECT id,source_session_key AS name FROM sessions WHERE source_session_key='personal' "
                          "OR source_session_key LIKE 'channel_weixin_private_%'"):
        if row["name"] == "personal":
            found[row["id"]] = "personal"
        elif chat and (row["name"] == chat or row["name"].startswith(chat + "_")):
            found[row["id"]] = "weixin"
    return found


def _shorten(text: str, limit: int) -> str:
    """Keep how a long message opens and how it ends, where a request usually is."""
    if len(text) <= limit:
        return text
    tail = limit // 3
    return text[:limit - tail - 3] + "\n…\n" + text[-tail:]


def _align(recorded: list[tuple[float, int]], archived: list[tuple[float, str, int]]) -> dict[int, tuple[str, int]]:
    """Match in order, first maximizing pair count, then minimizing total time difference.

    Each cell retains only pairs shared by all equally good alignments of the two prefixes.
    A missing turn can leave either side unmatched. Never break a tie by guessing.
    """
    if not archived or len(recorded) * len(archived) > 20_000:
        return {}  # Keep a pathological run of repeats from monopolizing the planner.
    empty: _Alignment = (0, 0, frozenset())
    previous: list[_Alignment] = [empty] * (len(archived) + 1)
    for at, ident in recorded:
        current: list[_Alignment] = [empty]
        for j, (sent, session, message) in enumerate(archived):
            choices: list[_Alignment] = [previous[j + 1], current[-1]]
            if abs(sent - at) <= _NEAR_SECONDS:
                count, cost, pairs = previous[j]
                choices.append((count - 1, cost + round(abs(sent - at) * 1_000_000),
                                pairs | {(ident, session, message)}))
            best = min(option[:2] for option in choices)
            common = [pairs for count, cost, pairs in choices if (count, cost) == best]
            current.append((*best, common[0].intersection(*common[1:])))
        previous = current
    return {ident: (session, message) for ident, session, message in previous[-1][2]}


def _legacy_delivery(row: sqlite3.Row) -> bool:
    """Older recall archives stored host deliveries as user messages."""
    return row["role"] == "user" and (row["content"] or "").lstrip().startswith(DELIVERY_PREFIX)


def _locate(db: sqlite3.Connection, sessions: dict[str, str], home: Path, rows: list[dict]) -> dict[int, tuple[str, int]]:
    """Include competing repetitions outside this batch, but only return the requested messages."""
    if not rows or not sessions:
        return {}
    wanted = {r["id"] for r in rows}
    recorded = {(r["place"], r["text"].strip()): {} for r in rows}
    for r in rows:
        recorded[r["place"], r["text"].strip()][r["id"]] = r["at"]
    # The planner and the background reader may select different subsets of the
    # same exchange. Both must reserve the same archive turns for their neighbours.
    path = home / "jobs" / "jobs.sqlite3"
    if path.is_file():
        with open_readonly(path, _READ_MS) as jobs:
            for r in jobs.execute("SELECT id,at,place,text FROM personal_messages"):
                key = r["place"], r["text"].strip()
                if key in recorded:
                    recorded[key][r["id"]] = r["at"]
    groups = []
    for key, times in recorded.items():
        group: list[tuple[float, int]] = []
        for at, ident in sorted((at, ident) for ident, at in times.items()):
            if group and at - group[-1][0] > 2 * _NEAR_SECONDS:
                group = []
            if not group:
                groups.append((key, group))
            group.append((at, ident))
    groups = [(key, group) for key, group in groups if any(ident in wanted for _, ident in group)]
    said: dict[tuple[str, str], list[tuple[float, str, int]]] = {}
    for row in db.execute("""SELECT id,session_id,role,content,timestamp FROM messages WHERE role='user'
            AND session_id IN (SELECT value FROM json_each(?)) AND timestamp BETWEEN ? AND ? ORDER BY timestamp,id""",
                          (json.dumps(list(sessions)), min(group[0][0] for _, group in groups) - _NEAR_SECONDS,
                           max(group[-1][0] for _, group in groups) + _NEAR_SECONDS)):
        if _legacy_delivery(row):
            continue
        key = sessions[row["session_id"]], hide_credentials(row["content"] or "")[:_RECORDED_CHARS].strip()
        if key in recorded:
            said.setdefault(key, []).append((row["timestamp"], row["session_id"], row["id"]))
    found = {}
    for key, group in groups:
        low, high = group[0][0] - _NEAR_SECONDS, group[-1][0] + _NEAR_SECONDS
        found.update(_align(group, [turn for turn in said.get(key, []) if low <= turn[0] <= high]))
    return {ident: turn for ident, turn in found.items() if ident in wanted}


def replies(home: Path, rows: list[dict]) -> dict[int, str]:
    """What Astra answered to each recorded message, by the message's ID. Unmatched messages are left out."""
    result = {}
    try:
        with open_readonly(archive_path(home), _READ_MS) as db:
            for ident, (session, message) in _locate(db, _sessions(db, home), home, rows).items():
                row = db.execute("SELECT role,content FROM messages WHERE session_id=? AND id>? ORDER BY id LIMIT 1",
                                 (session, message)).fetchone()
                if row and row["role"] == "assistant":
                    text = " ".join(hide_credentials(row["content"] or "").split())[:REPLY_CHARS]
                    if text:
                        result[ident] = text
    except (OSError, sqlite3.Error) as exc:
        logger.info("Conversation history unavailable for planning: %s", type(exc).__name__)
        return {}
    return result


class History:
    """One research run's view of the person's conversations."""

    def __init__(self, home: Path, cited: list[dict]):
        self.home, self.cited = home, cited
        self.path = archive_path(home)
        self.left = SEARCH_CHARS
        self._shown: set[int] = set()
        self._parts: dict[int, str] = {}
        self.seen_at: list[str] = []

    @property
    def available(self) -> bool:
        return self.path.is_file()

    def _row(self, row: sqlite3.Row, place: str, text: str) -> dict:
        return {"at": stamp(row["timestamp"], local_zone()), "place": PLACES[place],
                "who": "person" if row["role"] == "user" else "Astra", "text": text}

    def background(self, limit: int = BACKGROUND_CHARS) -> list[dict]:
        """The rounds before and after each selected message, nearest first when space runs out."""
        try:
            with open_readonly(self.path, _READ_MS) as db:
                sessions = _sessions(db, self.home)
                near: dict[int, tuple[int, sqlite3.Row]] = {}
                for session, message in _locate(db, sessions, self.home, self.cited).values():
                    for order, step in (("id<=? ORDER BY id DESC", -1), ("id>? ORDER BY id", 1)):
                        turns = 0
                        for distance, row in enumerate(db.execute(
                                f"SELECT id,session_id,role,content,timestamp FROM messages WHERE session_id=? "
                                f"AND role IN ('user','assistant') AND {order} LIMIT 60", (session, message))):
                            if _legacy_delivery(row):
                                continue
                            asked = row["role"] == "user" and row["id"] != message
                            if step > 0 and asked and turns == ROUNDS:
                                break
                            turns += asked
                            if row["id"] not in near or distance < near[row["id"]][0]:
                                near[row["id"]] = distance, row
                            if step < 0 and turns == ROUNDS:
                                break
        except (OSError, sqlite3.Error) as exc:
            logger.info("Conversation history unavailable for research: %s", type(exc).__name__)
            return []
        kept = {}
        for ident, (_, row) in sorted(near.items(), key=lambda item: (item[1][0], item[0])):
            full = hide_credentials(row["content"] or "").strip()
            text = _shorten(full, MESSAGE_CHARS)
            if not text or len(text) > limit:
                continue
            limit -= len(text)
            kept[ident] = self._row(row, sessions[row["session_id"]], text)
            # A message shown only in part can still be found and read by a search.
            if text == full:
                self._shown.add(ident)
        return [kept[ident] for ident in sorted(kept)]

    def search(self, words: str) -> tuple[str, list[list[dict]]]:
        """Matches with the conversation around them, best match first.

        ``seen_at`` says when the messages were sent that matched but had been given before.
        """
        from agent.runtime.session_recall import SessionRecall, passage_start

        self.seen_at = []
        if self.left < NEIGHBOUR_CHARS:
            return "history_full", []
        recall = SessionRecall(self.path)
        try:
            with open_readonly(self.path, _READ_MS) as db:
                sessions = _sessions(db, self.home)
                if not sessions:
                    return "no_history", []
                hits = recall.search(words, MATCHES * 2, window=0, sessions=sessions)
                terms = [term for term in words.replace('"', " ").split() if term not in ("AND", "OR", "NOT")]
                if not hits and len(terms) > 1:
                    hits = recall.search(" OR ".join(terms), MATCHES * 2, window=0, sessions=sessions)
                # One passage holds every match that lies inside it. Its messages come nearest first.
                passages: list[tuple[list[sqlite3.Row], set[int]]] = []
                for hit in hits:
                    ident = hit["message_id"]
                    if ident in self._shown:
                        sent = db.execute("SELECT timestamp FROM messages WHERE id=?", (ident,)).fetchone()[0]
                        self.seen_at.append(stamp(sent, local_zone()))
                    elif passage := next((p for p in passages if any(row["id"] == ident for row in p[0])), None):
                        passage[1].add(ident)
                    elif len(passages) < MATCHES and (around := _around(db, hit["session_id"], ident)):
                        passages.append((around, {ident}))
                room = min(self.left, RESULT_CHARS)
                full_up = False
                kept: dict[int, dict] = {}

                def take(row: sqlite3.Row, matched: bool) -> None:
                    nonlocal room, full_up
                    if row["id"] in kept or row["id"] in self._shown:
                        return
                    full = hide_credentials(row["content"] or "").strip()
                    if matched:
                        start = passage_start(full, MESSAGE_CHARS, [term.lower() for term in terms])
                        text = full[start:start + MESSAGE_CHARS]
                    else:
                        text = _shorten(full, NEIGHBOUR_CHARS)
                    if self._parts.get(row["id"]) == text:
                        if matched:
                            self.seen_at.append(stamp(row["timestamp"], local_zone()))
                        return
                    if not text or len(text) > room:
                        full_up |= matched and bool(text)
                        return
                    room -= len(text)
                    self.left -= len(text)
                    # A message given only in part can still be found and read by another search.
                    if text == full:
                        self._shown.add(row["id"])
                    else:
                        self._parts[row["id"]] = text
                    kept[row["id"]] = self._row(row, sessions[row["session_id"]], text)

                # Every match comes first. What is left of the room grows all passages alike.
                for around, matched in passages:
                    for row in around:
                        if row["id"] in matched:
                            take(row, True)
                for distance in range(1, 4 * ROUNDS + 1):
                    for around, _ in passages:
                        if distance < len(around):
                            take(around[distance], False)
        finally:
            recall.close()
        # Two passages of one conversation can overlap. Each message goes to the better match.
        groups = [[kept.pop(row["id"]) for row in sorted(around, key=lambda row: row["id"]) if row["id"] in kept]
                  for around, _ in passages]
        self.seen_at = list(dict.fromkeys(self.seen_at))[:MATCHES]
        if found := [group for group in groups if group]:
            return "history", found
        return ("history_full" if full_up else "already_given" if self.seen_at else "no_history"), []


def _around(db: sqlite3.Connection, session: str, ident: int) -> list[sqlite3.Row]:
    """One message, then its neighbours in the same conversation from the nearest outward."""
    match, after, before = (db.execute(
        f"SELECT id,session_id,role,content,timestamp FROM messages WHERE session_id=? AND role IN ('user','assistant') "
        f"AND {order} LIMIT ?", (session, ident, limit)).fetchall()
        for order, limit in (("id=?", 1), ("id>? ORDER BY id", 2 * ROUNDS), ("id<? ORDER BY id DESC", 2 * ROUNDS)))
    if not match or _legacy_delivery(match[0]):
        return []  # A filtered hit must not expose neighbours of its own.
    return [*match, *(row for pair in zip_longest(after, before) for row in pair
                      if row is not None and not _legacy_delivery(row))]
