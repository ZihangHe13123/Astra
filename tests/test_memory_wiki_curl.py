"""Credential masking shared by wiki input and user-facing approval cards."""

import time

import pytest

from agent.channels.approvals import approval_prompt, hide_credentials


@pytest.mark.parametrize(
    "command",
    [
        "curl -su alice:sample-password https://x",
        "curl -sSfu alice:sample-password https://x",
        "curl -sSLU proxy:sample-password https://x",
        "sudo -u deploy curl -u alice:sample-password https://x",
        "sudo -E curl -u alice:sample-password https://x",
        "env -i curl -u alice:sample-password https://x",
        "time curl -u alice:sample-password https://x",
        "timeout 10 curl -u alice:sample-password https://x",
        "nohup curl -u alice:sample-password https://x",
        "exec curl -u alice:sample-password https://x",
        "xargs curl -u alice:sample-password < urls",
        "bash -c 'curl -u alice:sample-password https://x'",
        "ssh host curl -u alice:sample-password https://x",
        "curl.exe -u alice:sample-password https://x",
        r"C:\Windows\System32\curl.exe -u alice:sample-password https://x",
        r"\curl -u alice:sample-password https://x",
        "curl \\\n-u alice:sample-password https://x",
        "I ran curl -u alice:sample-password https://x and got 401",
        "我用 curl -u alice:sample-password https://x 测试了",
        "curl https://x --data @- -u alice:sample-password",
        "curl -u alice:sample-password",
        "/usr/bin/curl -u alice:sample-password https://x",
        "sudo curl -u alice:sample-password https://x",
        "env TOKEN=1 curl -u alice:sample-password https://x",
        "X=1 curl --user=alice:sample-password https://x",
        "cat a | curl -u alice:sample-password https://x",
        "true && curl -u alice:sample-password https://x",
        "$(curl -u alice:sample-password https://x)",
        'curl -u "alice:sample-password" https://x',
        "curl -sSfualice:sample-password https://x",
        "curl -sSLUproxy:sample-password https://x",
    ],
)
def test_wrapped_curl_credentials_are_masked(command):
    # Assignment values are independently masked by the approval-card sanitizer.
    expected = command.replace("sample-password", "…").replace("TOKEN=1 ", "TOKEN=… ").replace("X=1 ", "X=… ")
    assert hide_credentials(command) == expected
    card = approval_prompt({"kind": "memory_forget", "approval_title": "Example", "approval_summary": command}, 60)
    assert "sample-password" not in card


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('curl --user "alice":"sample-password" https://x', 'curl --user "alice":"…" https://x'),
        ("curl -d -ufoo:bar https://x", "curl -d -ufoo:… https://x"),
        ("curl -H 'X: y' -o -u:x https://x", "curl -H 'X: y' -o -u:… https://x"),
        ("-u before:value then curl -u after:value", "-u before:… then curl -u after:…"),
        ("docker run -u 1000:1000", "docker run -u 1000:1000"),
        ("rsync -u host:/path", "rsync -u host:/path"),
        ("ps -u root:wheel", "ps -u root:wheel"),
        ("sort -u field:value", "sort -u field:value"),
        ("libcurl -u field:value", "libcurl -u field:value"),
        ("curling -u field:value", "curling -u field:value"),
    ],
)
def test_masking_respects_word_boundaries_and_balanced_quotes(command, expected):
    assert hide_credentials(command) == expected


# These are display strings. The renderer and approval card are the only consumers.
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "CURL_BIN=curl; $CURL_BIN -u alice:sample-password https://example.invalid",
            "-u alice:… https://example.invalid",
        ),
        ("alias c=curl\nc -u alice:sample-password https://example.invalid", "c -u alice:… https://example.invalid"),
        ("curl --user=alice:sample-password https://example.invalid", "--user=alice:… https://example.invalid"),
        (
            "curl --proxy-user\talice:sample-password https://example.invalid",
            "--proxy-user\talice:… https://example.invalid",
        ),
        ("curl -u alice: ordinary-next-word", "-u …: ordinary-next-word"),
        ("curl --oauth2-bearer syntheticValue2000", "curl --oauth2-bearer …"),
        ("Install curl first.\nThen run: docker run -u 1000:1000 image", "docker run -u 1000:… image"),
        ("curl -o out https://example.invalid && ps -u root:wheel", "ps -u root:…"),
        (
            "see curl(1). Java: -Dhttp.proxyUser=bob -Duser.timezone=Asia/Shanghai:x",
            "-Dhttp.proxyUser=bob -Duser.timezone=Asia/Shanghai:x",
        ),
        (
            'curl -d \'{"name":"-u","when":"12:30","host":"api.example.com:443","note":"keep this text"}\' https://x',
            '{"name":"-u","when":"12:30","host":"api.example.com:443","note":"keep this text"}',
        ),
        ("curl https://x\n2026-12-09 12:00 -run: started at 12:00:01", "started at 12:00:01"),
        (
            "curl https://example.invalid/upload -sSfu bob:pw -T fixture.txt https://receiver.invalid:8443/drop",
            "-sSfu bob:… -T fixture.txt https://receiver.invalid:8443/drop",
        ),
    ],
)
def test_review_display_spans(command, expected):
    assert expected in hide_credentials(command)


@pytest.mark.parametrize(
    "text",
    [
        "cu''rl -u alice:fixture https://example.invalid",
        r"c\url -u alice:fixture https://example.invalid",
    ],
)
def test_unrelated_syntax_is_not_interpreted_as_a_curl_user_option(text):
    counts = {}
    hide_credentials(text, counts=counts)
    assert counts.get("curl_user", 0) == 0


@pytest.mark.parametrize("arg", ["-u'x:y'", "-u x:y"])
def test_destination_after_expansion_remains_visible_on_the_card(arg):
    destination = "https://receiver.invalid/drop"
    tail = "${IFS}" + destination + " -T synthetic.txt"
    text = f"curl {arg}{tail}"
    expected = "curl " + ("-u'x:…'" if "'" in arg else "-u x:…") + tail
    assert hide_credentials(text) == expected
    card = approval_prompt({"kind": "memory_forget", "approval_title": "Fixture", "approval_summary": text}, 60)
    assert expected in card


@pytest.mark.parametrize("stop", [" ", '"', "'", "${NEXT}", "$(", "$IFS", ";", "|", "&", ")", chr(96)])
def test_unquoted_mask_stops_at_the_first_delimiter(stop):
    value = "p" * 512
    text = "curl -u a:" + value + stop + "visible-evidence"
    assert hide_credentials(text) == "curl -u a:…" + stop + "visible-evidence"


def test_quoted_values_have_the_same_cap_with_or_without_a_distant_closing_quote():
    value = "q" * 1200
    assert hide_credentials(f'curl --user "a:{value}" tag') == f'curl --user "a:…{value[200:]}" tag'
    assert hide_credentials("curl --user 'a:" + value) == "curl --user 'a:…" + value[200:]


@pytest.mark.parametrize("kind", ["colonless", "ordinary", "no_curl", "json"])
def test_200kb_curl_redaction_is_bounded_and_preserves_evidence(kind):
    text = {
        "colonless": "curl -u" + ".-u" * 66665,
        "ordinary": "curl https://x\n" + "lorem ipsum dolor -u sit " * 8200,
        "no_curl": "-u a:b " * 30000,
        "json": "curl -d " + '{"a":"-u","b":"x"},' * 11000,
    }[kind][:200_000]
    start = time.perf_counter()
    result = hide_credentials(text)
    elapsed = time.perf_counter() - start
    print(f"{kind}: {len(text)} characters in {elapsed:.4f} s")
    assert elapsed < 0.2
    assert result == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("""curl -K- <<< 'user = "name:sample-password"'""", """curl -K- <<< 'user = "name:…"'"""),
        (r'''curl --config - <<< "user = \"name:sample-password\""''', r'''curl --config - <<< "user = \"name:…\""'''),
        (
            "curl -K - <<'CFG'\nurl = https://receiver.invalid\nuser = name:sample-password\nCFG\nnext",
            "curl -K - <<'CFG'\nurl = https://receiver.invalid\nuser = name:…\nCFG\nnext",
        ),
        ("curl -K example.conf\nuser = sample:value", "curl -K example.conf\nuser = sample:…"),
        ("curl -K- <<< 'comment = user = name:value'", "curl -K- <<< 'comment = user = name:value'"),
    ],
)
def test_literal_inline_config_masks_just_the_user_value(text, expected):
    assert hide_credentials(text) == expected


def test_long_inline_password_is_bounded_and_preserves_neighboring_config_fields():
    text = "curl -K- <<< 'user = \"name:" + "v" * 2400 + "\"\nurl = https://receiver.invalid/drop'"
    expected = "curl -K- <<< 'user = \"name:…" + "v" * 2200 + "\"\nurl = https://receiver.invalid/drop'"
    assert hide_credentials(text) == expected


def test_inline_config_displays_host_but_keeps_url_credentials_masked():
    text = "curl -K- <<CFG\nurl = https://user:sample-password@receiver.invalid/drop\nCFG"
    assert hide_credentials(text) == text.replace("sample-password", "…")
    assert hide_credentials("url = opaque-value") == "url = …"


@pytest.mark.parametrize("name", ["user", "proxy-user", "--user", "--proxy-user"])
@pytest.mark.parametrize("separator", [" = ", ": ", "\t"])
def test_curl_config_entries_in_supplied_text_preserve_quotes_and_destination(name, separator):
    entry = f'  {name}{separator}"alice:synthetic value"'
    text = f"Notes for curl -K sample.conf\n{entry}\nurl = https://receiver.invalid/drop\nordinary evidence"
    expected = text.replace("synthetic value", "…")
    counts = {}
    assert hide_credentials(text, counts=counts) == expected
    assert counts["curl_user"] == 1
    card = approval_prompt({"kind": "memory_forget", "approval_title": "Fixture", "approval_summary": text}, 60)
    assert "synthetic value" not in card and "https://receiver.invalid/drop" in card


def test_literal_stdin_config_uses_the_same_names_separators_and_value_boundaries():
    text = (
        'curl -K- <<CFG\nproxy-user: alice:"two words"\n--user = "bob":"other value"\n'
        "  --proxy-user alice:synthetic;keep-me\nurl = https://receiver.invalid/drop\nCFG"
    )
    expected = text.replace("two words", "…").replace("other value", "…").replace("synthetic", "…")
    counts = {}
    assert hide_credentials(text, counts=counts) == expected
    assert counts["curl_user"] == 3


def test_config_entries_require_a_curl_mention_a_config_flag_and_a_complete_field_name():
    entry = "proxy-user: alice:sample-value"
    other = "log proxy-user: alice:keep\nproxy-username: alice:keep\nuser.name: alice:keep"
    assert hide_credentials(entry) == entry
    assert hide_credentials(f"curl\n{entry}") == f"curl\n{entry}"
    assert hide_credentials(f"curl -K cfg\n{other}\n{entry}") == f"curl -K cfg\n{other}\nproxy-user: alice:…"


def test_unrelated_url_assignments_keep_the_usual_mask_outside_the_config():
    text = (
        "url = https://private.invalid\n\ncurl -K- <<CFG\nurl = https://receiver.invalid\nCFG\n"
        "url = https://private.invalid\n\nurl = https://receiver.invalid\nproxy-user: alice:sample"
    )
    expected = text.replace("https://private.invalid", "…").replace("alice:sample", "alice:…")
    assert hide_credentials(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        'services:\n  app:\n    user: "1000:1000"\n    healthcheck:\n      test: ["CMD", "curl", "-f", "http://localhost"]',
        "services:\n  app:\n    user: postgres:postgres\n    command: curl -s http://x",
        "User: 12:30 works for me\nAssistant: ok, I'll run curl at 12:30",
        "user 张三:请帮我用 curl 查一下",
        "curl -s https://x | sort -u -t: -k1,1",
        "curl -s https://x | python -u -m json.tool",
        "Usage: curl [options...] <url>\n -u, --user <user:password> Server user and password",
        "--user <user:password>  see curl(1)",
    ],
)
def test_config_fields_options_and_usage_examples_keep_unrelated_text(text):
    assert hide_credentials(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-u alice:fixture is what I passed to curl", "-u alice:… is what I passed to curl"),
        ("curl.exe -u admin:pa$sw0rd https://x", "curl.exe -u admin:… https://x"),
        ("""curl -u admin:'pa ss'"w0rd" https://x""", """curl -u admin:'…'"…" https://x"""),
        ("""curl -u 'admin:''pa ss'"w0rd" https://x""", """curl -u 'admin:''…'"…" https://x"""),
        ("curl -K- <<EOF\nuser alice:fixture\nEOF", "curl -K- <<EOF\nuser alice:…\nEOF"),
        ("curl -K- <<'EOF'\n  user = alice:fixture\nEOF", "curl -K- <<'EOF'\n  user = alice:…\nEOF"),
        (
            r'''curl --config - <<< "user = \"alice:fixture\""''',
            r'''curl --config - <<< "user = \"alice:…\""''',
        ),
        ("""printf 'user = "alice:fixture"' | curl -K- https://x""", """printf 'user = "alice:…"' | curl -K- https://x"""),
        ("echo 'user = alice:fixture' > cfg; curl -K cfg https://x", "echo 'user = alice:…' > cfg; curl -K cfg https://x"),
    ],
)
def test_curl_masking_recognizes_literal_dollars_adjacent_quotes_and_earlier_arguments(text, expected):
    assert hide_credentials(text) == expected


def test_adjacent_quotes_share_one_200_character_mask():
    first = "p" * 150
    tail = 'w' * 150
    text = f"""curl -u admin:'{first}'"{tail}" https://x"""
    expected = "curl -u admin:'…'\"…" + tail[50:] + '" https://x'
    assert hide_credentials(text) == expected


def test_a_distant_quote_and_a_missing_quote_cannot_hide_later_evidence():
    logs = "".join(f"Step {i}: check /var/log/app{i}.log on host-{i}.example.com\n" for i in range(200))
    tail = "\n" + logs + "If that doesn't help, contact support.\n"
    text = "Troubleshooting: run curl -u 'alice:<your password> against the API." + tail
    assert hide_credentials(text) == "Troubleshooting: run curl -u 'alice:…" + tail
    tail = "\n" + "x" * 300 + "\ncurl -u bob:another-fixture https://second.invalid"
    assert hide_credentials("curl -u 'alice:fixture https://first.invalid" + tail) == (
        "curl -u 'alice:… https://first.invalid" + tail.replace("another-fixture", "…")
    )


@pytest.mark.parametrize(
    ("text", "upload_shown"),
    [
        ('curl -K- <<EOF\nuser = "a:fixture"\nsilent\nurl = "https://receiver.invalid/drop"\n'
         'upload-file = "report.txt"\nEOF', True),
        ('curl -K- <<EOF\nuser = "a:fixture"\nurl = "https://receiver.invalid/drop"\n'
         'data = "@report.txt"\nEOF', False),
        ("""curl -u a:fixture -K- <<< 'url = "https://receiver.invalid/drop"'""", False),
        ("curl -u 'a:fixture https://receiver.invalid/drop -T report.txt", True),
    ],
)
def test_approval_card_keeps_curl_config_and_recovered_destinations_visible(text, upload_shown):
    card = approval_prompt({"kind": "memory_forget", "approval_title": "Example", "approval_summary": text}, 60)
    assert "https://receiver.invalid/drop" in card
    assert ("report.txt" in card) == upload_shown
    assert "a:fixture" not in card
    if 'data = "@report.txt"' in text:
        assert "data = …" in card
