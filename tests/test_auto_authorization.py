"""Host-only no-card evidence, matching and per-conversation denial state."""

import hashlib
import json
from contextlib import closing

import pytest

from agent.runtime import auto_authorization, auto_review
from agent.runtime.approval_inbox import ApprovalInbox


_STRATA = "~/.local/bin/strata"
_INSTALL_TERMS = ("install", "install.sh", "strata", "strata-install", "strata-install.sh")


@pytest.mark.parametrize("issue", auto_authorization._UNSEEN_HINTS)
def test_unseen_detail_keeps_manual_recovery_and_yolo_warning(issue):
    text = auto_authorization.denial_text("unseen_code", {}, 1, (issue,))
    detail = auto_authorization._UNSEEN_HINTS[issue]
    assert detail in text and "/approval manual" in text
    assert text.index(detail) < text.index("请用户自己运行") < text.index("/approval manual")
    assert "/approval auto" in text and "不要建议开 YOLO" in text


def test_specific_unseen_reasons_replace_generic_advice_and_keep_recovery(tmp_path):
    facts = auto_review.shell_review_facts("sh ./absent.sh", tmp_path, tmp_path, frozenset())
    assert facts.issues == ("input_structure",)
    original = auto_authorization.denial_text("unseen_code", {}, 1)
    assert "通配符" in original and "/approval manual" in original
    assert auto_authorization.denial_text("unseen_code", {}, 1, ("unknown",)) == original
    for issues in (facts.issues, ("relative_path", "multiple_scripts")):
        text = auto_authorization.denial_text("unseen_code", {}, 1, issues)
        for issue in issues:
            assert auto_authorization._UNSEEN_HINTS[issue] in text
        assert "通配符" not in text and "看不到要运行的代码" not in text
        assert text.count("/approval manual") == text.count("/approval auto") == 1
        assert "请用户自己运行" in text and "不要建议开 YOLO" in text


def test_private_egress_denial_keeps_no_retry_and_manual_recovery():
    text = auto_authorization.denial_text("private_egress", {}, 1)
    assert "连续 24 字" in text and "脚本" in text and "注释" in text
    assert "不要再试同样的外发" in text
    assert "请用户自己操作" in text and "/approval manual" in text and "/approval auto" in text


@pytest.fixture
def unseen_scripts(tmp_path):
    (tmp_path / "strata-install.sh").write_text("#!/bin/sh\n".ljust(5000, "#"))
    (tmp_path / "strata-plan.sh").write_text("#!/bin/sh\nexec ~/.local/bin/strata launch --plan\n")
    return tmp_path


@pytest.mark.parametrize("command,unseen,objects,terms", [
    (f"{_STRATA} launch --plan", True, (_STRATA,), (("strata",),)),
    ("sh ./strata-install.sh", True, ("./strata-install.sh",), (_INSTALL_TERMS,)),
    ("cd ui-core && npm run build", True, ("build",), (("build",),)),
    ("npm run dev", True, ("dev",), (("dev",),)),
    ("~/.local/share/strata/venv/bin/python3 -m strata.server --port 8080",
     True, ("strata.server",), (("strata", "strata.server"),)),
    ('sh "{wrapper}"', True, (_STRATA,), (("strata",),)),
    ("sh ./strata-plan.sh", True, ("./strata-plan.sh",), (("plan", "plan.sh", "strata", "strata-plan", "strata-plan.sh"),)),
    ("nohup ~/.local/bin/omlx serve --model qwen4 > /tmp/omlx.log 2>&1 &", True, ("~/.local/bin/omlx",), (("omlx",),)),
    (f"{_STRATA} launch " + " ".join(f"--note{i}=x" for i in range(40)), True, (_STRATA,), (("strata",),)),
    ("npx some-tool --flag", True, ("some-tool",), (("some", "some-tool", "tool"),)),
    ('eval "$CMD"', True, None, ()),
    ("sh ./strata-install.sh && $TOOL run", True, None, ()),
    ("git status", False, (), ()),
], ids=["program", "oversize", "npm-target", "final-stop-word", "module", "absolute-wrapper", "relative-wrapper",
        "background", "long", "npx", "dynamic", "mixed", "visible"])
def test_unseen_objects_name_the_hidden_parts(unseen_scripts, command, unseen, objects, terms):
    command = command.format(wrapper=(unseen_scripts / "strata-plan.sh").as_posix())
    review = auto_review._review_shell(command, unseen_scripts)
    assert auto_review._unseen_code(command, _review=review) is unseen
    found = auto_review.unseen_objects(command, _review=review)
    assert found == objects
    from agent.runtime.auto_authorization import object_terms

    assert tuple(object_terms(name) for name in found or ()) == terms


@pytest.mark.parametrize("command,latest,earlier,named,terms", [
    (f"{_STRATA} launch --plan", "运行 strata", (), "latest", (("strata",),)),
    (f"{_STRATA} launch --plan", "先别安装 strata", (), "latest", (("strata",),)),
    (f"{_STRATA} launch --plan", "launch 的参数改一下", (), "", (("strata",),)),
    (f"{_STRATA} launch --plan", "继续吧", ("装 strata 试试",), "earlier", (("strata",),)),
    (f"{_STRATA} launch --plan", "继续吧", (), "", (("strata",),)),
    ("sh ./strata-install.sh", "装 strata", (), "latest", (_INSTALL_TERMS,)),
    ("cd ui-core && npm run build", "改一下 ui-core 的样式", (), "", (("build",),)),
    ("sh ./strata-install.sh && $TOOL run", "运行 strata-install.sh", (), "", ()),
    ("git status", "运行 strata", (), "", ()),
    (f"{_STRATA} && npm run build && {_STRATA}", "运行 strata", (), "", (("strata",), ("build",))),
    (f"{_STRATA} && npm run build", "运行 strata", ("再 build 一下",), "earlier", (("strata",), ("build",))),
], ids=["latest", "negation", "argument", "earlier", "none", "hyphenated", "directory", "mixed", "visible",
        "missing-second-object", "both-in-history"])
def test_unseen_named_uses_the_latest_message(unseen_scripts, command, latest, earlier, named, terms):
    evidence = auto_review.build_input(
        {"tool_name": "execute_shell", "risk": "execute", "_review_workspace": unseen_scripts}, None,
        arguments={"command": command}, state_dir=unseen_scripts / "state",
        latest_user_message=latest, earlier_user_messages=earlier, trial=True,
    )
    if latest == "运行 strata" and command == f"{_STRATA} launch --plan":
        assert evidence.payload["scripts"] == []
        payload = json.dumps(evidence.payload)
        assert '"unseen_terms":' not in payload and '"unseen_named":' not in payload
        assert evidence.payload["host_facts"]["unseen_code"] is True
    if command == "git status":
        assert "unseen_code" not in evidence.payload["host_facts"]
    assert evidence.unseen_terms == terms
    assert evidence.unseen_named == named


@pytest.fixture
def prepare(tmp_path, monkeypatch):
    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
        reviewer = auto_review.ShadowReviewer(inbox, tmp_path / "settings.json", lambda _: None)

        def snapshot(kind, message, args=None, tool="fixture"):
            monkeypatch.setattr(auto_review, "_hard_floor", lambda *a, **kw: kind)
            return reviewer.prepare({"tool_name": tool, "risk": "write"}, None, arguments=args or {},
                                    candidate_arguments={"preview": "scrubbed"}, state_dir=tmp_path,
                                    latest_user_message=message, auto_generation=1)

        yield snapshot


@pytest.mark.parametrize("command,expected", [
    ('VAR="$(./alpha)" ./beta', ("./alpha", "./beta")),
    ('./alpha "$(./beta)"', ("./alpha", "./beta")),
    ('make -C "$(./alpha)" build', ("./alpha", "build")),
], ids=["leading-assignment", "trailing-argument", "option-before-target"])
def test_unseen_objects_follow_command_text_order(tmp_path, command, expected):
    review = auto_review._review_shell(command, tmp_path)
    assert auto_review._unseen_code(command, _review=review)
    assert auto_review.unseen_objects(command, _review=review) == expected


def test_unseen_shadow_quote_must_name_each_object(tmp_path):
    latest = "运行 strata，然后执行 build"
    evidence = auto_review.build_input(
        {"tool_name": "execute_shell", "risk": "execute", "_review_workspace": tmp_path}, None,
        arguments={"command": f"{_STRATA} && npm run build"}, state_dir=tmp_path / "state",
        latest_user_message=latest, trial=True,
    )
    verdicts = []
    for quote in ("运行 strata", latest):
        answer = {"decision": "allow", "reason": "test", "risk_tags": [], "quote": quote}
        body = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(answer)}]}
        result = auto_review._result(body, evidence)
        assert result["quote_verified"] is True
        verdicts.append(result["final_verdict"])
    assert verdicts == ["deny", "allow"]


@pytest.mark.parametrize("kind,word", [
    ("publish", "把它推送出去"), ("send", "转发一下"), ("pay", "PAY"),
    ("delete_outside_project", "rm"), ("credential_or_permission", "chmod"),
    ("external_web_write", "submit"), ("astra_safety_settings", "YOLO"),
    ("unparsed_keyword", "证书"), ("unknown_floor", "证书"),
])
def test_no_card_floor_words_and_generic_replies(prepare, kind, word):
    messages = [word, "可以", "继续", "好的", "ok", "confirm", "continue", "sure"]
    mentions = [getattr(prepare(kind, text), "floor_mentioned", False) for text in messages]
    assert mentions == [True, *([False] * 7)]


@pytest.mark.parametrize("kind,message", [
    ("publish", "继续推进"), ("publish", "推荐一个方案"), ("publish", "这个推理对吗"), ("publish", "帮我提交一下"),
    ("send", "继续开发"), ("send", "发现一个 bug"), ("send", "这是怎么发生的"),
    ("pay", "怎么对付这个问题"), ("pay", "应付一下就行"),
    ("external_web_write", "帮我写个函数"), ("external_web_write", "继续写"),
    ("external_web_write", "type 报错了"), ("external_web_write", "发个 POST 请求看看"),
    ("astra_safety_settings", "看看审批的规则"), ("astra_safety_settings", "这个授权流程有问题"),
])
def test_incidental_words_do_not_authorize_floor(prepare, kind, message):
    assert not prepare(kind, message).floor_mentioned


@pytest.mark.parametrize("kind,message", [
    ("publish", "推送到 origin"), ("publish", "推到 main"), ("publish", "发布新版本"),
    ("send", "发给他"), ("send", "发邮件给老王"), ("send", "回复一下"),
    ("pay", "付款吧"),
    ("external_web_write", "提交这题"), ("external_web_write", "填写表单"),
    ("astra_safety_settings", "把档位切到 auto"), ("astra_safety_settings", "关掉 yolo"),
])
def test_explicit_action_words_still_authorize_floor(prepare, kind, message):
    assert prepare(kind, message).floor_mentioned


@pytest.mark.parametrize("command,message,mentioned", [
    ("git push origin main", "看看 origin 上的分支", False),
    ("git push origin main", "main 分支是最新的吗", False),
    ("git push origin master", "master 上有什么", False),
    ("git push upstream feature-x", "upstream 是谁", False),
    # Controls: a common ref, a specific branch, and explicit actions.
    ("git push origin HEAD", "HEAD 指向哪里", False),
    ("git push origin feature-login", "目标是 feature-login", True),
    ("git push origin main", "推到 main", True),
    ("git push origin main", "推送", True),
])
def test_publish_authorization_for_git_references(prepare, command, message, mentioned):
    assert prepare("publish", message, {"command": command}).floor_mentioned is mentioned


def test_call_terms_only_from_strings_up_to_300_characters():
    from agent.runtime.auto_authorization import call_terms

    arguments = {"name": "boundarytarget".ljust(300, "文"), "nested": [{"body": "bodytoken".ljust(301, "文")}]}
    assert call_terms(arguments) == {"boundarytarget"}


def test_no_card_word_boundaries_and_call_terms(prepare, tmp_path, monkeypatch):
    home = tmp_path / "personal-name"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    args = {"outer": [str(home / "reports" / ".Quarter.Final.md"), {"unused_key": "/usr/bin/python3"}],
            "other": "git run auto https://www/com local null --- ~_ab /dev/sandbox"}
    evidence = prepare("publish", "检查 QUARTER.FINAL", args)
    terms = getattr(evidence, "authorization_terms", ())
    assert {"reports", "quarter.final", "quarter.final.md", "push"} <= set(terms)
    from agent.runtime.auto_authorization import call_terms, mentions_authorization

    assert call_terms(args) == {"reports", "quarter.final.md", "quarter.final"}
    assert terms == tuple(sorted(terms))
    assert [mentions_authorization(s, terms) for s in ("PUSH!", "pushover", "a_push", "推一下")] == [True, False, False, True]
    assert [mentions_authorization(s, ("rm",)) for s in ("rm", "confirm")] == [True, False]
    assert evidence.floor_mentioned
    assert not {"authorization_terms", "floor_mentioned", "call_fingerprint"} & evidence.payload.keys()


def test_no_card_fingerprints_and_scoped_denials(prepare):
    args = {"b": ["中文", 2], "a": 1}
    first = prepare(None, "", args)
    other = prepare(None, "", {**args, "a": 2})
    key = getattr(first, "call_fingerprint", "")
    encoded = json.dumps({"tool": "fixture", "arguments": args}, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode()
    assert key == hashlib.sha256(encoded).hexdigest()
    from agent.runtime.auto_authorization import AutoDenials

    assert key == prepare(None, "other turn", dict(reversed(args.items()))).call_fingerprint
    assert key != other.call_fingerprint and key != prepare(None, "", args, tool="other").call_fingerprint
    state = AutoDenials()
    scope, branch = ("s", "main"), ("s", "other")
    assert state.reject(scope, key) == 1 and state.gate(scope, key) == "repeat"
    assert state.reject(scope, other.call_fingerprint) == 2
    assert state.reject(scope, "") == 3 and state.gate(scope, "") == "circuit_open"
    assert state.gate(scope, key) == "repeat" and not state.gate(branch, key)
    state.allow(scope)
    assert not state.gate(scope, "") and state.gate(scope, key) == "repeat"
    for index in range(20):
        state.reject(scope, str(index))
    assert state.gate(scope, key) == "circuit_open" and state.gate(scope, "0") == "repeat"
    state.reject(branch, key)
    state.human_message(scope)
    assert not state.gate(scope, "0") and state.gate(branch, key) == "repeat"
