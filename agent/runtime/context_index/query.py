"""Bounded, deterministic task queries. No model, service, or extra dependency."""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

_TRIVIAL = frozenset(
    {
        "好",
        "好的",
        "行",
        "可以",
        "收到",
        "明白",
        "谢谢",
        "你好",
        "您好",
        "ok",
        "okay",
        "thanks",
        "thank you",
        "hi",
        "hello",
    }
)
# Match whole greetings only; particles are bounded to one explicit character.
# A greeting followed by a request must remain eligible for recall.
_GREETING = re.compile(
    r"(?:你好|您好|早上好|上午好|中午好|下午好|晚上好|早安|午安|晚安)[呀啊]?"
    r"|(?:hi|hello|good\s+(?:morning|afternoon|evening|night))",
    re.I,
)
# Whole, unambiguous arithmetic only. Bare dates, versions and substantive
# questions containing an expression must still be eligible for recall.
_ARITHMETIC = re.compile(r"\d+(?:\.\d+)?(?:\s*[+*×÷]\s*\d+(?:\.\d+)?)+")
_RESUME = re.compile(r"继续|接着|恢复|上次做到|进度|\b(?:continue|resume|progress)\b", re.I)
_HISTORY = re.compile(r"记得|之前|上次|以前|曾经|历史|\b(?:remember|previous|history|last time)\b", re.I)
_PREFERENCE = re.compile(r"偏好|习惯|喜欢|讨厌|\b(?:prefer|preference|habit)\b", re.I)
_RECENT = re.compile(r"最近|刚才|刚刚|\b(?:recent|recently|latest|just now)\b", re.I)


DEFAULT_MAX_ITEMS = 4
_SEARCH_STOP = frozenset({
    "the", "and", "for", "this", "that", "with", "from", "what", "how",
    "continue", "resume", "previous", "yesterday", "today", "remember",
    "之前", "上次", "继续", "一下", "这个", "那个", "什么", "怎么", "如何",
    "昨天", "今天", "前天", "最近", "刚才", "记得",
})
ENGLISH_STOPWORDS = frozenset("""
    a an the
    i me my mine myself you your yours yourself yourselves he him his himself
    she her hers herself it its itself we us our ours ourselves they them their theirs themselves
    am is are was were be been being do does did doing done have has had having
    can could may might must shall should will would
    about above across after against along among around as at before behind below beneath
    beside between beyond by despite down during except for from in inside into near of off
    on onto out outside over past per since through throughout till to toward under until up upon
    via with within without
    although and because but if nor or so than though unless whereas while yet
    how what whatever when whenever where wherever whether which whichever who whoever whom whose why
    any both each either every neither no some such that these this those
    please
""".split())
_CJK_PHRASE_STOP = {term for term in _SEARCH_STOP if "\u3400" <= term[0] <= "\u9fff"} | {
    "帮我", "帮忙", "请问", "麻烦", "看看", "目前", "现在"}
_CJK_SEARCH_STOP = re.compile("|".join(sorted(_CJK_PHRASE_STOP, key=lambda term: (-len(term), term))))
# Once runs split into words, a common word alone would match most history.
_CJK_WORD_STOP = re.compile("|".join(sorted(_CJK_PHRASE_STOP | {
    "多少", "为什么", "怎么样", "怎么办", "觉得", "知道", "可以", "需要", "应该", "问题", "时候",
    "东西", "事情", "怎样", "一些", "有点", "有些", "可能", "已经", "然后", "因为", "所以", "但是",
    "如果", "或者", "就是", "只是", "自己", "大家", "一起", "告诉", "其实", "真的", "具体", "情况",
    "感觉", "好像", "一直", "刚刚", "一共", "总共",
    # Question words about time leave a stray character (哪天 → 天) when split.
    "哪天", "哪几天", "哪一天", "几天", "几号", "几点", "几月", "多久",
    # A second relative date stays in the query; the window holds the first.
    # Not 上周 or 上星期: they occur inside 晚上周末 and 早上星期一.
    "这周", "本周", "上个月", "这个月", "本月", "前几天"}, key=lambda term: (-len(term), term))))
# Particles, pronouns, copulas and question words join the words of a question
# rather than form them. Splitting there keeps a two-character word such as
# 牙医 or 车位 whole instead of cutting grams across the boundary (牙医是, 位在哪).
# Characters that commonly start or end content words (都, 就, 有, 更, 太) stay.
_CJK_FUNCTION = re.compile("[的了吗呢啊呀嘛哦啦是哪谁啥几么我你他她它们在还和与跟或也又再很最被把给让这那个不没]")


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_COUNT = r"(\d{1,2}|[一二两三四五六七八九十]{1,3})"
# 晚上周末 and 早上月初 are not 上周 / 上月.
_LAST = r"(?<![早晚马路身线网楼桌手上])上上?(?:个)?"
# Keep the end of 基本、版本、日本 attached to the word before 周 or 月.
_THIS = r"(?:这|(?<![基版日])本)(?:个)?"
_WEEK = r"(?:周|星期|礼拜)"
# In 本周日程 or 这周天气 the week is the window, and 日程 or 天气 is the topic.
_WEEKDAY = r"(?:一(?!共|起|直|条|次|笔|份)|二(?!手)|[三四五六]|日(?!程|报|志|历|常|期|均)|天(?!气|数))"
_WEEK_END = re.compile(rf"({_LAST}|{_THIS})?{_WEEK}({_WEEKDAY})")
# ASCII identifiers and longer numbers are not dates. Chinese prose can
# immediately precede or follow a date without a word boundary.
_ISO_DATE = re.compile(r"(?<![A-Za-z0-9_])\d{4}-\d{2}-\d{2}(?![A-Za-z0-9_])")
_DAY = re.compile(r"(\d{1,2})\s*[日号]")
# A range may mix notation (2024-12-25到26号). A bare day is valid
# only after the range separator, where its month has already been named.
_CALENDAR_DATE = re.compile(
    rf"(?P<iso>{_ISO_DATE.pattern})|(?<![\d年])(?:({_LAST})|"
    rf"(?:((?<![A-Za-z_])(?:\d{{4}}|\d{{2}})|[今去前])\s*年\s*)?(\d{{1,2}}))\s*月\s*{_DAY.pattern}"
)
_RANGE_SEPARATOR = re.compile(r"\s*[-到至–—~～]\s*")
_THROUGH_NOW = re.compile(r"\s*(?:到|至)\s*(?:现在|目前|今天|今(?!年))")
# Capitalized only: "may 5 people" is not a date.
_EN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_EN_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _count(text: str) -> int:
    if text.isdigit():
        return int(text)
    tens, ten, ones = text.partition("十")
    if not ten:
        return _CN_DIGITS.get(text, 0)
    return _CN_DIGITS.get(tens, 1 if not tens else 0) * 10 + _CN_DIGITS.get(ones, 0)


def _months_back(day: datetime, count: int) -> datetime:
    index = day.year * 12 + day.month - 1 - count
    return day.replace(year=index // 12, month=index % 12 + 1, day=1)


def _calendar_day(match: re.Match[str], today: datetime, first: datetime | None = None) -> datetime:
    iso, prior, year, m, d = match.groups()
    if iso:
        return datetime.fromisoformat(iso).replace(tzinfo=today.tzinfo)
    if prior:
        return _months_back(today, 2 if prior.startswith("上上") else 1).replace(day=int(d))
    if year in ("今", "去", "前"):
        y = today.year - "今去前".index(year)
    elif year:
        # Use the standard %y interpretation (1969–2068), including ranges crossing 2000.
        y = datetime.strptime(year, "%y").year if len(year) == 2 else int(year)
    elif first:
        y = first.year + int(int(m) < first.month)
    else:
        y = today.year - int((int(m), int(d)) > (today.month, today.day))
    return today.replace(year=y, month=int(m), day=int(d))


def _apply_window(text: str, first: datetime, end: datetime | None,
                  span: tuple[int, int], between: str = "") -> tuple[float, float, str]:
    left, right = span
    if through := _THROUGH_NOW.match(text, right):
        end, right = None, through.end()
    if text[:left].strip() in {"从", "自"}:
        left = 0
    return first.timestamp(), end.timestamp() if end else 0.0, " ".join((text[:left], between, text[right:]))


def _relative_window(text: str, now: datetime) -> tuple[datetime, datetime | None, tuple[int, int]] | None:
    """Calendar window for a relative date or English month-day, and the phrase's span.

    Weeks start on Monday. ``None`` as the end means "until now".
    """
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    month = day.replace(day=1)

    def on(value: datetime, match: re.Match[str]) -> tuple[datetime, datetime, tuple[int, int]]:
        return value, value + timedelta(days=1), match.span()

    if match := re.search(r"\b(" + "|".join(_EN_MONTHS) + r")[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", text):
        number = _EN_MONTHS.index(match.group(1)) + 1
        try:
            date = day.replace(month=number, day=int(match.group(2)))
            # A month-day later than today means last year's.
            return on(date if date <= day else date.replace(year=date.year - 1), match)
        except ValueError:
            return None
    if match := re.search(r"大前天", text):
        return on(day - timedelta(days=3), match)
    if match := re.search(_COUNT + r"\s*天(?:之)?前", text) or re.search(r"\b(\d{1,2}) days? ago\b", text, re.I):
        count = match[1]
        if len(count) == 2 and all(c in _CN_DIGITS for c in count):
            near, far = (_CN_DIGITS[c] for c in count)
            if far == near + 1:
                return day - timedelta(days=far), day - timedelta(days=near - 1), match.span()
            return None
        return on(day - timedelta(days=_count(count)), match)
    if match := re.search(rf"({_LAST}|{_THIS}){_WEEK}({_WEEKDAY})?", text):
        def week_start(prefix: str) -> datetime:
            return week - timedelta(weeks=prefix.count("上"))

        def weekday(name: str) -> timedelta:
            return timedelta(days="一二三四五六日".index(name.replace("天", "日")))

        start = week_start(match[1])
        if not match[2]:
            return start, None if start == week else start + timedelta(weeks=1), match.span()
        first = start + weekday(match[2])
        if separator := _RANGE_SEPARATOR.match(text, match.end()):
            if other := _WEEK_END.match(text, separator.end()):
                last = (week_start(other[1]) if other[1] else start) + weekday(other[2])
                if last < first:
                    return None
                return first, last + timedelta(days=1), (match.start(), other.end())
        return on(first, match)
    if match := re.search(r"\blast (" + "|".join(_EN_DAYS) + r")\b", text, re.I):
        return on(week - timedelta(days=7) + timedelta(days=_EN_DAYS.index(match.group(1).lower())), match)
    if match := re.search(_COUNT + r"\s*(?:个)?" + _WEEK + r"(?:之)?前", text) or re.search(
            r"\b(\d{1,2}) weeks? ago\b", text, re.I):
        start = week - timedelta(days=7 * _count(match.group(1)))
        return start, start + timedelta(days=7), match.span()
    if match := re.search(r"\blast week\b", text, re.I):
        return week - timedelta(days=7), week, match.span()
    if match := re.search(r"\bthis week\b", text, re.I):
        return week, None, match.span()
    if match := re.search(_COUNT + r"\s*个月(?:之)?前", text) or re.search(r"\b(\d{1,2}) months? ago\b", text, re.I):
        count = _count(match.group(1))
        return _months_back(month, count), _months_back(month, count - 1), match.span()
    if match := re.search(_LAST + "月", text):
        count = 2 if match[0].startswith("上上") else 1
        return _months_back(month, count), _months_back(month, count - 1), match.span()
    if match := re.search(r"\blast month\b", text, re.I):
        return _months_back(month, 1), month, match.span()
    if match := re.search(_THIS + r"月|\bthis month\b", text, re.I):
        return month, None, match.span()
    if match := re.search(r"前几天|几天(?:之)?前|\b(?:a )?few days ago\b", text, re.I):
        return day - timedelta(days=7), day, match.span()
    if match := re.search(r"最近一周|过去一周|近七天|\bpast week\b|\blast 7 days\b", text, re.I):
        return now - timedelta(days=7), None, match.span()
    if match := re.search(r"(?:最近|过去|近)(?:一个月|30\s*天|三十天)|\bpast month\b|\blast 30 days\b", text, re.I):
        return now - timedelta(days=30), None, match.span()
    return None


@dataclass(frozen=True)
class QueryPlan:
    query: str
    original: str
    intent: str
    should_recall: bool
    include_recent: bool
    cutoff: float
    time_start: float = 0.0
    time_end: float = 0.0
    max_items: int = DEFAULT_MAX_ITEMS
    message_id: int | None = None
    # The question names nothing but its date (昨天我们聊了什么), so the window bounds every
    # read. Next to a topic a date often describes something else (今天要交的合同), so the
    # window only puts its records first.
    window_only: bool = False

    @property
    def dated_topic(self) -> bool:
        return bool(self.time_start or self.time_end) and not self.window_only

    def contains(self, timestamp: float) -> bool:
        return self.time_start <= timestamp <= self.cutoff and (not self.time_end or timestamp < self.time_end)

    def allows(self, timestamp: float) -> bool:
        return self.contains(timestamp) if self.window_only else timestamp <= self.cutoff


def text_features(text: str) -> frozenset[str]:
    value = unicodedata.normalize("NFKC", str(text)[:6000]).casefold()
    words = set(re.findall(r"[a-z0-9][a-z0-9_.-]{1,}", value))
    for run in re.findall(r"[\u3400-\u9fff]{2,}", value):
        words.update(run[i : i + 2] for i in range(len(run) - 1))
    return frozenset(
        words - {"the", "and", "for", "this", "that", "with", "from", "之前", "上次", "继续", "一下", "这个", "什么"}
    )


def retrieval_terms(text: str, *, word_split: bool = True, english_stopwords: bool | None = None) -> tuple[str, ...]:
    """Bounded Unicode terms, including CJK phrases without a tokenizer package.

    ``word_split`` splits CJK runs at function characters, which leaves
    two-character words; only sources with a pair index can look those up
    without scanning.
    """
    value = unicodedata.normalize("NFKC", str(text)[:900]).casefold()
    # Split conversational phrases before generating character terms. Removing
    # only final stop terms leaves spurious boundary grams such as "个报".
    value = (_CJK_WORD_STOP if word_split else _CJK_SEARCH_STOP).sub(" ", value)
    terms = []
    tokens = []
    for token in re.findall(r"[a-z0-9][a-z0-9_.-]*|[\u3400-\u9fff]+", value):
        pieces = _CJK_FUNCTION.split(token) if word_split else [token]
        # A lone character left between function words is not a search term.
        tokens.extend(piece for piece in pieces if len(piece) > 1 or (piece and len(pieces) == 1))
    for token in tokens:
        if word_split and "\u3400" <= token[0] <= "\u9fff" and len(token) in (3, 4):
            # Usually two words (课程讲师): trigrams would straddle them.
            terms.extend(token[i:i + 2] for i in range(len(token) - 1))
        elif "\u3400" <= token[0] <= "\u9fff" and len(token) > 2:
            # Match Astra's existing FTS5 trigram index. Bigrams force full
            # scans of long archives and carry little specificity by themselves.
            terms.extend(token[i:i + 3] for i in range(len(token) - 2))
        elif "\u3400" <= token[0] <= "\u9fff" and len(token) == 1 and len(tokens) > 1:
            continue
        else:
            terms.append(token)
    if english_stopwords is None:
        english_stopwords = os.getenv("ASTRA_CONTEXT_INDEX_STOPWORDS") == "english"
    stops = _SEARCH_STOP | ENGLISH_STOPWORDS if english_stopwords else _SEARCH_STOP
    return tuple(term for term in dict.fromkeys(terms) if term not in stops)[:12]


def substring_pattern(term: str) -> str:
    """Bind a literal substring to a SQLite LIKE with backslash as the escape character."""
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def lexical_match_sql(column: str, terms: tuple[str, ...]) -> tuple[str, tuple[str, ...], int]:
    """Shared Session/Record coverage rule; column is an internal SQL expression.

    Multi-term lookups need two distinct term matches; a single useful term is
    sufficient for a short query. Rank coverage before truncating either pool.
    """
    score = " + ".join(f"(CASE WHEN {column} LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)" for _ in terms)
    params = tuple(substring_pattern(term) for term in terms)
    return score or "0", params, min(2, len(terms))


def plan_query(
    text: str,
    now: datetime,
    *,
    recent_text: str = "",
    task_text: str = "",
) -> QueryPlan:
    original = str(text).strip()
    normalized = re.sub(r"[\s!?。！？,.，]+", " ", original.casefold()).strip()
    arithmetic = unicodedata.normalize("NFKC", original).rstrip("!?。！？= ").strip()
    greeting = _GREETING.fullmatch(original.strip(" \t\r\n!?。！？,.，~～"))
    enabled = (bool(normalized) and normalized not in _TRIVIAL and not original.startswith("/")
               and not greeting and not _ARITHMETIC.fullmatch(arithmetic))
    recent = bool(_RECENT.search(original))
    start = end = 0.0
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # The window carries a date. Its words are not search terms.
    searchable = original
    if date := _CALENDAR_DATE.search(original):
        try:
            first = last = _calendar_day(date, day)
            until = date.end()
            if separator := _RANGE_SEPARATOR.match(original, until):
                if other := _CALENDAR_DATE.match(original, separator.end()):
                    last = _calendar_day(other, day, first)
                    until = other.end()
                elif short := _DAY.match(original, separator.end()):
                    last = first.replace(day=int(short[1]))
                    until = short.end()
            between = ""
            if until == date.end() and date["iso"] and (second := _ISO_DATE.search(original, until)):
                # Retain topics between two explicit ISO dates.
                last = datetime.fromisoformat(second[0]).replace(tzinfo=now.tzinfo)
                between = original[until:second.start()].strip()
                until = second.end()
            if first <= last:
                start, end, searchable = _apply_window(
                    original, first, last + timedelta(days=1), (date.start(), until), between,
                )
        except (ValueError, OverflowError, OSError):
            pass
    elif window := _relative_window(original, now):
        start, end, searchable = _apply_window(original, *window)
    elif re.search(r"前天|\bday before yesterday\b", original, re.I):
        start, end = (day - timedelta(days=2)).timestamp(), (day - timedelta(days=1)).timestamp()
    elif re.search(r"昨天|\byesterday\b", original, re.I):
        start, end = (day - timedelta(days=1)).timestamp(), day.timestamp()
    elif re.search(r"今天|\btoday\b", original, re.I):
        start, end = day.timestamp(), (day + timedelta(days=1)).timestamp()
    temporal = bool(start or end)
    # These words ask to go on only when the message names nothing else. Next to a topic
    # they belong to it (进度条的颜色, 恢复出厂设置, 继续优化召回), and that topic is the query.
    # A lone character (继续做, 继续吧) is not a topic.
    resume = bool(_RESUME.search(original)) and not any(
        len(term) > 1 for term in retrieval_terms(_RESUME.sub(" ", searchable), english_stopwords=True))
    intent = (
        "resume"
        if resume
        else "temporal"
        if temporal
        else "preference"
        if _PREFERENCE.search(original)
        else "history"
        if _HISTORY.search(original)
        else "lookup"
    )
    query = searchable[:900]
    if resume:
        # Without a topic of its own, the message is about the work in hand.
        meaningful = [
            re.sub(r"^(?:Request|Objective|Result|Criteria):\s*", "", line.strip())
            for line in task_text.splitlines()
            if line.strip().startswith(("Request:", "Objective:", "Result:", "Criteria:"))
        ]
        task_text = " ".join(meaningful) if meaningful else re.sub(r"<[^>]+>", " ", task_text)
        query = " ".join(part for part in (task_text[:320], recent_text[-320:]) if part)
    if recent and intent == "lookup":
        intent = "history"
    return QueryPlan(query, original, intent, enabled, resume or temporal or recent, now.timestamp(), start, end,
                     window_only=temporal and not retrieval_terms(query, english_stopwords=True))
