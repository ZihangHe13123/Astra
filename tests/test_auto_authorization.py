"""Host-only no-card evidence, matching and per-conversation denial state."""

import hashlib
import json
from contextlib import closing

import pytest

from agent.runtime import auto_review
from agent.runtime.approval_inbox import ApprovalInbox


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
