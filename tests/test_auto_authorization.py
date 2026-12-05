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
