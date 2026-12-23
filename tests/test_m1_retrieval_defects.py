"""M1.0 deterministic retrieval defects, checked through real entry points with temporary state.

Fixed vectors exercise production retrieval with predictable similarity.
"""
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context_index import embedder
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.lexical import LexicalQuery
from agent.runtime.context_index.models import ContextIndexPack, ContextIndexRow, SourceResult
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.ranking import render_selection
from agent.runtime.context_index.record_source import RecordSource, _revision
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.context_index.semantic_reader import SemanticReader
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.conversation_branches import branch_scope
from agent.runtime.memory import MemoryStore
from agent.runtime.memory_consolidation import MemoryConsolidator
from agent.runtime.react import ReActAgent
from agent.runtime.session_recall import SessionRecall
from agent.runtime.token_estimator import estimate_value_tokens
from agent.runtime.tools import memory as memory_tools
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry

NOW = datetime(2026, 9, 9, 10, tzinfo=UTC)
WORKSPACE = WorkspaceIdentity("repo", "", "repo")
FIXED = "上周修好了登录页偶尔白屏的问题，原因是缓存没有清理。"


class Directional:
    """The fixed record and any query about 修复 share one direction; other text is orthogonal."""

    def encode(self, texts):
        return [(1.0, 0.0) if "修复" in text or text.startswith("上周修好了") else (0.0, 1.0) for text in texts]


class AbsentActivity:
    def recommend(self, *_args, **_kwargs):
        return SourceResult(availability="absent")


def _dated(path: Path, value: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        for column in ("created_at", "last_confirmed_at", "valid_from"):
            db.execute(f"UPDATE memory_records SET {column}=?", (value,))


@pytest.fixture
def semantic_memory(tmp_path, monkeypatch):
    memory = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    memory.add_record(kind="observation", content=FIXED)
    memory.add_record(kind="observation", content="周末去超市买了牛奶和面包。")
    _dated(memory.path, "2026-09-09T09:00:00+00:00")
    sessions = tmp_path / "sessions.db"
    recall = SessionRecall(sessions)
    recall.init_db()
    recall.close()
    vectors = tmp_path / "vectors.db"
    encoder = Directional()
    monkeypatch.setattr(embedder, "ready_embedder", lambda: encoder)
    rebuild_source(memory.path, vectors, "memory", backend=encoder)
    broker = ContextIndexBroker("session", 900, SessionRecommendationSource(sessions),
                                ActivityRecommendationReader(tmp_path / "absent.db"),
                                semantic_reader=SemanticReader(sessions, vectors), source_deadline_seconds=5.0)
    return SimpleNamespace(memory=memory, broker=broker)


@pytest.mark.parametrize(("query", "shown"), [
    ("查一下之前修复的 bug", True),  # an ordinary English word must not gate a semantic match
    ("查一下之前修复的问题", True),
    ("查一下之前修复的 `bug`", False),  # a quoted literal still has to appear
])
def test_vector_only_memory_survives_selection_in_mixed_language_queries(semantic_memory, query, shown):
    pack = asyncio.run(semantic_memory.broker.build(query, "r-" + query, "current", WORKSPACE, NOW, frozenset(),
                                                    memory_path=semantic_memory.memory.path))
    assert ("白屏" in pack.rendered) is shown, semantic_memory.broker.format_last_trace()


def test_lexical_rows_still_require_the_english_word(semantic_memory, monkeypatch):
    monkeypatch.setattr(embedder, "ready_embedder", lambda: None)
    pack = asyncio.run(semantic_memory.broker.build("查一下之前修复的 bug", "cold", "current", WORKSPACE, NOW,
                                                    frozenset(), memory_path=semantic_memory.memory.path))
    assert "白屏" not in pack.rendered


def _search(store: MemoryStore, query: str) -> dict:
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "s", messages=lambda: [{"role": "user", "content": query}],
                          workspace_key=lambda: "repo")
    return asyncio.run(registry.execute("memory", {"action": "search", "query": query}))


def test_search_reports_an_unreadable_store_instead_of_no_memory(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    store.add_record(kind="observation", content="主力电脑是 MacBook Pro，M3 Max，64GB 内存。")
    assert "MacBook" in str(_search(store, "MacBook 电脑").get("output"))
    store.path.write_bytes(b"not a database " * 512)
    result = _search(store, "MacBook 电脑")
    assert "No saved memory mentions" not in str(result.get("output") or "")
    assert result.get("code") == "memory_unavailable" and result.get("retryable") is True
    assert "database error" in str(result.get("error"))


def test_search_reports_a_timed_out_read(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    store.add_record(kind="observation", content="主力电脑是 MacBook Pro，M3 Max，64GB 内存。")
    with closing(sqlite3.connect(store.path)) as db, db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(memory_records)")]
        copied = ", ".join("lower(hex(randomblob(16)))" if name == "id" else name for name in columns)
        for _ in range(12):  # 4096 rows: far past one progress-handler step
            db.execute(f"INSERT INTO memory_records ({', '.join(columns)}) SELECT {copied} FROM memory_records")
    monkeypatch.setattr(memory_tools, "_SEARCH_READ_MS", 0)
    result = _search(store, "MacBook 电脑")
    assert "No saved memory mentions" not in str(result.get("output") or "")
    assert result.get("code") == "memory_unavailable"
    assert "timed out" in str(result.get("error"))


SGT = "Asia/Singapore"
NEW_YORK = "America/New_York"

# name: (content, valid_until, query whose words the content holds)
SGT_MEMORIES = {
    "day": ("这周工作日午饭都点海南鸡饭。", "2026-12-01", "午饭 海南鸡饭"),
    "moment": ("今天的会议改在三号会议室开。", "2026-12-01T12:00:00+08:00", "会议室 会议"),
    "zulu": ("下午的快递放在前台代收柜。", "2026-12-01T04:00:30Z", "快递 代收柜"),  # 12:00:30 in Singapore
    "naive": ("晚上的羽毛球场地订在体育馆二号场。", "2026-12-01T12:00:00", "羽毛球 体育馆"),  # read in AGENT_TIMEZONE
}
# New York's 2026 clock changes: 03-08 has 23 hours, 11-01 has 25.
DST_MEMORIES = {
    "spring": ("三月第二个周末的露营装备清单放在车库。", "2026-03-08", "露营 车库"),
    "fall": ("十一月第一个周末借给邻居的梯子还没拿回来。", "2026-11-01", "梯子 邻居"),
}


def _expiring(tmp_path, monkeypatch, zone: str, saved: str, memories: dict) -> SimpleNamespace:
    monkeypatch.setenv("AGENT_TIMEZONE", zone)
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    records = {name: (store.add_record(kind="preference", content=content, valid_until=until), query)
               for name, (content, until, query) in memories.items()}
    _dated(store.path, saved)
    return SimpleNamespace(store=store, records=records, monkeypatch=monkeypatch)


def _visible(expiring, at: str) -> dict[str, dict[str, bool]]:
    """Whether each record is in view at ``at`` on every read path."""
    store, now = expiring.store, datetime.fromisoformat(at)
    expiring.monkeypatch.setattr("agent.runtime.memory._now", lambda: now.astimezone(UTC).isoformat())
    index = store.memory_index("")
    seen = {}
    for name, (record, query) in expiring.records.items():
        plan = plan_query(query, now)
        lexical = RecordSource(store.path).recommend(plan, WORKSPACE, frozenset())
        with store.record_store._connection() as db:
            row = db.execute("SELECT * FROM memory_records WHERE id=?", (record.record_id,)).fetchone()
        semantic = SemanticReader._records(store.path, [(record.record_id, 0.99)], {record.record_id: _revision(row)},
                                           plan, WORKSPACE, "s", frozenset(), LexicalQuery.from_text(plan.query))
        recalled = store.record_store.recall(query.split()[-1], now=now.isoformat())
        seen[name] = {
            "index": f"#{record.record_id[:8]}" in index,
            "search": any(item.identity == record.record_id for item in lexical.relevance),
            "vector": any(item.identity == record.record_id for item in semantic),
            "recall": any(item.record_id == record.record_id for item in recalled),
        }
    return seen


def _holding(seen: dict[str, dict[str, bool]]) -> set[str]:
    """Records every path shows; a record only some paths show fails the comparison."""
    for name, paths in seen.items():
        assert len(set(paths.values())) == 1, (name, seen)
    return {name for name, paths in seen.items() if all(paths.values())}


@pytest.mark.parametrize(("at", "holding"), [
    ("2026-12-01T11:59:00+08:00", {"day", "moment", "zulu", "naive"}),
    ("2026-12-01T11:59:59+08:00", {"day", "moment", "zulu", "naive"}),
    ("2026-12-01T12:00:00+08:00", {"day", "zulu"}),  # the end instant itself no longer holds
    ("2026-12-01T12:00:29+08:00", {"day", "zulu"}),
    ("2026-12-01T12:00:30+08:00", {"day"}),          # seconds and the Z offset count
    ("2026-12-01T12:01:00+08:00", {"day"}),          # a timestamp keeps its precision
    ("2026-12-01T23:59:00+08:00", {"day"}),          # a bare date holds through the local day
    ("2026-12-01T23:59:59+08:00", {"day"}),
    ("2026-12-02T00:00:00+08:00", set()),            # and ends at local midnight
    ("2026-12-02T00:01:00+08:00", set()),
])
def test_every_read_path_applies_one_expiry_rule(tmp_path, monkeypatch, at, holding):
    memories = _expiring(tmp_path, monkeypatch, SGT, "2026-11-20T00:00:00+00:00", SGT_MEMORIES)
    assert _holding(_visible(memories, at)) == holding


@pytest.mark.parametrize(("at", "holding"), [
    ("2026-03-08T23:59:59-04:00", {"spring", "fall"}),  # the 23-hour day still lasts to local midnight
    ("2026-03-09T00:00:00-04:00", {"fall"}),
    ("2026-03-09T00:30:00-04:00", {"fall"}),            # a fixed 24 hours would hold until 01:00
    ("2026-11-01T23:30:00-05:00", {"fall"}),            # a fixed 24 hours would have ended at 23:00
    ("2026-11-02T00:00:00-05:00", set()),
])
def test_bare_dates_end_at_local_midnight_across_clock_changes(tmp_path, monkeypatch, at, holding):
    memories = _expiring(tmp_path, monkeypatch, NEW_YORK, "2026-01-05T00:00:00+00:00", DST_MEMORIES)
    assert _holding(_visible(memories, at)) == holding


def _holds_in_fresh_process(cases: list[tuple[str, str]], **env: str) -> list[bool]:
    """``holds_at`` in an interpreter whose process time zone differs from the test runner's."""
    import os
    import subprocess
    import sys
    probe = (
        "import json, sys\n"
        "from datetime import datetime\n"
        "from agent.runtime.memory_records import holds_at\n"
        "print(json.dumps([holds_at(value, datetime.fromisoformat(at).timestamp())\n"
        "                  for value, at in json.loads(sys.argv[1])]))\n"
    )
    environment = {key: value for key, value in os.environ.items() if key != "AGENT_TIMEZONE"} | env
    result = subprocess.run([sys.executable, "-c", probe, json.dumps(cases)], env=environment, capture_output=True,
                            text=True, cwd=Path(__file__).resolve().parents[1], check=True)
    return json.loads(result.stdout)


@pytest.mark.skipif(os.name == "nt", reason="TZ selects the system zone only on POSIX hosts")
def test_without_agent_timezone_bare_values_use_the_system_zone():
    cases = [
        ("2026-12-01", "2026-12-01T23:59:00-05:00"), ("2026-12-01", "2026-12-02T00:00:00-05:00"),
        ("2026-03-08", "2026-03-08T23:59:59-04:00"), ("2026-03-08", "2026-03-09T00:00:00-04:00"),
        ("2026-11-01", "2026-11-01T23:30:00-05:00"), ("2026-11-01", "2026-11-02T00:00:00-05:00"),
        ("2026-12-01T12:00:00", "2026-12-01T11:59:59-05:00"), ("2026-12-01T12:00:00", "2026-12-01T12:00:00-05:00"),
    ]
    expected = [True, False] * 4
    assert _holds_in_fresh_process(cases, TZ=NEW_YORK) == expected
    assert _holds_in_fresh_process(cases, TZ=NEW_YORK, AGENT_TIMEZONE="Not/AZone") == expected  # invalid: system zone


def test_agent_timezone_wins_over_the_system_zone():
    cases = [
        ("2026-12-01", "2026-12-01T23:59:59+08:00"), ("2026-12-01", "2026-12-02T00:00:00+08:00"),
        ("2026-12-01T12:00:00", "2026-12-01T11:59:59+08:00"), ("2026-12-01T12:00:00", "2026-12-01T12:00:00+08:00"),
    ]
    assert _holds_in_fresh_process(cases, TZ=NEW_YORK, AGENT_TIMEZONE=SGT) == [True, False, True, False]


def _expired_after(memories, steps: list[str]) -> list[set[str]]:
    consolidator = MemoryConsolidator(memories.store.record_store)
    expired = []
    for now in steps:
        consolidator.expire_stale(now=now)
        expired.append({name for name, (record, _query) in memories.records.items()
                        if memories.store.record_store.get(record.record_id).status == "expired"})
    return expired


def test_maintenance_expires_on_the_same_boundaries(tmp_path, monkeypatch):
    memories = _expiring(tmp_path, monkeypatch, SGT, "2026-11-20T00:00:00+00:00", SGT_MEMORIES)
    steps = ["2026-12-01T11:59:59+08:00", "2026-12-01T12:00:00+08:00", "2026-12-01T12:00:29+08:00",
             "2026-12-01T12:00:30+08:00", "2026-12-01T23:59:59+08:00", "2026-12-02T00:00:00+08:00"]
    assert _expired_after(memories, steps) == [
        set(), {"moment", "naive"}, {"moment", "naive"},
        {"moment", "naive", "zulu"}, {"moment", "naive", "zulu"}, {"moment", "naive", "zulu", "day"},
    ]


def test_maintenance_follows_local_midnight_across_clock_changes(tmp_path, monkeypatch):
    memories = _expiring(tmp_path, monkeypatch, NEW_YORK, "2026-01-05T00:00:00+00:00", DST_MEMORIES)
    steps = ["2026-03-08T23:59:59-04:00", "2026-03-09T00:00:00-04:00",
             "2026-11-01T23:30:00-05:00", "2026-11-02T00:00:00-05:00"]
    assert _expired_after(memories, steps) == [set(), {"spring"}, {"spring"}, {"spring", "fall"}]


TEXT = "unique branch turn about the embedding worker idle timeout"


def _archive(tmp_path, older: str, current: str) -> Path:
    """An older conversation, and the live one holding the message the backend just logged."""
    database = tmp_path / "sessions.db"
    recall = SessionRecall(database)
    recall.init_db()
    recall.log_message(recall.create_session("Older useful title"), "user", older)
    recall.log_message(recall.get_or_create_session("conversation", title="Current live title"), "user", current)
    recall.close()
    return database


def _on_branch(broker: ContextIndexBroker, query: str, tmp_path) -> tuple[ContextIndexPack, set[tuple[str, ...]]]:
    """Build for a branch scope of "conversation"; return the pack and the older title's channels."""
    # A second later: on Windows the clock can still read the tick of the messages just written.
    now = datetime.now().astimezone() + timedelta(seconds=1)
    pack = asyncio.run(broker.build(query, request_id="branch", session_id=branch_scope(tmp_path / "c.json", "a" * 32),
                                    workspace=WORKSPACE, now=now,
                                    active_fingerprints=frozenset(), archive_session_key="conversation"))
    trace = broker.last_trace
    assert trace is not None
    return pack, {row.channels for row in trace.displayed if "Older useful title" in row.description}


def _lexical_broker(database: Path) -> ContextIndexBroker:
    return ContextIndexBroker(mode="session", char_budget=900, session_source=SessionRecommendationSource(database),
                              activity_source=AbsentActivity(), source_deadline_seconds=5.0)


def test_branch_turn_does_not_recommend_its_own_message_lexically(tmp_path):
    pack, older = _on_branch(_lexical_broker(_archive(tmp_path, TEXT, TEXT)), TEXT, tmp_path)
    assert older == {("session-lexical",)}
    assert "Current live title" not in pack.rendered


def test_branch_turn_keeps_its_own_conversation_out_of_recent(tmp_path):
    query = "最近都聊了些什么"
    pack, older = _on_branch(_lexical_broker(_archive(tmp_path, "周末整理了书架和旧照片。", query)), query, tmp_path)
    assert older == {("session-recent",)}
    assert "Current live title" not in pack.rendered


class Paired:
    """The query and the older English answer share one direction; other text is orthogonal."""

    def encode(self, texts):
        return [(1.0, 0.0) if "嵌入进程" in text or "embedding worker" in text else (0.0, 1.0) for text in texts]


def test_branch_turn_does_not_recommend_its_own_message_semantically(tmp_path, monkeypatch):
    # The vector channel already drops text identical to the query (semantic_reader.py:84), so this
    # guards the new key on that channel; it fails before the fix only because build() lacks the key.
    query = "嵌入进程空闲多久会自动退出"
    sessions = _archive(tmp_path, "The embedding worker shuts itself down after ten idle minutes.", query)
    vectors = tmp_path / "vectors.db"
    encoder = Paired()
    monkeypatch.setattr(embedder, "ready_embedder", lambda: encoder)
    rebuild_source(sessions, vectors, "session", backend=encoder)
    broker = ContextIndexBroker(mode="session", char_budget=900, session_source=SessionRecommendationSource(sessions),
                                activity_source=AbsentActivity(), semantic_reader=SemanticReader(sessions, vectors),
                                source_deadline_seconds=5.0)
    pack, older = _on_branch(broker, query, tmp_path)
    assert broker.last_trace is not None and broker.last_trace.semantic_status.get("session") == "available"
    assert older == {("session-vector",)}
    assert "Current live title" not in pack.rendered


class RecordingBroker:
    mode = "session"
    native_memory = True

    def __init__(self):
        self.calls = []

    async def build(self, user_text, **kwargs):
        self.calls.append(kwargs)
        return ContextIndexPack(request_id=kwargs["request_id"], rendered="")

    def complete_request(self, request_id):
        pass

    def mark_submitted(self, messages):
        pass

    def end_session(self):
        pass


class DoneLLM:
    async def chat_stream(self, messages, tools, **kwargs):
        yield {"type": "done", "content": "ok", "usage": None}


def test_react_names_the_archive_conversation_the_backend_logs_under(tmp_path):
    broker = RecordingBroker()
    agent = ReActAgent("agent", DoneLLM(), ToolRegistry(), system_prompt="s", max_iterations=1,
                       context_index_broker=broker)
    path = tmp_path / "session_20000101_000000_12345.json"
    agent.context.set_session(str(path))
    asyncio.run(agent.reply(Msg(content=[ContentBlock.text("hello there, about the archive key")])))
    assert broker.calls and broker.calls[0]["archive_session_key"] == path.stem


ASCII = "Configured the shared embedding worker idle timeout and documented the restart path for the desktop backend " * 3
CJK = "我们之前讨论过记忆整合模型的选择以及发送到非本地目的地之前需要的同意流程，并确认了桌面设置中的开关位置" * 4


def _rows(text: str, count: int = 4):
    now = datetime.now().astimezone()
    return now, [ContextIndexRow(handle=f"ctx:s:{i:04x}", source="session", slot=f"R{i + 1}",
                                 description=text[:240], reason="related", project_label="astra-master",
                                 timestamp=now.timestamp()) for i in range(count)]


@pytest.mark.parametrize(("text", "budget"), [(ASCII, 900), (CJK, 900), (CJK, 2000)])
def test_every_selected_row_fits_before_any_is_lengthened(text, budget):
    now, rows = _rows(text)
    omissions: dict[str, tuple[str, ...]] = {}
    output, visible = render_selection(rows, now, budget, omissions=omissions)
    assert [row.slot for row in visible] == ["R1", "R2", "R3", "R4"] and not omissions
    assert len(output) <= budget and estimate_value_tokens(output) <= 500
    assert all(len(row.description) >= 64 and row.description in output for row in visible)


def test_rows_drop_from_the_lowest_rank_only_when_the_floor_does_not_fit():
    now, rows = _rows(ASCII, 6)
    omissions: dict[str, tuple[str, ...]] = {}
    output, visible = render_selection(rows, now, 400, omissions=omissions)
    kept = [row.slot for row in visible]
    assert kept == [f"R{i}" for i in range(1, len(kept) + 1)] and 0 < len(kept) < 6
    assert set(omissions) == {f"R{i}" for i in range(len(kept) + 1, 7)}
    assert len(output) <= 400 and json.dumps(omissions)
