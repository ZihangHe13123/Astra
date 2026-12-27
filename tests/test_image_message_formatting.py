from agent.cli.images import build_user_message_content


def test_image_attachment_keeps_path_and_preserves_message_format(tmp_path):
    image = tmp_path / 'sample image.png'
    image.write_bytes(b'png fixture')
    prefix = '  请检查：\r\n\r\n```python\r\nif ready:\r\n    print("a  b")\r\n```\r\n'
    suffix = '\r\n\r\n- 第一项\r\n\t- 子项  \r\n'
    text = prefix + f'"{image}"' + suffix
    blocks = build_user_message_content(text, image_paths=[str(image)])
    assert blocks[0].data['text'] == text
    assert [block.type for block in blocks] == ['text', 'image_url']


def test_image_command_keeps_multiline_prompt_and_existing_command_behavior(tmp_path):
    first, second = tmp_path / 'first.png', tmp_path / 'second.jpg'
    first.write_bytes(b'png fixture')
    second.write_bytes(b'jpg fixture')
    prompt = '说明两张图片：\n\n```python\nif ready:\n    print("a  b")\n```'
    blocks = build_user_message_content(f'/image "{first}" "{second}" {prompt}')
    assert blocks[0].data['text'] == prompt
    assert [block.type for block in blocks] == ['text', 'image_url', 'image_url']


def test_ordinary_attachment_preserves_first_line_indentation_and_trailing_newlines(tmp_path):
    image = tmp_path / 'sample.png'
    image.write_bytes(b'png fixture')
    prompt = '    indented block\n        nested line\n\n'
    text = prompt + f'"{image}"'
    blocks = build_user_message_content(text, image_paths=[str(image)])
    assert blocks[0].data['text'] == text


def test_ordinary_mentions_never_open_named_images_or_alter_prose(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "assets/new.png"
    source.parent.mkdir()
    source.write_bytes(b"png")
    for text in (
        "看看 https://example.com/a.png 这个链接为什么 404",
        "BUG: 点按钮以后 icon.png 不显示",
        "把 assets/new.png 改名成 public/logo.png，旧的删掉",
        "printf 'a    b'  &&  echo  done",
        '  请把 "assets/new.png" 改名，保留  说明  ',
        f"show me the path {source}",
        "assets/new.png and more",
        f'grep "\\s" -- "{source}"',
        "not-there.png",
    ):
        blocks = build_user_message_content(text)
        assert [part.type for part in blocks] == ["text"]
        assert blocks[0].data["text"] == text


def test_multi_file_drop_preserves_the_original_text_and_requires_real_files(tmp_path):
    files = [tmp_path / "first image.png", tmp_path / "second.jpg"]
    for path in files:
        path.write_bytes(b"image")
    raw = f" {files[0]}  {files[1]} "
    blocks = build_user_message_content(raw)
    assert blocks[0].data["text"] == raw
    assert [part.data["source_path"] for part in blocks[1:]] == [str(p.resolve()) for p in files]
    for prose in (f"{files[0]}  and {files[1]}", f"{files[0]} {tmp_path / 'missing.png'}"):
        [part] = build_user_message_content(prose)
        assert part.data["text"] == prose


def test_relative_image_lists_require_one_interpretation_and_allow_explicit_quotes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("first.png copy.jpg", "first.png", "second.jpg"):
        (tmp_path / name).write_bytes(b"fixture")
    raw = " first.png copy.jpg  second.jpg "
    notices = []
    unambiguous = build_user_message_content(raw, on_notice=notices.append)
    assert [part.data["source_path"] for part in unambiguous[1:]] == [
        str(tmp_path / "first.png copy.jpg"), str(tmp_path / "second.jpg"),
    ]
    (tmp_path / "copy.jpg").write_bytes(b"different")
    [unchanged] = build_user_message_content(raw, on_notice=notices.append)
    assert unchanged.data["text"] == raw
    assert len(notices) == 1 and "引号" in notices[0] and "copy.jpg" not in notices[0]
    quoted = build_user_message_content('"first.png copy.jpg" "second.jpg"')
    assert [part.data["source_path"] for part in quoted[1:]] == [
        str(tmp_path / "first.png copy.jpg"), str(tmp_path / "second.jpg"),
    ]


def test_implicit_image_batches_bound_lookups_and_reject_mixed_network_paths(monkeypatch):
    def reject(_path):
        raise AssertionError("No file in this drop should be probed")

    monkeypatch.setattr("agent.cli.images._resolve_path", reject)
    for raw in ("a.png " * 200, '"a.png" ' * 200, "/tmp/a.png " * 200):
        notices = []
        [unchanged] = build_user_message_content(raw, on_notice=notices.append)
        assert unchanged.data["text"] == raw
        assert len(notices) == 1 and "分批" in notices[0]
    for raw in ("a.png //server/share/file.jpg", r'"/tmp/a.png" "\\server\share\image.jpg"'):
        [unchanged] = build_user_message_content(raw)
        assert unchanged.data["text"] == raw


def test_single_pasted_path_with_spaces_and_oversize_fallback(tmp_path):
    image = tmp_path / "测试  file.png"
    image.write_bytes(b"png")
    for original in (str(image), f'"{image}"'):
        blocks = build_user_message_content(original)
        assert [part.type for part in blocks] == ["text", "image_url"]
        assert blocks[0].data["text"] == original
        assert blocks[1].data["source_path"] == str(image.resolve())
        notices = []
        too_big = build_user_message_content(original, max_bytes=1, on_notice=notices.append)
        assert len(notices) == 1
        assert [part.type for part in too_big] == ["text"]
        assert too_big[0].data["text"] == original


def test_explicit_selection_keeps_input_and_loads_only_current_attachments(tmp_path):
    first, second = tmp_path / "first.png", tmp_path / "second.JPG"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    text = f'  将 "{first}" 复制到 "{second}"。\n"{second}"'
    for selected, expected in (([str(second)], [second]), ([], []), ([str(first), str(second)], [first, second])):
        blocks = build_user_message_content(text, image_paths=selected)
        assert blocks[0].data["text"] == text
        assert [part.data["source_path"] for part in blocks[1:]] == [str(path.resolve()) for path in expected]


def test_implicit_url_and_network_paths_are_never_resolved(monkeypatch):
    def reject(path):
        raise AssertionError(f"unexpected local file lookup {path!r}")

    monkeypatch.setattr("agent.cli.images._resolve_path", reject)
    for text in ("https://example.com/a.png", '"https://example.com/a.png"', "file:///tmp/p.png",
                 "//server/files/a.png", r"\\server\files\a.png", r"\\?\UNC\server\file.jpg"):
        assert build_user_message_content(text)[0].data["text"] == text


def test_mixed_missing_file_list_stays_plain_and_unknown_argument_stays_in_prompt(tmp_path):
    first = tmp_path / "first.png"
    first.write_bytes(b"png")
    text = f'"{first}" "missing.jpg"'
    [original] = build_user_message_content(text)
    assert original.data["text"] == text
    prompt = "output.png 是目标文件。  请不要覆盖。"
    blocks = build_user_message_content(f'/image "{first}" {prompt}')
    assert blocks[0].data["text"] == prompt
    assert [block.type for block in blocks] == ["text", "image_url"]


def test_deleted_selection_never_switches_to_another_path(tmp_path):
    first, second = tmp_path / "old.png", tmp_path / "new.png"
    second.write_bytes(b"png")
    text = f'"{second}"\n"{first}"'
    notices = []
    [original] = build_user_message_content(text, image_paths=[str(first)], on_notice=notices.append)
    assert original.data["text"] == text
    assert len(notices) == 1
    assert str(first) not in notices[0]


def test_mixed_size_image_command_keeps_skipped_path_and_marks_which_image_was_omitted(tmp_path):
    first, second = tmp_path / "first.png", tmp_path / "second.png"
    first.write_bytes(b"small")
    second.write_bytes(b"too big")
    original = f'/image "{first}" "{second}" 比较两张图'
    notices = []
    prompt, image = build_user_message_content(original, max_bytes=5, on_notice=notices.append)
    assert original in prompt.data["text"] and "第 2 张" in prompt.data["text"] and "未上传" in prompt.data["text"]
    assert image.data["source_path"] == str(first.resolve())
    assert len(notices) == 1 and "未上传" in notices[0]
