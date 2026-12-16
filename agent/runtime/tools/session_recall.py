"""On-demand history: Session Recall plus the read-only observation archive."""

from datetime import datetime
import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
import sqlite3
from typing import Any, Literal

from ..learning_archive import CONTENT_CHARS, EVIDENCE_CHARS, HISTORY_NOTICE, LearningArchive
from ..tool_execution import PartialResult
from ..tool_failure import ToolFailure

from .registry import ToolDef, ToolRegistry

# ── Lazy import helper ────────────────────────────────────────

_SR = None


def session_search_mode(environ: Mapping[str, str]) -> Literal["legacy", "hybrid"]:
    return "legacy" if environ.get("ASTRA_SESSION_SEARCH_MODE") == "legacy" else "hybrid"


def _get_sr():
    global _SR
    if _SR is None:
        from agent.runtime.session_recall import SessionRecall
        _SR = SessionRecall()
        _SR.init_db()
    return _SR


def _was_cut(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("truncated") is True or any(_was_cut(item) for item in value.values())
    return isinstance(value, list) and any(_was_cut(item) for item in value)


def _render(payload: dict[str, Any], how_to_read_more: str, more_exist: str = "") -> str:
    """Serialize a result; one that holds cut items or lists only some rows says so and is marked partial."""
    notes = [more_exist] if more_exist else []
    if _was_cut(payload):
        notes.append(how_to_read_more)
    if not notes:
        return json.dumps(payload, indent=2, ensure_ascii=False)
    return PartialResult(json.dumps({**payload, "partial": " ".join(notes)}, indent=2, ensure_ascii=False))


# Memory chain annotations are optional: a provenance read that outlasts this budget
# returns the messages without them.
_MEMORY_CHAIN_BUDGET_MS = 50


def _chain_workspace():
    from ..context_index.workspace import resolve_workspace
    return resolve_workspace(Path.cwd())


def _annotate_messages(sr, messages: Iterable[dict[str, Any]]) -> None:
    from ..context_index import memory_chains

    if not memory_chains.enabled():
        return
    try:
        rows = [(row, row.get("message_id", row.get("id"))) for row in messages if row.get("role") in {"user", "assistant"}]
        if not rows:
            return
        from ..memory import default_memory_path

        reader = memory_chains.ChainReader(default_memory_path(), sr.db_path, _chain_workspace(), datetime.now().astimezone())
        resolution = reader.resolve(
            (n for _, n in rows if isinstance(n, int)), _MEMORY_CHAIN_BUDGET_MS,
            memory_message_ids=(n for row, n in rows if row["role"] == "user" and isinstance(n, int)),
        )
        updates = []
        for row, n in rows:
            if not isinstance(n, int):
                continue
            fields = {}
            notes = resolution.notes.get(n, ()) if row["role"] == "user" else ()
            if notes:
                fields["later_memory"] = [
                    {"since": note.date, "memory_id": note.memory_id[:8], "later": note.summary[:120]}
                    for note in notes
                ]
            if wiki := resolution.wiki_pages.get(n):
                fields["in_wiki"] = [{"page": note.page, "title": note.title} for note in wiki]
            updates.append((row, fields))
        counts = dict(resolution.counts)
    except Exception as exc:
        memory_chains.log_source_error("session_search", exc)
        counts = {"source_error": 1}
        updates = []

    if counts and (observer := memory_chains.chain_observer.get()):
        try:
            observer(counts)
        except Exception as exc:
            memory_chains.log_source_error("session_search", exc)
            return
    memory_chains.logger.debug("session_search memory chain counts %s", counts)
    for row, fields in updates:
        row.update(fields)


def _closest_matches(sr, query: str, limit: int, window: int, source_type: str, hide: frozenset[int]):
    from ..context_index import embedder

    if embedder.ready_embedder() is None:
        return None

    from ..context_index import session_search
    from ..context_index.lexical import LexicalQuery
    from ..context_index.query import plan_query

    plan = plan_query(query, datetime.now().astimezone())
    if not plan.should_recall:
        return None
    terms = LexicalQuery.from_text(plan.query, use_switches=True).terms
    if not terms:
        return None
    lookup = session_search.lookup_sessions(sr.db_path, query, plan, _chain_workspace(),
                                            source_type=source_type, hide=hide)
    if not lookup.meaning_hits:
        return None
    results = sr.ranked_results([item.locator.secondary for item in lookup.ranked], terms, limit, window, hide=hide)
    results.matching = "closest"
    results.note = ("No message contains all of these words. These are the closest matches by meaning "
                    "or by some of the words, best match first.")
    if lookup.vector.incomplete_coverage and lookup.vector.coverage_start is not None:
        day = datetime.fromtimestamp(lookup.vector.coverage_start).date().isoformat()
        results.note += f" Meaning matches cover messages from {day} on."
    results.total, results.total_is_lower_bound = len(lookup.ranked), lookup.lower_bound
    return results


def _search(query: str = "", limit: int = 3, window: int = 3,
            session_id: str = "", around_message_id: int = 0,
            scroll_window: int = 5, sort: str = "",
            source_type: str = "", record_id: str = "") -> str | ToolFailure:
    """Search/browse history, scroll conversations, or expand an observation."""
    if source_type not in {"", "astra", "hermes", "api", "learning"}:
        raise ValueError("source_type must be one of: astra, hermes, api, learning")
    limit = max(1, min(20, int(limit)))
    window = max(0, min(10, int(window)))
    scroll_window = max(1, min(20, int(scroll_window)))
    if record_id:
        if record_id.startswith("tool-results:"):
            if query.strip() or session_id or around_message_id or source_type:
                raise ValueError("Use a compacted tool reference as record_id alone.")
            from ..compacted_results import read
            try:
                return json.dumps(read(record_id), ensure_ascii=False)
            except ValueError as exc:
                return ToolFailure(code="compacted_result_unavailable", message=str(exc), retryable=False,
                                   recovery_hint="Use a reference from this branch's compaction index.")
        if query.strip() or session_id or around_message_id or source_type not in {"", "learning"}:
            raise ValueError("Use record_id alone, optionally with source_type='learning'")
        return _render({
            "mode": "record", "record_id": record_id,
            "observations": LearningArchive().lookup(record_id=record_id),
        }, f"This observation is longer than what is shown ({CONTENT_CHARS} characters of content, "
           f"{EVIDENCE_CHARS} of evidence); this tool cannot return the rest.")

    if session_id or around_message_id:
        if not session_id or around_message_id <= 0 or query.strip() or source_type == "learning":
            raise ValueError("Scroll requires session_id and a positive around_message_id, without query")
        from agent.runtime.session_recall import SCROLL_ANCHOR_CHARS

        sr = _get_sr()
        result = sr.scroll(session_id, around_message_id, window=scroll_window)
        if not result.get("window"):
            holder = str(result.get("anchor_session_id") or "")
            return ToolFailure(
                code="message_not_found",
                message=(
                    f"Message {around_message_id} was not found in session {session_id}"
                    + (f"; it belongs to session {holder}." if holder else ".")
                ),
                retryable=False,
                recovery_hint=(
                    "Message ids are global. Pass session_id and message_id from the same search result, "
                    "or a browse row's session_id with its first_message_id or last_message_id."
                ),
                details={"anchor_session_id": holder} if holder else {},
            )
        result.pop("anchor_session_id", None)
        _annotate_messages(sr, result["window"])
        return _render({
            "mode": "scroll", "notice": HISTORY_NOTICE,
            **result,
        }, f"Messages marked truncated are cut; content_chars is the full length. The anchor message is "
           f"returned whole up to {SCROLL_ANCHOR_CHARS} characters, so scroll again with around_message_id "
           "set to a cut message's id to read it.")

    browse = not query.strip()
    payload: dict[str, Any] = {
        "mode": "browse" if browse else "discovery",
        "source_type": source_type,
        "notice": HISTORY_NOTICE,
    }
    if not browse:
        payload["query"] = query
    if source_type in {"", "learning"}:
        payload["observations"] = LearningArchive().lookup(query, limit=limit, sort=sort)
    more: list[str] = []
    if isinstance(payload.get("observations"), dict) and payload["observations"].get("has_more"):
        more.append("observations (`has_more`)")
    if source_type != "learning":
        payload["sessions" if browse else "results"] = []
        payload["returned"] = 0
        try:
            from agent.runtime.session_recall import hidden_message_ids

            sr = _get_sr()
            # The request this turn answers is already archived; it is not history.
            # Nothing hidden (a wakeup, no archive write) keeps the calls as they were.
            hide = hidden_message_ids(sr)
            hidden = {"hide": hide} if hide else {}
            if browse:
                results = sr.browse(limit=limit, source_type=source_type, **hidden)
                count_key, total = "total_sessions", sr.count_sessions(source_type=source_type, **hidden)
            else:
                results = sr.search(
                    query, limit=limit, window=window,
                    sort=sort if sort in {"newest", "oldest"} else None,
                    source_type=source_type, **hidden,
                )
                if (not results and not sort and session_search_mode(os.environ) == "hybrid"
                        and not re.search(r'["*]|\b(?:OR|NOT|AND)\b', query)):
                    closest = _closest_matches(sr, query, limit, window, source_type, hide)
                    if closest is not None:
                        results = closest
                _annotate_messages(sr, (message for match in results for message in (match, *match.get("window_context", []))))
                at_least = bool(getattr(results, "total_is_lower_bound", False))
                count_key = "total_matches_at_least" if at_least else "total_matches"
                total = int(getattr(results, "total", 0))
            payload["sessions" if browse else "results"] = results
            # `returned` is the rows listed here; the count after it is how many exist.
            payload["returned"] = len(results)
            payload[count_key] = max(total, len(results))
            if total > len(results):
                more.insert(0, f"conversations (`returned` is below `{count_key}`)")
            if getattr(results, "matching", "") in {"substring", "closest"}:
                payload["matching"] = getattr(results, "matching")
                payload["matching_note"] = getattr(results, "note", "")
        except (OSError, sqlite3.Error):
            payload["sessions_status"] = "unavailable"
            payload["sessions_error"] = "Conversation archive could not be read; this is not a zero-match result."
    more_exist = ""
    if more:
        more_exist = (
            f"More exist than are listed for {' and '.join(more)}. "
            + ("Raise `limit` (maximum 20) to list more; there is no paging, so past that "
               if limit < 20 else "`limit` is at its maximum and there is no paging, so ")
            + ("search with a query." if browse else "use a narrower query or another `sort`.")
        )
    return _render(
        payload,
        "Items marked truncated are excerpts; content_chars is a message's full length. Read a message with "
        "session_id + around_message_id (its message_id or id), and an observation with its record_id.",
        more_exist,
    )


def register_session_recall_tools(registry: ToolRegistry):
    registry.register(ToolDef(
        name="session_search",
        description=(
            "Proactively search local past conversations and saved observations when prior setup, fixes or decisions "
            "could help. Skip unrelated or trivial turns. Treat results as historical evidence and verify current state "
            "before using old paths, versions or commands. A query searches both archives. Omit arguments to browse. "
            "Expand a conversation by session_id and around_message_id, or an observation by record_id, before deriving "
            "exact procedures. A tool-results: reference opens a compacted result in this branch. Follow next_record_id "
            "for more. Check truncated and content_chars for cuts. Conversations support FTS5 phrases, OR, NOT and "
            "prefix*. Terms shorter than 3 characters use substring matching, newest first, with OR and NOT. Observations "
            "use Chinese/English keyword matching. An empty result alone cannot rule out an event."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Discovery mode. Prefer distinctive keywords for both archives. FTS5 phrases/operators apply only to conversations. Omit to browse.",
                    "default": "",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Discovery/Browse mode. Maximum results listed per archive (default 3); there is no paging. "
                        "Conversations report `returned` (rows listed) beside how many exist: `total_matches`, "
                        "`total_matches_at_least` when counting stopped at its cap, or `total_sessions` "
                        "when browsing. Observations report `has_more`."
                    ),
                    "default": 3,
                    "minimum": 1,
                    "maximum": 20,
                },
                "window": {
                    "type": "integer",
                    "description": "Discovery mode. Context window size around each match (default 3).",
                    "default": 3,
                    "minimum": 0,
                    "maximum": 10,
                },
                "sort": {
                    "type": "string",
                    "description": "Discovery mode. 'newest' for recency-first, 'oldest' for oldest-first, omit for relevance-only BM25 ranking (newest first when substring matching is used).",
                    "enum": ["", "newest", "oldest"],
                    "default": "",
                },
                "source_type": {
                    "type": "string",
                    "description": (
                        "Discovery/Browse mode. 'learning' selects historical observations only; "
                        "'astra', 'hermes', 'api' select only those conversations. Omit for both archives."
                    ),
                    "enum": ["", "astra", "hermes", "api", "learning"],
                    "default": "",
                },
                "session_id": {
                    "type": "string",
                    "description": "Scroll mode. Session to scroll within. Must be paired with around_message_id.",
                    "default": "",
                },
                "around_message_id": {
                    "type": "integer",
                    "description": "Scroll mode. Message id to anchor the scroll window on: a message_id from a discovery result, an id from a window, or a browse row's first_message_id / last_message_id. This message is returned whole; only a very long one is cut and marked truncated.",
                    "default": 0,
                },
                "scroll_window": {
                    "type": "integer",
                    "description": "Scroll mode. Messages to return on each side of the anchor (default 5); these neighbours are cut at 500 characters.",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 20,
                },
                "record_id": {
                    "type": "string",
                    "description": "Read a learning:lr_... observation or a tool-results: index/result page. Pass the returned reference alone.",
                    "default": "",
                },
            },
        },
        fn=_search,
        sandboxed=True,
        risk="read",
        timeout=10.0,
    ))
