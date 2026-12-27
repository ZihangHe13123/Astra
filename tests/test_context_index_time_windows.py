"""Relative dates in a question become a calendar window instead of search words."""

from datetime import datetime, timedelta, timezone

import pytest

from agent.runtime.context_index.lexical import LexicalQuery
from agent.runtime.context_index.models import SourceResult
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.selection import select_rows
from tests.test_context_index_native import candidate

ZONE = timezone(timedelta(hours=8))
FRIDAY = datetime(2026, 10, 16, 15, 30, tzinfo=ZONE)


def _day(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZONE).timestamp()


@pytest.mark.parametrize("question,phrase,start,end", [
    ("上周体重是多少？", "上周", "2026-10-05", "2026-10-12"),
    ("上个星期三开会说了什么", "上个星期三", "2026-10-07", "2026-10-08"),
    ("三天前我去做了什么？", "三天前", "2026-10-13", "2026-10-14"),
    ("大前天吃了什么", "大前天", "2026-10-13", "2026-10-14"),
    ("两周前称的体重是多少？", "两周前", "2026-09-28", "2026-10-05"),
    ("这周跑了几次", "这周", "2026-10-12", None),
    ("本周一共跑了几次", "本周", "2026-10-12", None),
    ("Astra今年10月10日的提交", "今年10月10日", "2026-10-10", "2026-10-11"),
    ("上个月的房租交了吗", "上个月", "2026-09-01", "2026-10-01"),
    ("二十天前的事", "二十天前", "2026-09-26", "2026-09-27"),
    ("9月27号那天下雨吗", "9月27号", "2026-09-27", "2026-09-28"),
    ("12月31号的计划", "12月31号", "2025-12-31", "2026-01-01"),
    ("How much did I weigh last week?", "last week", "2026-10-05", "2026-10-12"),
    ("What did we decide on Sep 27?", "Sep 27", "2026-09-27", "2026-09-28"),
    ("What happened 3 days ago?", "3 days ago", "2026-10-13", "2026-10-14"),
])
def test_relative_dates_become_calendar_windows_and_leave_the_search_words(question, phrase, start, end):
    plan = plan_query(question, FRIDAY)
    assert plan.intent == "temporal" and plan.include_recent
    assert (plan.time_start, plan.time_end) == (_day(start), _day(end) if end else 0.0)
    assert phrase not in plan.query and plan.original == question


@pytest.mark.parametrize("topic", ["日程", "日报", "日志", "日历", "日均开销", "天气", "二手书", "一条也没收到"])
def test_week_prefix_keeps_topic_words_that_begin_with_a_weekday_character(topic):
    plan = plan_query("本周" + topic, FRIDAY)
    assert (plan.time_start, plan.time_end) == (_day("2026-10-12"), 0)
    assert plan.query.strip() == topic
    sunday = plan_query("上周日的" + topic, FRIDAY)
    assert (sunday.time_start, sunday.time_end) == (_day("2026-10-11"), _day("2026-10-12"))
    assert sunday.query.strip() == "的" + topic


def test_a_past_week_runs_until_now_and_its_words_are_not_required():
    plan = plan_query("最近一周我一共跑了多少公里？", FRIDAY)
    assert plan.time_start == (FRIDAY - timedelta(days=7)).timestamp() and not plan.time_end
    assert LexicalQuery.from_text(plan.query).terms == ("公里",)


@pytest.mark.parametrize("question", [
    "晚上周末去哪玩", "早上月饼还有吗", "may 5 people come?", "基本周报", "日本周边", "版本周报", "ID26年10月1日",
])
def test_words_that_only_contain_a_date_are_not_windows(question):
    plan = plan_query(question, FRIDAY)
    assert plan.intent != "temporal" and not (plan.time_start or plan.time_end)
    assert plan.query == question


def test_a_named_topic_with_no_match_in_a_long_window_abstains_instead_of_filling_with_recent_items():
    last_week = _day("2026-10-07")
    run = candidate("run", "今天跑了 5 公里", timestamp=last_week)
    unrelated = SourceResult("available", recency=(run,))
    named = plan_query("上周体脂率是多少？", FRIDAY)
    assert select_rows(unrelated, SourceResult("absent"), named) == ()
    # A question about the period itself still gets what happened then.
    assert [row.identity for row in select_rows(unrelated, SourceResult("absent"), plan_query("上周我做了什么？", FRIDAY))] == ["run"]
    # So does a named topic that matched there.
    weight = candidate("weight", "上周称体重 71.6 公斤", timestamp=last_week)
    matched = SourceResult("available", relevance=(weight,), recency=(run,))
    assert {row.identity for row in select_rows(matched, SourceResult("absent"), named)} == {"weight", "run"}


@pytest.mark.parametrize(("phrase", "start", "end"), [
    ("2024年12月25日", "2024-12-25", "2024-12-26"),
    ("今年12月20日", "2026-12-20", "2026-12-21"),
    ("去年12月20号", "2025-12-20", "2025-12-21"),
    ("前年 2 月 29 日", "2024-02-29", "2024-03-01"),
    ("去年12月31日到今年1月2日", "2025-12-31", "2026-01-03"),
    ("25年12月31日至26年1月2号", "2025-12-31", "2026-01-03"),
    ("99年12月31日至00年1月2号", "1999-12-31", "2000-01-03"),
    ("两三天前", "2026-12-23", "2026-12-25"),
    ("三四天之前", "2026-12-22", "2026-12-24"),
    ("上周一到周三", "2026-12-14", "2026-12-17"),
    ("上个星期三至星期天", "2026-12-16", "2026-12-21"),
    ("上周五至本周一", "2026-12-18", "2026-12-22"),
    ("2024年2月29号", "2024-02-29", "2024-03-01"),
    ("上上周", "2026-12-07", "2026-12-14"),
    ("上上个星期日", "2026-12-13", "2026-12-14"),
    ("上个月25号", "2026-11-25", "2026-11-26"),
    ("上月1日", "2026-11-01", "2026-11-02"),
    ("5月3日到5月8日", "2026-05-03", "2026-05-09"),
    ("5月3日至8号", "2026-05-03", "2026-05-09"),
    ("5月3日—8日", "2026-05-03", "2026-05-09"),
    ("5月3日 ~ 5月8号", "2026-05-03", "2026-05-09"),
    ("上个月25号到28号", "2026-11-25", "2026-11-29"),
    ("上上月25日到11月2号", "2026-10-25", "2026-11-03"),
    ("2024年12月25日到2024-12-26", "2024-12-25", "2024-12-27"),
    ("2024-12-25至2024年12月26日", "2024-12-25", "2024-12-27"),
    ("2024-12-25到27号", "2024-12-25", "2024-12-28"),
    ("2024年12月31日到1月2日", "2024-12-31", "2025-01-03"),
    ("12月30日到1月2日", "2025-12-30", "2026-01-03"),
    ("2026-12-20", "2026-12-20", "2026-12-21"),
    ("2026-12-19到2026-12-20", "2026-12-19", "2026-12-21"),
])
def test_named_dates_have_complete_local_windows_and_no_leftover_date_terms(phrase, start, end):
    now = datetime(2026, 12, 26, 15, 30, tzinfo=ZONE)
    plan = plan_query(f"{phrase}我们聊了什么", now)
    assert (plan.time_start, plan.time_end) == (_day(start), _day(end))
    assert plan.window_only and plan.intent == "temporal"
    assert not plan.allows(_day(start) - 0.001) and plan.allows(_day(start))
    assert plan.allows(_day(end) - 0.001) and not plan.allows(_day(end))
    dated = plan_query(f"查看{phrase}的会议记录", now)
    assert dated.dated_topic and "会议记录" in dated.query and phrase not in dated.query
    assert dated.allows(_day(start) - 1)


@pytest.mark.parametrize("text", [
    "2023年2月29日", "2024年13月1日", "上个月31号", "5月3日到5月32日", "5月8日至3号",
    "5月8日—5月3日", "上个月25号到31号", "2023年2月29日到2023-03-01", "2024-12-26到2024年12月25日",
    "batch2026-10-12b", "2026-12-201", "12024年12月25日", "9999-12-31",
    "今年2月29日", "99年2月29日", "上周五到周一", "202年12月25日",
])
def test_invalid_dates_do_not_silently_filter_to_another_day_or_month(text):
    plan = plan_query(text, FRIDAY)
    assert not plan.time_start and not plan.time_end
    assert text in plan.query


@pytest.mark.parametrize("phrase,start", [
    ("5月3日到现在", "2026-05-03"),
    ("从5月3号至今", "2026-05-03"),
    ("上个月到现在", "2026-09-01"),
    ("上周一至今", "2026-10-05"),
    ("2025-12-31至目前", "2025-12-31"),
])
def test_through_now_consumes_the_whole_range_and_includes_the_cutoff(phrase, start):
    plan = plan_query(f"{phrase}我们聊了什么", FRIDAY)
    assert (plan.time_start, plan.time_end) == (_day(start), 0)
    assert plan.window_only and not plan.allows(_day(start) - .001) and plan.allows(_day(start))
    assert plan.allows(FRIDAY.timestamp()) and not plan.allows(FRIDAY.timestamp() + .001)
    topic = plan_query(phrase + "的会议记录", FRIDAY)
    assert topic.dated_topic and topic.query.strip() == "的会议记录"
