"""Synthetic archive, clock and in-memory HTTP peer used by the P2 integration tests."""

import asyncio
from contextlib import closing
import json
import re
import sqlite3
import time

import httpx
import pytest

from agent.cli import model_catalog
from agent.cli.memory_commands import execute_memory_command
from agent.cli.model_catalog import CatalogEntry, ModelCatalog
from agent.cli.models import ModelProfile
from agent.runtime import review_routes
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall
from agent.runtime.session_store import SessionStore
from agent.runtime.wiki.history import body
from agent.runtime.wiki.preferences import WikiPreferences
from agent.runtime.wiki.writer import WikiScheduler


def msg(role, text, stamp, **extra):
    return {"role": role, "content": text, "timestamp": stamp, **extra}


def call(name, args, key):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def page(cid, title="Hidden project", *, text="hidden-canonical-content", project=None):
    op = {
        "op": "create",
        "title": title,
        "summary": "Private wiki summary",
        "kind": "topic",
        "scope": "global",
        "current": [{"text": text, "cites": [cid]}],
        "history": [],
        "open": [],
    }
    if project is not None:
        op.update(scope="project", project=project)
    return op


def update(pid, version, cid, text):
    return {
        "op": "update",
        "page": pid,
        "version": version,
        "summary": "Private wiki revision",
        "current": [{"text": text, "cites": [cid]}],
        "history": [],
        "open": [],
    }


def two_parts(h, first_prefix="", *, append=False):
    stamp = h.now - 4000
    messages = [
        m
        for i in range(9)
        for m in (
            msg("user", (first_prefix if i == 0 else "") + f"owner {i} " + "x" * 5000, stamp + i * 2),
            msg("assistant", "ok", stamp + i * 2 + 1),
        )
    ]
    return h.session(messages=messages, append=append)


def part_numbers(h):
    return [int(re.search(r"Part (\d+) of", text)[1]) for _, text, _ in h.sent if text.startswith("Session:")]


def fail_part_two(h, failure):
    def answer(req, packet):
        if "Part 2 of" in packet["messages"][-1]["content"]:
            if failure == "network":
                raise httpx.ReadTimeout("synthetic interruption")
            if failure == "invalid":
                return {"malformed": []}
            return httpx.Response(int(failure))
        return h.answer(req, packet)

    h.handler = answer


class Harness:
    def __init__(self, tmp, monkeypatch):
        self.root = tmp
        self.directory = tmp / "conversations"
        self.directory.mkdir()
        self.archive = tmp / "archive.sqlite"
        self.state = tmp / "state"
        self.settings = self.state / "settings.json"
        self.now = time.time() + 7200
        self.sent = []
        self.notices = []
        self.delays = []
        self.handler = self.answer
        for k, v in {
            "ASTRA_HOME": self.state,
            "AGENT_SETTINGS_PATH": self.settings,
            "AGENT_SESSION_DIR": self.directory,
            "ASTRA_SESSION_RECALL_DB": self.archive,
            "AGENT_MEMORY_PATH": self.state / "memory.db",
            "ASTRA_ENV_FILE": tmp / "absent.env",
            "AGENT_MODELS_FILE": tmp / "missing.yaml",
            "AGENT_USER_MODELS_FILE": tmp / "missing-user.yaml",
            "AGENT_CONNECTIONS_DIR": tmp / "connections",
            "ASTRA_CONTEXT_INDEX_VECTORS_DB": tmp / "vectors.db",
            "WIKI_P2_SYNTHETIC": "fixture-key-value",
        }.items():
            monkeypatch.setenv(k, str(v))
        self.entries = []
        self.entry("deepseek", "deepseek-flash", "https://api.deepseek.com/v1")
        self.entry("open", "gpt-6.2-sol", "https://api.openai.com/v1")
        self.entry("local", "other", "http://127.0.0.1:1/v1")

        def catalog(**_):
            return ModelCatalog(tuple(self.entries), {})

        monkeypatch.setattr(model_catalog, "configured_model_catalog", catalog)
        monkeypatch.setattr(review_routes, "configured_model_catalog", catalog)
        self.prefs = WikiPreferences(
            self.settings, catalog=catalog, resolver=review_routes.resolve_review_route, clock=lambda: self.now
        )
        self.memory = MemoryStore(self.state / "memory.db")
        self.writer = self.new_writer()

    def entry(self, provider, model, url, *, route="openai-compatible"):
        profile = ModelProfile(
            url, 128000, temperature=0.5, model_id=model, provider=route, api_key_env="WIKI_P2_SYNTHETIC"
        )
        entry = CatalogEntry(f"{provider}::{model}", model, provider, provider, url, profile)
        self.entries.append(entry)
        return entry

    async def transport(self, request):
        packet = json.loads(request.content)
        self.sent.append((packet["model"], packet["messages"][-1]["content"], packet))
        result = self.handler(request, packet)
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(result)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    def new_writer(self):
        async def sleep(delay):
            self.delays.append(delay)

        return WikiScheduler(
            self.memory.path,
            self.archive,
            self.directory,
            preferences=self.prefs,
            notify=self.notices.append,
            clock=lambda: self.now,
            sleep=sleep,
            transport=httpx.MockTransport(self.transport),
        )

    def command(self, *words):
        text, error = execute_memory_command(self.memory, ["wiki", *words], session_id="ui", wiki=self.writer)
        assert not error, error
        return text

    def on(self, *, grants=True):
        self.command("on")
        if grants:
            for stage in ("digest", "merge"):
                s = self.prefs.selection(self.prefs.settings(), stage).status
                if s.egress == "needed":
                    self.command("allow", stage, s.destination_id)
        self.writer.last_busy = self.now - 601

    def session(self, key="desktop", messages=None, *, append=False, ws="/synthetic/project"):
        stamp = self.now - 2000
        if messages is None:
            messages = [msg("user", key + " owner", stamp), msg("assistant", key + " reply", stamp + 1)]
        store = SessionStore(self.directory / (key + ".json"))
        old = store.load(readonly=True)["messages"] if append and store.exists else []
        store.save({"messages": old + messages}, append_from=len(old))
        self.archive_messages(key, messages, ws)
        return store

    def archive_messages(self, key, messages, ws="/synthetic/project"):
        with closing(SessionRecall(self.archive)) as recall:
            recall.init_db()
            sid = recall.get_or_create_session(key, title="Synthetic " + key, workspace_key=ws, workspace_root=ws)
            for m in messages:
                if m["role"] in ("user", "assistant") and body(m):
                    recall.log_message(sid, m["role"], body(m), timestamp=m["timestamp"])

    def answer(self, request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            ids = re.findall(r"(?m)^\[(u\d+) ", text)
            return {
                "claims": [
                    {"kind": "state", "subject": "Local topic", "text": "Grounded local result", "cites": [i]}
                    for i in ids
                ]
            }
        cid, *rest = re.findall(r"(?m)^(c\d+) \|", text)
        previous = re.search(r"(?m)^(p\d+) \| version (\d+) \|", text)
        written = update(previous[1], int(previous[2]), cid, "updated hidden content") if previous else page(cid)
        operations = [written]
        if rest:
            # The default digest repeats the same synthetic fact for every user message.
            operations.append({"op": "skip", "claims": rest, "reason": "duplicate"})
        return {"operations": operations}

    def run(self, *, manual=False):
        if manual:
            self.command("run")
        # Simulate an admitted scheduled scan without advancing the synthetic billing day.
        self.writer.next_after = 0
        asyncio.run(self.writer.run_idle())

    def rows(self, sql, params=()):
        with closing(sqlite3.connect(self.memory.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql, params)]


@pytest.fixture
def wiki_home(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)
