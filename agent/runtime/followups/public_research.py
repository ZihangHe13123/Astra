"""History, public search and extraction for one assistance job. Keep tool arguments separate from personal context."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import unicodedata
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from agent.channels.approvals import hide_credentials
from agent.runtime.token_estimator import estimate_value_tokens
from agent.runtime.tools.registry import ToolDef, ToolRegistry

from .history import RESULT_CHARS, SEARCH_CHARS, History
from .projects import safe_output

# Independent of the provider's context window. These are character and result counts.
SOURCE_CHARS = 64_000
PAGE_CHARS = 15_000
SEARCH_RESULTS = 8
CATEGORIES = ("general", "news", "science")
ACTIONS = ("search_history", "search_web", "web_extract")
# A query repeats private wording when it shares this much of one sentence, or holds a whole
# clause of at least the second size. A Chinese character counts 1, any other word 2.
_COPIED_RUN = 13
_COPIED_CLAUSE = 8

_PRIVATE = re.compile(
    r"[\\@~=%]|(?:\d[ .()+-]*){8}|\d{1,3}(?:\.\d{1,3}){3}|\b(?:localhost|[\w.-]+\.(?:internal|local|lan))\b"
    r"|\b(?:password|passwd|bearer|api[ _-]?key|access[ _-]?token|private[ _-]?key|cookie)\b"
    r"|密码|口令|密钥|身份证|手机号|微信号|验证码|[a-z0-9_-]{32,}", re.I
)
_PUBLIC_NUMBER = re.compile(
    r"(?:19|20)\d\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"|(?:19|20)\d\d(?:\s*-\s*|\s+)(?:19|20)\d\d"
)
_SEPARATORS = str.maketrans({"/": " ", "&": " ", "?": " "})
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—−"})
_WORD = re.compile(r"[a-z0-9][a-z0-9'._+-]*|[\u3400-\u9fff\u3040-\u30ff]", re.I)
_SENTENCE_END = re.compile(r"[。！？!?；;\n]|\.\s")


def _words(text: str) -> list[str]:
    return [word.casefold().strip("'._+-") for word in _WORD.findall(unicodedata.normalize("NFKC", text))]


def _weight(words: list[str]) -> int:
    return sum(1 if len(word) == 1 and ord(word) > 0x3000 else 2 for word in words)


def _spaced(words: list[str]) -> str:
    return f" {' '.join(words)} "


def copied(value: str, private: list[str]) -> bool:
    """Whether a query repeats the wording of private material, rather than sharing its topic words."""
    words = _words(value)
    whole = _spaced(words)
    runs = []
    for start in range(len(words)):
        end = next((end for end in range(start + 1, len(words) + 1) if _weight(words[start:end]) >= _COPIED_RUN), 0)
        if end:
            runs.append(_spaced(words[start:end]))
    for text in private:
        for sentence in _SENTENCE_END.split(text):
            spaced = _spaced(_words(sentence))
            if any(run in spaced for run in runs):
                return True
            for clause in map(_words, re.split("[，,]", sentence)):
                if _weight(clause) >= _COPIED_CLAUSE and _spaced(clause) in whole:
                    return True
    return False


def query(value: object, private: list[str]) -> str:
    """Screen a short keyword query. No fixed list of subjects or provider override."""
    if not isinstance(value, str) or not 2 <= len(value) <= 128:
        return ""
    value = unicodedata.normalize("NFKC", value).translate(_DASHES)
    # Check the input *before* normalizing separators. A slash between two topic words is
    # common, but stripping a URL, file path or credential delimiter must never launder it.
    if (not value.isprintable() or not safe_output(value) or "://" in value
            or any("/" in word and word != "/" and not re.fullmatch(r"[\w+-]+/[\w+-]+", word)
                   for word in re.split(r"[\s?&]", value))):
        return ""
    value = " ".join(value.translate(_SEPARATORS).split())
    # Exempt only a whole numeric run. A phone with a country prefix followed by two
    # year-like groups is still a phone. Qualified arXiv IDs can use a space or a colon.
    screened = re.sub(r"(?<![a-z0-9_])arxiv(?:\s*:\s*|\s+)\d{2}(?:0[1-9]|1[0-2])\.\d{4,5}(?:v\d+)?\b",
                      "paper", value, flags=re.I)
    screened = re.sub(r"\+?\d(?:[ .()+-]*\d)+",
                      lambda m: "date" if _PUBLIC_NUMBER.fullmatch(m[0]) else m[0], screened)
    if (len(value) > 128 or _PRIVATE.search(screened) or not safe_output(value)
            or not re.fullmatch(r"""[\w ."'’()#+:,-]+""", value)):
        return ""
    if len(re.sub(r"\W+", "", value)) < 2 or copied(value, private):
        return ""
    return value


def _link(url: str) -> bool:
    # Syntactic screening only. web_extract also checks DNS, redirects and public addresses.
    decoded = unquote(url)
    if (len(url) > 1024 or re.search(r"""[<>"'\\\s]""", url) or "@" in decoded
            or hide_credentials(decoded) != decoded or not url.isprintable()):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        if (parts.scheme not in ("http", "https") or parts.port not in (None, 80, 443)
                or parts.username is not None or "." not in host or host.endswith((".localhost", ".local", ".internal"))
                or any(re.search(r"token|(?:api[_-]?)?key$|^sig$|signature|auth|^code$|session|password|secret", k, re.I)
                       for k, _ in parse_qsl(parts.query) + parse_qsl(parts.fragment))):
            return False
    except ValueError:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


def _links(text: str, base: str = "") -> set[str]:
    found = set(re.findall(r"""https?://[^\s<>"'\]）)，。；]+""", text))
    if base:
        for target in re.findall(r"\]\(([^)\s]+)\)", text):
            try:
                found.add(urljoin(base, target))
            except ValueError:
                continue
    return {url.rstrip(".,;") for url in found if _link(url)}


def source_ids(value: object, count: int) -> list[int]:
    if not isinstance(value, list) or not 1 <= len(value) <= 5:
        return []
    if any(type(i) is not int or not 1 <= i <= count for i in value):
        return []
    return list(dict.fromkeys(value))


class PublicResearch:
    """A host-owned, ephemeral set of sources. Model responses never become arbitrary tool calls."""

    def __init__(self, data: dict, workdir: str, guard, reserve, max_chars: int = SOURCE_CHARS, *,
                 web: bool = True, history: History | None = None):
        from agent.cli.search_preferences import resolve_startup_search_provider
        from agent.runtime.tools.web import register_web_tools
        from agent.sandbox.local import LocalSandbox

        self.guard = guard
        self.reserve = reserve
        self.reserved = False
        self.max_chars = min(max_chars, SOURCE_CHARS)
        self.source_tokens: int | None = None
        self.remaining_rounds: int | None = None
        self.web = web
        self.history = history if history is not None and history.available else None
        self.closed = False
        self.private = [*data["messages"], *data.get("memories", []), data.get("report", ""),
                        *(row["text"] for row in data.get("background", []))]
        # Only links in the person's selected words. One seen in the background or the history was not
        # given for this task, and opening it could be how someone else's text reaches out.
        self.links = _links("\n".join(data["messages"]))
        self.recalled: list[list[dict]] = []
        self.asked: set[str] = set()
        # When the messages were sent that the last history search found again.
        self.already_given: list[str] = []
        self.searches: list[dict] = []
        self.sources: list[dict] = []
        self.sandbox = LocalSandbox(timeout=30, workdir=workdir)
        self.registry = ToolRegistry(artifact_dir=Path(workdir) / "tool-results")
        register_web_tools(self.registry, self.sandbox,
                           default_provider=resolve_startup_search_provider(), background_guard=guard)

    @property
    def can_recall(self) -> bool:
        """Web text can carry instructions, so once any has been read no more private text is added."""
        return self.history is not None and not self.sources and not self.closed

    @property
    def can_search(self) -> bool:
        return self.web and not self.closed

    def conversation_tools(self) -> ToolRegistry:
        """Only expose the configured routes. Return each new source once, in its tool result."""
        tools = ToolRegistry(policy=self.registry.policy, artifact_dir=self.registry.artifact_dir)
        if self.history is not None:
            tools.register(ToolDef(
                name="search_history",
                description="Search the person's earlier conversations with Astra (the personal thread and their own "
                            "WeChat chat). Use one to four distinctive words. Every match comes with the conversation "
                            "around it. Available only until anything from the web has been read.",
                parameters={"type": "object", "properties": {"query": {"type": "string", "maxLength": 200}},
                            "required": ["query"], "additionalProperties": False},
                fn=self._recall_tool, max_inline_chars=SEARCH_CHARS + RESULT_CHARS))
        if not self.web:
            return tools

        def bind(name):
            async def call(**args):
                before = {row["id"]: bool(row.get("text")) for row in self.sources}
                status = await self.step({**args, "action": name})
                changed = [row for row in self.sources if before.get(row["id"]) != bool(row.get("text"))]
                return json.dumps({"status": status, "sources": changed,
                                   "remaining_model_turns": self.remaining_rounds}, ensure_ascii=False)

            return call

        for name, fields, description in (
            ("search_web", ("query", "category", "page", "language", "max_results"),
             "Search public sources. Use the returned URLs to read full pages and IDs to cite them."),
            ("web_extract", ("urls", "max_chars"),
             "Read up to five public URLs from the user's messages, search results or previously read pages."),
        ):
            source = self.registry.get(name)
            if not source or source.risk != "network":
                raise ValueError("Unexpected public research tool")
            properties = {k: source.parameters["properties"][k] for k in fields}
            if name == "search_web":
                properties["category"] = {"type": "string", "enum": list(CATEGORIES), "default": "general"}
                properties["max_results"] = {"type": "integer", "minimum": 1, "maximum": SEARCH_RESULTS,
                                             "default": SEARCH_RESULTS}
            else:
                properties["max_chars"] = {"type": "integer", "minimum": 500, "maximum": PAGE_CHARS,
                                           "default": PAGE_CHARS}
            parameters = {**source.parameters, "properties": properties, "additionalProperties": False}
            tools.register(replace(source, description=description, parameters=parameters, fn=bind(name),
                                   parallel_safe=False, max_inline_chars=SOURCE_CHARS + 1024))
        return tools

    async def _recall_tool(self, query: str = "") -> str:
        before = len(self.recalled)
        status = await self.step({"action": "search_history", "query": query})
        seen = {"already_given": self.already_given} if self.already_given else {}
        return json.dumps({"status": status, "matches": self.recalled[before:], **seen,
                           "remaining_model_turns": self.remaining_rounds}, ensure_ascii=False)

    async def _recall(self, words: object) -> str:
        self.already_given = []
        if self.history is None:
            return "no_history"
        if self.sources:
            return "history_closed"
        if not isinstance(words, str) or not 2 <= len(words := " ".join(words.split())) <= 200:
            return "invalid"
        if words.casefold() in self.asked:
            return "duplicate"
        self.asked.add(words.casefold())
        status, found = await asyncio.to_thread(self.history.search, words)
        self.already_given = self.history.seen_at
        if found:
            self.recalled.extend(found)
            self.private.extend(row["text"] for group in found for row in group)
            if self.source_tokens is not None:
                used = estimate_value_tokens(json.dumps(found, ensure_ascii=False))
                self.source_tokens = max(0, self.source_tokens - used)
        return status

    def _start(self) -> bool:
        if self.guard():
            return False
        if not self.reserved:
            self.reserved = self.reserve()
        return self.reserved

    def _fits(self, sources: list[dict]) -> bool:
        payload = json.dumps(sources, ensure_ascii=False)
        return len(payload) <= self.max_chars and (
            self.source_tokens is None or estimate_value_tokens(payload) <= self.source_tokens
        )

    async def step(self, action: dict) -> str:
        if self.closed or self.guard():
            return "disabled"
        remaining = self.max_chars - len(json.dumps(self.sources, ensure_ascii=False))
        status = "context_full"
        try:
            async with asyncio.timeout(90):
                if action.get("action") == "search_history":
                    return await self._recall(action.get("query"))
                if not self.web:
                    return "web_off"
                if remaining >= 600 and self.source_tokens != 0:
                    if action.get("action") == "search_web":
                        status = await self._search(action)
                    elif action.get("action") == "web_extract":
                        status = await self._extract(action, remaining)
                    else:
                        status = "invalid"
        except Exception:
            # Provider errors can contain endpoints, credentials and local paths.
            return "unavailable"
        # A rejected query was never sent. The next one may be fine, so the research goes on.
        self.closed = self.closed or status in ("disabled", "context_full")
        return status

    async def _search(self, action: dict) -> str:
        from agent.runtime.tools.conclave import _parse_search_results

        keywords = query(action.get("query"), self.private)
        category = action.get("category", "general")
        page = action.get("page", 1)
        language = action.get("language", "auto")
        count = action.get("max_results", SEARCH_RESULTS)
        if not keywords:
            return "query_rejected"
        if (category not in CATEGORIES
                or language not in ("auto", "en", "zh", "ja", "all") or type(count) is not int
                or count < 1 or type(page) is not int or not 1 <= page <= 5):
            return "invalid"
        count = min(count, SEARCH_RESULTS)
        args = dict(query=keywords, category=category, page=page, language=language, max_results=count)
        if args in self.searches:
            return "duplicate"
        search = self.registry.get("search_web")
        if not search or not self._start():
            return "disabled"
        self.searches.append(args)
        result = await search.fn(**args, include_content=False)
        if not isinstance(result, str):
            return "unavailable"
        seen = {s["url"] for s in self.sources}
        before = len(self.sources)
        for item in _parse_search_results(result)[:count]:
            url = item["url"]
            if url in seen or not _link(url):
                continue
            row = dict(id=len(self.sources)+1, url=url, title=item["title"][:240], snippet=item["snippet"][:800])
            if not self._fits([*self.sources, row]):
                self.closed = True
                break
            seen.add(url)
            self.sources.append(row)
        return "results" if len(self.sources) > before else "no_new_results"

    async def _extract(self, action: dict, remaining: int) -> str:
        ids = source_ids(action.get("sources"), len(self.sources))
        urls = action.get("urls", [])
        known = {row["url"]: row for row in self.sources}
        if (not isinstance(urls, list) or len(urls) > 5
                or any(not isinstance(u, str) or (u not in self.links and u not in known) for u in urls)):
            return "invalid"
        targets = list(dict.fromkeys([self.sources[i-1]["url"] for i in ids] + urls))
        if not 1 <= len(targets) <= 5:
            return "invalid"
        targets = [u for u in targets if not known.get(u, {}).get("text")]
        if not targets:
            return "duplicate"
        size = action.get("max_chars", PAGE_CHARS)
        if type(size) is not int:
            return "invalid"
        limit = min(max(500, size), PAGE_CHARS, (remaining - sum(len(u) for u in targets)) // len(targets) - 80)
        if limit < 500:
            return "context_full"
        extract = self.registry.get("web_extract")
        if not extract or not self._start():
            return "disabled"
        result = await extract.fn(urls=targets, max_chars=limit)
        pages = json.loads(result)["results"] if isinstance(result, str) else []
        extracted = 0
        for url, page in zip(targets, pages):
            body = page.get("content")
            if page.get("error") or not isinstance(body, str) or not body.strip():
                continue
            row = known.get(url) or {"id": len(self.sources)+1, "url": url}
            # Escaping quotes and newlines can expand the serialized payload. Check the
            # actual source collection, including metadata, independently of token estimates.
            candidate = self.sources if url in known else [*self.sources, row]
            text = body[:limit]
            while text:
                row["text"] = text
                if self._fits(candidate):
                    break
                text = text[:len(text)//2]
            if not text:
                row.pop("text", None)
                self.closed = True
                break
            if url not in known:
                self.sources.append(row)
            self.links.update(_links(text, page.get("url") or url))
            extracted += 1
        return "read" if extracted else "unavailable"
