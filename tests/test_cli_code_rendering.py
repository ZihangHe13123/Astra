"""Classic CLI code must survive both event rendering and stream boundaries."""

import asyncio

import pytest

from agent.cli.main import handle_event
from agent.cli.render import StreamRenderer, render_text, strip_ansi


@pytest.mark.parametrize(("opening", "body", "closing"), [
    ("`", "file_name_with_parts ** 2 *a* _b_ __init__.py", "`"),
    ("``", "x = `my_long_name` * args ** 2", "``"),
    ("```", "python\na_b_c = 3 ** 2\nprint('**keep**')\n", "```"),
    ("```", "python\nprint('```')\nkeep_this_name = 3 ** 2\n", "```"),
    ("~~~", "text\n~~~example\n_plain_ a*b*c\n", "~~~~"),
    ("````", "md\n```\n*a* b_c_d\n```\n", "````"),
    ("~~~", "python\n\tvalue_with_name = a*b*c\n", "~~~"),
])
def test_code_is_not_reparsed_as_emphasis(opening, body, closing, capsys):
    before, after = "说明\n", "\n继续"
    text = before + opening + body + closing + after
    expected = before + body + after
    assert strip_ansi(render_text(text)) == expected

    async def render(size):
        stream = StreamRenderer(max_buffer=12)
        for start in range(0, len(text), size):
            await handle_event({"type": "chunk", "content": text[start:start + size]}, text_renderer=stream)
        print(stream.flush(), end="")

    for size in (1, 2, 5, 17, len(text)):
        asyncio.run(render(size))
        assert strip_ansi(capsys.readouterr().out) == expected


def test_prose_still_formats_around_code_and_literal_control_characters():
    text = "**outer `foo_bar_baz`** and _emphasis_\x00 with `_x_ *y*\x00` and **bold**"
    result = render_text(text)
    assert strip_ansi(result) == "outer foo_bar_baz and emphasis\x00 with _x_ *y*\x00 and bold"
    assert "\x1b[1m" in result and "\x1b[3m" in result and "\x1b[36m" in result


@pytest.mark.parametrize("text", [
    "MY_API_KEY", "_foo_bar", "请使用 MY_API_KEY 和 ASTRA_HOME。", "app.user_name_count",
    "Check this identifier first: _some_longer_identifier", "_reallylongidentifier_name",
    "agent/__init__.py", "src/_name_/a.py", "2 * 3 * 4",
    "https://example.test/a_b_c?p=st_x_y", "https://example.test/_path_?id=_value_",
    "https://example.test/a-b_c_d/foo_bar_baz?tag=__keep__",
])
def test_literal_identifiers_and_urls_survive_every_stream_boundary(text):
    assert strip_ansi(render_text(text)) == text
    for pos in range(1, len(text)):
        stream = StreamRenderer(max_buffer=12)
        actual = stream.feed(text[:pos]) + stream.feed(text[pos:]) + stream.flush()
        assert strip_ansi(actual) == text, (pos, actual)


def test_inline_emphasis_still_works_beside_a_literal_name():
    text = "MY_API_KEY 旁的 _italic_，以及 *强调*。"
    assert strip_ansi(render_text(text)) == "MY_API_KEY 旁的 italic，以及 强调。"
    stream = StreamRenderer()
    actual = stream.feed("MY") + stream.feed("_API_KEY 旁的 _italic_") + stream.feed("。") + stream.flush()
    assert strip_ansi(actual) == "MY_API_KEY 旁的 italic。"
    assert "\x1b[3m" in actual


def test_long_code_streams_promptly_and_closing_resets_style():
    stream = StreamRenderer(max_buffer=16)
    chunk = "foo_bar_baz = a**2\n"
    first = stream.feed("```\n" + chunk * 20)
    assert first
    last = stream.feed(chunk + "```\n**end**") + stream.flush()
    assert strip_ansi(first + last) == "\n" + chunk * 21 + "\nend"
    assert strip_ansi(stream.feed("_fresh_") + stream.flush()) == "fresh"


def test_tildes_in_prose_are_not_an_open_fence():
    text = "好~~~ 下一行 **重要**"
    assert strip_ansi(render_text(text)) == "好~~~ 下一行 重要"
    stream = StreamRenderer(max_buffer=8)
    assert strip_ansi(stream.feed("好") + stream.feed("~~~ 下一行 **重要**") + stream.flush()) == "好~~~ 下一行 重要"


def test_complete_inline_code_is_visible_before_the_next_event():
    stream = StreamRenderer()
    assert strip_ansi(stream.feed("先看 `a_b_c`")) == "先看 a_b_c"
    assert strip_ansi(stream.feed("，再看 `d*e*f`") + stream.flush()) == "，再看 d*e*f"


def test_unmatched_inline_delimiter_in_plain_text_is_kept():
    text = "按 ` 键"
    assert strip_ansi(render_text(text)) == text
    stream = StreamRenderer()
    assert strip_ansi(stream.feed(text) + stream.flush()) == text


@pytest.mark.parametrize("indent", ["", "   ", "段落\n"])
def test_line_start_backticks_with_a_same_line_close_are_inline_code(indent):
    code = "a_b_c = " + " + ".join(["x**2"] * 8)
    text = indent + "```" + code + "``` 解释"
    assert strip_ansi(render_text(text + " **说明**")) == indent + code + " 解释 说明"
    for width in (1, 3, 12, len(text)):
        stream = StreamRenderer(max_buffer=12)
        raw = text + " **说明**"
        rendered = "".join(stream.feed(raw[i:i + width]) for i in range(0, len(raw), width))
        assert strip_ansi(rendered + stream.flush()) == indent + code + " 解释 说明"
