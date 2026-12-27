"""What a streamed reply turns into before it is spoken."""
from agent.speech.text import SpeechSegmenter, speakable


def units(*chunks: str, **options) -> list[str]:
    segmenter = SpeechSegmenter(**options)
    spoken = [unit for chunk in chunks for unit in segmenter.feed(chunk)]
    return spoken + segmenter.flush()


def test_first_clause_is_released_before_the_sentence_ends():
    segmenter = SpeechSegmenter()
    assert segmenter.feed("你回来啦，今天的问题我已经看过一遍了") == ["你回来啦，"]
    assert segmenter.feed("，不算难。我们一步一步来，好") == ["今天的问题我已经看过一遍了，不算难。"]
    assert segmenter.feed("吗？然后") == ["我们一步一步来，好吗？"]
    assert segmenter.flush() == ["然后"]


def test_units_do_not_depend_on_how_the_stream_was_chunked():
    reply = "修好了！这次一次就过了，太好了！\n\n接下来我把 fix 推到 main，然后你 pull 一下，再跑一遍 test 就行。"
    whole = units(reply)
    assert whole == units(*reply)  # one character at a time
    assert whole == units(reply[:7], reply[7:23], reply[23:])
    assert "".join(whole).replace(" ", "") == reply.replace("\n", "").replace(" ", "")


def test_ascii_marks_end_a_clause_only_before_a_space():
    assert units("Version 3.14 of main.py is out. Run it, then check http://localhost:8000/v1/models?x=1 again.") == [
        "Version 3.14 of main.py is out.", "Run it, then check again."]


def test_code_tables_rules_and_urls_are_not_read():
    reply = (
        "先看结论：粘贴时多了一层标记。\n\n"
        "```python\nprint('never spoken')\n```\n\n"
        "| 列 | 值 |\n| --- | --- |\n| a | 1 |\n\n"
        "---\n"
        "- 详见 [官方文档](https://example.com/docs?a=1,b=2)，里面有说明。\n"
        "- 入口在 `ui-tui/src/index.tsx`，函数叫 `submit`。\n"
    )
    assert units(reply) == ["先看结论：", "粘贴时多了一层标记。", "详见 官方文档，里面有说明。", "入口在 ，函数叫 submit。"]


def test_a_code_fence_split_across_chunks_stays_hidden():
    assert units("好的。\n``", "`sh\nrm -rf build\n`", "``\n完成了。") == ["好的。", "完成了。"]


def test_markup_emoji_and_kaomoji_are_dropped_but_asides_are_kept():
    assert units("## **修好了**！喵——！ (=^･ω･^=) ✨（笑）(see below)") == ["修好了！", "喵——！ （笑）(see below)"]
    assert speakable("…… 你也还没睡呀。") == "你也还没睡呀。"
    assert speakable("(=^･ω･^=)") == ""


def test_a_line_with_nothing_to_say_produces_no_unit():
    assert units("✨✨✨\n(｡•̀ᴗ-)✧\n嗯。") == ["嗯。"]


def test_a_long_run_without_marks_is_still_cut():
    spoken = units("这" * 200, max_chars=40)
    assert [len(unit) for unit in spoken] == [40, 40, 40, 40, 40]


def test_address_never_swallows_adjacent_chinese_in_plain_or_streamed_speech():
    for separator in ("", "，", "：", "。", " "):
        source = "请看 https://example.org/q?a=12&ok=1" + separator + "请在周五回复。"
        assert "请在周五回复" in speakable(source)
        assert units(source) == units(*source)
        spoken = "".join(units(*source))
        assert "请在周五回复" in spoken and "example" not in spoken and "ok=1" not in spoken


def test_chinese_host_and_path_do_not_expose_the_query_or_file_name():
    for url in ("https://例子.测试/资源?key=private", "https://example.test/资料/下载?q=private",
                "file:///目录/仅本机.txt", "file:///tmp/Project内部.txt"):
        assert speakable(f"请看 {url} 操作说明。") == "请看 操作说明。"


def test_url_with_trailing_slash_or_year_does_not_hide_the_following_sentence():
    for url in ("https://example.org/", "https://example.org/reports/2026/", "https://example.org/2026"):
        assert speakable(url + "请确认收到。") == "请确认收到。"


def test_closing_parenthesis_after_address_keeps_the_rest_of_the_sentence():
    for address in ("https://example.org/a", "https://example.org/doc?session=hidden",
                    "https://example.org/wiki/A_(B)", "https://例子.测试/中文/资料"):
        for prefix in ("请看(", "请看 "):
            text = prefix + address + ")今天10:30开始。"
            expected = prefix.rstrip("(") + "今天10:30开始。"
            assert speakable(text) == expected
            assert units(text) == units(*text) == [expected]
    assert speakable("参见(https://example.org/wiki/A_(B))请选/保存。") == "参见请选/保存。"
    assert speakable("说明(https://a.test)后文(https://b.test)结束。") == "说明后文结束。"
    assert speakable("请看 https://example.org/wiki/A_(B)/资料?key=hidden 然后继续。") == "请看 然后继续。"


def test_unpaired_closing_parenthesis_before_prose_keeps_slashes_and_later_links():
    for url in ("https://example.org/q?ref=one&index=2", "https://example.org/wiki/A_(B)",
                "https://example.org/wiki/A_(B_(C))", "https://例子.测试/资料"):
        for suffix, spoken in (
            ("再保存/打开。", "再保存/打开。"),
            ("继续使用A/B两个选项。", "继续使用A/B两个选项。"),
            ("后文(https://b.test/hidden?key=private)结束。", "后文结束。"),
            ("检查`path/to/file`再继续。", "检查再继续。"),
            ("Continue with A/B.", "Continue with A/B."),
        ):
            text = f"请看 {url}){suffix}"
            expected = f"请看 {spoken}"
            assert speakable(text) == expected
            assert units(text) == units(*text) == [expected]
    for url in ("https://example.org/wiki/A_(B)/资料?key=hidden",
                "https://example.org/q?item=(old)&ref=private",
                "https://example.org/q?tag=old)more&rev=hidden",
                "https://example.org/q?tag=old)更多&rev=hidden",
                "https://example.org/wiki/old)资料?key=private",
                "file:///tmp/one)name.txt",
                "https://example.org/wiki/Title_(film)名称/资料",
                "https://example.org/wiki/A_(B_(C))/资料?key=hidden"):
        assert speakable(f"请看 {url} 然后继续。") == "请看 然后继续。"


def test_url_does_not_consume_a_question_with_ascii_punctuation():
    source = "链接 https://example.org/doc?ref=a&part=2请确认收到?"
    assert speakable(source) == "链接 请确认收到?"
    assert units(source) == units(*source) == ["链接 请确认收到?"]


def test_a_full_width_stop_ends_the_url_even_when_more_punctuation_follows():
    for message in ("明天10:30开始", "完成度80%请检查", "订餐/签到按此办", "账户信息请看下一条https://b.test"):
        raw = "看 https://a.test，" + message + "。"
        expected = message.removesuffix("https://b.test")
        assert speakable(raw) == f"看 ，{expected}。"
        assert units(raw) == units(*raw)
        assert expected in "".join(units(*raw))


def test_time_or_percentage_after_adjacent_sentence_is_preserved():
    for sentence in ("请记住10:30讨论", "进度已经80%啦"):
        raw = "看 https://a.test/report" + sentence + "。"
        assert speakable(raw) == f"看 {sentence}。"
        assert units(raw) == units(*raw) == [f"看 {sentence}。"]


def test_final_part_of_a_chinese_path_or_query_remains_hidden():
    for address in ("https://example.org/资料/下载", "https://example.org?path=华南/入口"):
        assert speakable(f"参见 {address} 操作说明。") == "参见 操作说明。"
