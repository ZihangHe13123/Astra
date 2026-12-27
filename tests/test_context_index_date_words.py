"""A date word next to a topic ranks records; only a question about the period itself is bounded by it."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from math import sqrt
from types import SimpleNamespace

import pytest

from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.context_index.semantic_reader import SemanticReader
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall

pytestmark = pytest.mark.usefixtures("unhurried_context_readers")

ZONE = timezone(timedelta(hours=8))
FRIDAY = datetime(2026, 10, 16, 15, 30, tzinfo=ZONE)
WORKSPACE = WorkspaceIdentity("local", "", "workshop")

CONTRACT = "租房合同里违约金是两个月房租"
# (days before FRIDAY, text): other subjects of the same days.
TODAY = ((0, "早饭吃了燕麦和鸡蛋"), (0, "把阳台的绿萝换了盆"), (0, "键盘的空格键有点松"), (0, "晚上想看那部纪录片"),
         (0, "电动牙刷充不进电"))
YESTERDAY = ((1, "把书架搬到客厅了"), (1, "晚饭做了番茄炖牛腩"), (1, "给自行车打了气"), (1, "把旧相册扫描完了"))


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    sessions, memory = tmp_path / "sessions.db", MemoryStore(path=tmp_path / "memory.db", core_dir=tmp_path / "core")
    recall = SessionRecall(sessions)
    recall.init_db()

    def at(days):
        return FRIDAY - timedelta(days=days, hours=1)

    def say(*messages, workspace=WORKSPACE.key):
        session = recall.create_session("记录", workspace_key=workspace)
        for index, (days, text) in enumerate(messages):
            message = recall.log_message(session, "user", text)
            with recall._get_conn() as db:
                db.execute("UPDATE messages SET timestamp = ? WHERE id = ?",
                           (at(days).timestamp() + index, message))

    def remember(days, text):
        record = memory.add_record(kind="user_fact", content=text)
        stamp = at(days).isoformat()
        with sqlite3.connect(memory.path) as db:
            db.execute("UPDATE memory_records SET created_at = ?, valid_from = ?, last_confirmed_at = ? WHERE id = ?",
                       (stamp, stamp, stamp, record.record_id))

    def broker(vectors=None):
        return ContextIndexBroker(
            "session", 2000, SessionRecommendationSource(sessions), ActivityRecommendationReader(tmp_path / "absent.db"),
            semantic_reader=SemanticReader(sessions, vectors) if vectors else None, source_deadline_seconds=5.0)

    def ask(question, *, on=None):
        """Text of each recommended row, in order, through a real broker."""
        on = on or broker()
        pack = asyncio.run(on.build(question, "ask-" + question, "current", WORKSPACE, FRIDAY, frozenset(),
                                    memory_path=memory.path))
        assert on.last_trace is not None and not on.last_trace.source_errors
        return [row.description.removeprefix("记录: ") for row in pack.rows]

    yield SimpleNamespace(say=say, remember=remember, ask=ask, broker=broker, sessions=sessions, memory=memory,
                          root=tmp_path)
    recall.close()


@pytest.mark.parametrize("store", ["say", "remember"])
@pytest.mark.parametrize("question", [
    "我要交的那份合同里违约金是多少",
    "我今天要交的那份合同里违约金是多少",
    "这周要交的那份合同里违约金是多少",
    "昨天说的那份合同里违约金是多少",
])
def test_a_date_word_does_not_hide_an_older_record_about_the_topic(world, store, question):
    world.say((20, CONTRACT)) if store == "say" else world.remember(20, CONTRACT)
    assert world.ask(question) == [CONTRACT]


@pytest.mark.parametrize("workspace", [WORKSPACE.key, "elsewhere"])
def test_a_busy_day_does_not_push_the_older_record_out(world, workspace):
    world.say(*TODAY)
    world.say((20, CONTRACT), workspace=workspace)
    assert CONTRACT in world.ask("我今天要交的那份合同里违约金是多少")


def test_an_older_record_found_through_a_date_word_opens(world):
    world.say((20, CONTRACT), (20, "押金是一个月房租"))
    broker = world.broker()
    pack = asyncio.run(broker.build("我今天要交的那份合同里违约金是多少", "open", "current", WORKSPACE, FRIDAY, frozenset()))
    opened = broker.open([pack.rows[0].handle], 1)
    assert CONTRACT in opened and "押金是一个月房租" in opened


@pytest.mark.parametrize("store", ["say", "remember"])
def test_records_from_the_named_period_come_first(world, store):
    notes = [(days, f"会议记录：{topic}") for days, topic in (
        (2, "确认了装修的预算"), (9, "定了新的值班表"), (8, "讨论了仓库搬迁"), (30, "选了年会场地"), (45, "调整了报销流程"))]
    world.say(*notes) if store == "say" else [world.remember(*note) for note in notes]
    rows = world.ask("上周的会议记录")
    assert {row.partition("：")[2] for row in rows[:2]} == {"定了新的值班表", "讨论了仓库搬迁"}


def test_more_older_matches_than_a_pool_holds_do_not_hide_the_period(world):
    world.say(*((40 + index, f"会议记录第{index}次：核对了采购清单里的第{index}项") for index in range(60)))
    world.say((9, "会议记录：定了新的值班表"), workspace="elsewhere")
    for index in range(45):
        world.remember(100 + index, f"会议记录归档在第{index}号柜子")
    world.remember(8, "会议记录改由小周整理")
    assert set(world.ask("上周的会议记录")[:2]) == {"会议记录：定了新的值班表", "会议记录改由小周整理"}


@pytest.mark.parametrize("question", ["昨天我们聊了什么", "What did we do yesterday?"])
def test_a_question_about_the_period_itself_is_answered_only_from_it(world, question):
    world.say(*YESTERDAY)
    world.say(*TODAY, (15, "我们聊了聊旅行 what did we do"), (16, "昨天我们聊了什么"))
    assert sorted(world.ask(question)) == sorted(text for _, text in YESTERDAY)


def test_a_period_question_with_a_general_word_keeps_what_happened_then(world):
    world.say(*YESTERDAY)
    world.say(*((20 + index, f"讨论了{topic}") for index, topic in enumerate(
        ("搬家公司的报价", "孩子的夏令营", "厨房的灯", "保险续费", "露营的装备"))))
    rows = world.ask("昨天我们讨论了什么")
    assert len({text for _, text in YESTERDAY} & set(rows)) >= 2


def test_a_topic_without_any_match_still_abstains_in_a_long_window(world):
    world.say((9, "今天跑了 5 公里"), (8, "把自行车送去修了"), (40, "体检约在下个月"))
    assert world.ask("上周体脂率是多少？") == []


class Encoder:
    """A question about the lease is near the note on moving out early (cosine 0.7), far from the rest."""

    def encode(self, texts):
        return [(1.0, 0.0) if "合同" in text else (0.7, sqrt(0.51)) if "退租" in text else (0.0, 1.0) for text in texts]


@pytest.mark.parametrize("store", ["say", "remember"])
def test_a_date_word_does_not_hide_an_older_record_found_by_meaning(world, monkeypatch, store):
    from agent.runtime.context_index import embedder

    encoder, vectors = Encoder(), world.root / "vectors.db"
    monkeypatch.setattr(embedder, "ready_embedder", lambda: encoder)
    monkeypatch.setattr(embedder, "embedding_identity", lambda: "date-words-test")
    early = "提前退租要赔两个月的钱"
    world.say(*YESTERDAY)
    world.say((20, early)) if store == "say" else world.remember(20, early)
    rebuild_source(world.sessions, vectors, "session", backend=encoder)
    rebuild_source(world.memory.path, vectors, "memory", backend=encoder)
    assert world.ask("我要交的那份合同里违约金是多少", on=world.broker(vectors)) == [early]
    assert world.ask("我今天要交的那份合同里违约金是多少", on=world.broker(vectors)) == [early]
    # What happened then stays next to it: the named day is evidence without a close meaning.
    rows = world.ask("昨天说的那份合同里违约金是多少", on=world.broker(vectors))
    assert early in rows and len({text for _, text in YESTERDAY} & set(rows)) >= 2
    # The period itself still answers a question that names nothing else.
    assert early not in world.ask("昨天我们聊了什么", on=world.broker(vectors))


def test_the_period_record_about_the_topic_precedes_other_events_of_the_period(world, monkeypatch):
    from agent.runtime.context_index import embedder

    class Near(Encoder):
        """Yesterday's other notes are a little like the question; in the same project, they would outrank the match."""

        def encode(self, texts):
            return [(1.0, 0.0) if "合同" in text else (0.7, sqrt(0.51)) if "退租" in text else (0.5, sqrt(0.75))
                    for text in texts]

    encoder, vectors = Near(), world.root / "vectors.db"
    monkeypatch.setattr(embedder, "ready_embedder", lambda: encoder)
    monkeypatch.setattr(embedder, "embedding_identity", lambda: "date-words-test")
    early = "提前退租要赔两个月的钱"
    world.say(*YESTERDAY)
    world.say((1, early), workspace="elsewhere")
    rebuild_source(world.sessions, vectors, "session", backend=encoder)
    assert world.ask("昨天说的那份合同里违约金是多少", on=world.broker(vectors))[0] == early


def test_only_a_question_without_a_topic_is_bounded_by_its_window():
    for question in ("昨天我们聊了什么", "上周我做了什么？", "What did we do yesterday?"):
        plan = plan_query(question, FRIDAY)
        assert plan.window_only and not plan.allows(FRIDAY.timestamp() - 40 * 86400), question
    plan = plan_query("上周的会议记录", FRIDAY)
    old = FRIDAY.timestamp() - 40 * 86400
    assert not plan.window_only and plan.allows(old) and not plan.contains(old)
    assert not plan.allows(FRIDAY.timestamp() + 1)


@pytest.mark.parametrize("phrase,inside", [
    ("今年10月14日", {2}),
    ("26年10月13日到14日", {2, 3}),
    ("两三天前", {2, 3}),
    ("上周一到周三", {9, 10, 11}),
    ("10月14日到现在", {0, 1, 2}),
])
def test_full_date_phrases_filter_the_real_archive(world, phrase, inside):
    notes = [(0, "早饭煎了鸡蛋"), (1, "看完那部纪录片"), (2, "把自行车送去修了"), (3, "讨论了装修的预算"),
             (4, "签收了快递"), (8, "搬了书架"), (9, "拿到了体检报告"), (10, "仓库搬迁推迟了"),
             (11, "采购清单上还缺茶叶"), (12, "整理了相册")]
    world.say(*notes)
    assert set(world.ask(phrase + "我们聊了什么")) == {text for d, text in notes if d in inside}


@pytest.mark.parametrize("query", [
    "2024年12月25日我们聊了什么", "2024-12-25我们聊了什么", "2024年12月25日到12月26日我们聊了什么",
    "2024年12月25日到2024-12-26我们聊了什么", "2024-12-25到26号我们聊了什么",
])
def test_a_date_touching_chinese_words_only_returns_conversations_from_the_named_window(world, query):
    days = (FRIDAY.date() - datetime(2024, 12, 25).date()).days
    world.say((days + 1, "前一天打扫阁楼"), (days, "当天收到了明信片"), (days - 1, "隔天领取了照片"),
              (days - 2, "之后整理资料"), (0, "今天准备搬家"))
    expected = {"当天收到了明信片"}
    if "到" in query:
        expected.add("隔天领取了照片")
    assert set(world.ask(query)) == expected
