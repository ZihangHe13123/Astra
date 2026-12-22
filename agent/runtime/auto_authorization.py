"""Host-side authorization and denial decisions for automatic approval."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .review_sources import FILE_READ_TOOLS

if TYPE_CHECKING:
    from agent.runtime.auto_review import ReviewInput

_WEB_WRITE_WORDS = (
    "提交", "submit", "填写", "填入", "填表", "输入", "发布", "发帖", "评论", "comment", "回复", "reply", "上传", "upload",
)
_CLICK_WORDS = ("点", "点击", "click", "tap", "展开", "expand", "折叠", "collapse", "切换", "switch", "toggle")

FLOOR_ACTION_WORDS: dict[str, tuple[str, ...]] = {
    "publish": (
        "推送", "推到", "推上", "推一下", "推过去", "push", "发布", "publish", "上传", "upload",
        "部署", "deploy", "上线", "release", "发版",
    ),
    "send": (
        "发送", "发给", "发到", "发出", "发一下", "发过去", "发邮件", "发消息", "发微信",
        "send", "回复", "reply", "邮件", "email", "mail", "转发", "forward",
    ),
    "pay": ("支付", "付款", "付钱", "付费", "pay", "买", "购买", "buy", "purchase", "下单"),
    "delete_outside_project": ("删", "删除", "delete", "remove", "rm", "清理", "清空", "清掉", "移除", "clean"),
    "credential_or_permission": ("权限", "permission", "chmod", "chown", "sudo", "密钥", "密码", "凭据", "credential", "token", "证书"),
    "external_web_write": (*_WEB_WRITE_WORDS, *_CLICK_WORDS),
    "browser_browse": _CLICK_WORDS,
    "astra_safety_settings": ("档位", "yolo", "安全设置", "审批档", "审批模式", "自动审批", "手动审批", "审批设置", "允许规则"),
}
FLOOR_ACTION_WORDS["unparsed_keyword"] = tuple(sorted(
    {word for group in FLOOR_ACTION_WORDS.values() for word in group} - set(_CLICK_WORDS)
))
_OBJECT_TOKEN = re.compile(r"[A-Za-z0-9_.~/-]{3,}")
_STOP_WORDS = frozenset("""
    bash sh zsh dash ksh python python3 node npm npx pnpm yarn pip pip3 git sudo env
    usr bin local tmp users home private var library applications dev null
    run echo cat head tail grep sed awk find xargs test tests print import
    py sh js ts json txt md log http https www com auto host sandbox true false none
    ok confirm continue sure main master origin upstream
""".split())


def _strings(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _strings(item)


def _object_words(text: str) -> Iterable[str]:
    for match in _OBJECT_TOKEN.finditer(text):
        for part in match.group().split("/"):
            word = part.strip(".-_~").lower()
            if len(word) >= 3:
                yield word
                stem = word.rpartition(".")[0]
                if len(stem) >= 3:
                    yield stem


def call_terms(arguments: Mapping[str, Any]) -> set[str]:
    try:
        home_words = set(_object_words(Path.home().as_posix()))
    except RuntimeError:
        return set()
    short_values = (text for text in _strings(arguments) if len(text) <= 300)
    return {word for text in short_values for word in _object_words(text)} - _STOP_WORDS - home_words


def object_terms(name: str) -> tuple[str, ...]:
    """Words identifying one unseen object in local review records."""
    def words(text: str) -> set[str]:
        result = set(_object_words(text))
        return result | {part for word in result for part in re.split("[-_]", word) if len(part) >= 3}

    try:
        home = words(Path.home().as_posix())
    except RuntimeError:
        return ()
    directory, _, leaf = name.replace("\\", "/").rstrip("/").rpartition("/")
    return tuple(sorted(((words(directory) - _STOP_WORDS) | words(leaf)) - home))


def authorization_terms(kind: str, arguments: Mapping[str, Any], *, tool: str, observed_click: bool = False) -> tuple[str, ...]:
    actions = FLOOR_ACTION_WORDS.get(kind, FLOOR_ACTION_WORDS["unparsed_keyword"])
    if kind == "external_web_write" and not observed_click:
        actions = _WEB_WRITE_WORDS
    elif kind == "send" and tool == "browser_click":
        actions = (*actions, "提交", "submit")
    objects = call_terms(arguments)
    if tool.startswith("browser_"):
        objects.difference_update(_CLICK_WORDS)
    return tuple(sorted(objects.union(actions)))


def mentions_authorization(text: str, terms: Iterable[str]) -> bool:
    text = text.lower()
    return any(word in text and (not word.isascii() or re.search(
        rf"(?<![a-z0-9_]){re.escape(word)}(?![a-z0-9_])", text,
    ) is not None) for word in terms)


def call_fingerprint(tool: str, arguments: Mapping[str, Any]) -> str:
    try:
        raw = json.dumps({"tool": tool, "arguments": arguments}, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, RecursionError):
        # An unrepresentable argument cannot identify a repeat.
        return ""


Scope = tuple[str, str]


@dataclass(frozen=True, repr=False)
class ScopedReview:
    """Freeze the conversation that supplied the human witness before the registry awaits its audit."""
    scope: Scope | None
    evidence: ReviewInput


class AutoDenials:
    def __init__(self) -> None:
        self._fingerprints: dict[Scope, deque[str]] = {}
        self._consecutive: dict[Scope, int] = {}

    def human_message(self, scope: Scope) -> None:
        self._consecutive.pop(scope, None)
        self._fingerprints.pop(scope, None)

    def allow(self, scope: Scope | None) -> None:
        if scope is not None:
            self._consecutive.pop(scope, None)

    def gate(self, scope: Scope | None, fingerprint: str) -> str:
        if scope is not None:
            if fingerprint and fingerprint in self._fingerprints.get(scope, ()):
                return "repeat"
            if self._consecutive.get(scope, 0) >= 3:
                return "circuit_open"
        return ""

    def reject(self, scope: Scope | None, fingerprint: str) -> int:
        if scope is None:
            return 1
        if fingerprint:
            recent = self._fingerprints.setdefault(scope, deque(maxlen=20))
            if fingerprint in recent:
                recent.remove(fingerprint)
            recent.append(fingerprint)
        count = self._consecutive.get(scope, 0) + 1
        self._consecutive[scope] = count
        return count


@dataclass(frozen=True)
class Decision:
    action: Literal["card", "deny", "allow", "review"]
    reason: str = ""
    source: str = ""


def host_decision(evidence: ReviewInput, request: Mapping[str, Any], *, bypass_forbidden: bool,
                  denials: AutoDenials | None, scope: Scope | None) -> Decision:
    if evidence.denied_rule():
        return Decision("deny", "policy_denied")
    if evidence.skip_reason == "shell_hardline_incomplete":
        return Decision("deny", "shell_hardline_incomplete")
    if evidence.skip_reason == "human_only" or request.get("human_only") is True:
        return Decision("card", "bypass_forbidden")
    fallback = "deny" if denials is not None else "card"
    if (evidence.skip_reason == "computer_use" or str(request.get("tool_name") or "").startswith("computer_")
            or request.get("kind") == "computer_foreground_takeover"):
        return Decision("card", "computer_use")
    if denials is not None:
        if bypass_forbidden:
            return Decision("card", "bypass_forbidden")
        if gate := denials.gate(scope, evidence.call_fingerprint):
            return Decision("deny", gate)
    if evidence.contains_private_egress():
        return Decision(fallback, "private_egress")
    if bypass_forbidden:
        return Decision("card", "bypass_forbidden")
    if evidence.hard_floor_kind and (denials is None or not evidence.floor_mentioned):
        return Decision(fallback, "hard_floor")
    if evidence.argument_clipped:
        return Decision(fallback, "argument_clipped")
    if evidence.unseen_code:
        return Decision(fallback, "unseen_code")
    if evidence.rule_verdict == "direct_allow":
        return Decision("allow", source="auto_rule")
    if not evidence.payload:
        return Decision(fallback, "directory_not_named" if evidence.skip_reason == "directory_not_named" else "host_precheck")
    return Decision("review")


REVIEWER_REFUSAL_ERROR = "invalid_output:stop_reason:refusal"


def can_offer_read_card(evidence: ReviewInput, request: Mapping[str, Any]) -> bool:
    """Only local reads may fall back to a one-time human decision in no-card mode."""
    if not evidence.payload or evidence.hard_floor_kind or evidence.argument_clipped or evidence.unseen_code:
        return False
    if request.get("kind") == "native_directory":
        return evidence.payload["host_facts"].get("native_directory") == "read-only tree"
    return (request.get("tool_name") in FILE_READ_TOOLS and request.get("risk") == "read"
            and (request.get("kind") == "tool_policy"
                 or request.get("kind") == "filesystem" and request.get("access") == "read"))


def read_failure_card(request: dict, evidence: ReviewInput) -> dict:
    """Disclose the complete redacted program on the live card."""
    card = {**request, "human_only": True, "yolo_bypass_allowed": False,
            "approval_title": "自动审查未完成，请确认本次读取"}
    if request.get("kind") == "native_directory":
        key = "command" if request["tool_name"] == "execute_shell" else "code"
        source = evidence.read_card_code
        if source is None:
            source = evidence.payload["arguments"][key]
        card["arguments"] = {**request["arguments"], key: source}
        card["guard_summary"] = (
            f"只读目录 · {request['target']}\n只读限制仅适用于此目录。请核对本次运行的程序。\n{source}"
        )
    return card


def review_decision(evidence: ReviewInput, result: Mapping[str, Any], *, no_card: bool,
                    sample: Callable[[], bool], read_fallback: bool = False) -> Decision:
    if evidence.denied_rule() or result.get("skip_reason") == "policy_denied":
        return Decision("deny", "policy_denied")
    if result.get("policy_tightened") or result.get("skip_reason") in {"policy_scope_unavailable", "policy_consent_required"}:
        return Decision("deny" if no_card else "card", "user_policy")
    if evidence.contains_private_egress() or result.get("skip_reason") == "private_egress":
        return Decision("deny" if no_card else "card", "private_egress")
    if result.get("skip_reason") == "script_budget":
        return Decision("deny" if no_card else "card", "script_budget")
    if result.get("skip_reason") == "consent_required":
        return Decision("deny" if no_card else "card", "consent_required")
    if result.get("model_decision") == "deny":
        return Decision("deny" if no_card else "card", "reviewer_deny")
    if not no_card:
        if result.get("risk_tags", "[]") != "[]":
            return Decision("card", "risk_tag")
        if result.get("final_verdict") != "allow":
            return Decision("card", "reviewer_unavailable")
        if sample():
            return Decision("card", "sampled")
    elif result.get("final_verdict") == "allow":
        quote = result.get("quote")
        if evidence.hard_floor_kind and not (result.get("quote_verified") is True and isinstance(quote, str)
                                             and mentions_authorization(quote, evidence.authorization_terms)):
            return Decision("deny", "floor_quote")
    elif result.get("model_decision") == "allow":
        return Decision("deny", "floor_quote" if evidence.hard_floor_kind else "risk_tag")
    else:
        error = result.get("error") or ""
        if error == REVIEWER_REFUSAL_ERROR:
            return Decision("deny", "reviewer_refused")
        if (read_fallback and not result.get("skip_reason") and error != "invalid_output:credential"
                and (error == "timeout" or error.startswith(("transport:", "http_status:", "invalid_output:")))):
            return Decision("card", "reviewer_unavailable")
        return Decision("deny", "reviewer_unavailable")
    return Decision("allow", source="auto_model")


_FLOOR_COPY = (
    "推送、发送、付款、操作外部网页、删除项目外文件、改凭据或权限、改 Astra 安全设置这类操作，要用户亲口明确说出来",
    "可以换一个不需要放行的做法。确实需要这一步时，在聊天里告诉用户要做什么，请用户在下一条消息里明确说出来，例如提到推送、要删除的对象或收件人；只回复“可以”“继续”不算。",
)
_REVIEW_COPY = ("自动审查没有放行", "可以换一个做法。用户确实要这样做时，请用户在下一条消息里明确说出来，审查会重新判断。")
_CONSENT_COPY = ("正式审查缺少此用途的外发同意", "请在 /permissions 或 /approval review status auto 中核对接收方和外发范围，再确认是否同意。")
CONSENT_NOTICE = "。".join(_CONSENT_COPY)
_UNSEEN_RECOVERY = (
    "如果仍无法核实，请说明要运行的程序和用途，请用户自己运行，"
    "或请用户临时切到手动审批（/approval manual），做完再切回（/approval auto）。"
    "不要建议开 YOLO，它会关掉全部审查。"
)

_DENIAL_COPY = {
    "user_policy": ("此操作需按本机审查偏好进一步确认", "需要继续时，请在本机审批。"),
    "policy_denied": ("此操作命中安装级硬拒绝规则", "请在本机查看 /approval review rules。"),
    "shell_hardline_incomplete": ("Shell 输入未能完成硬底线检查", "请拆小命令并使用可辨识的执行环境。"),
    "hard_floor": _FLOOR_COPY,
    "consent_required": _CONSENT_COPY,
    "script_budget": ("审查模型没有足够空间核对完整脚本", "请缩小检查范围或核对审查模型的上下文容量。"),
    "floor_quote": _FLOOR_COPY,
    "private_egress": (
        "本次材料与先前的私有读取匹配，无法确认外发安全",
        "请移除私有材料并核对本机网络限制。不要再试同样的外发。"
        "需要的话，请用户自己操作，或者临时切到手动审批（/approval manual），做完再切回（/approval auto）。",
    ),
    "argument_clipped": ("命令或代码超过 4,000 字，自动审查看不全", "请拆成更小的步骤再执行。"),
    "unseen_code": (
        "自动审查看不到要运行的代码，或认不出要运行的程序",
        "请核对程序和执行环境。命令名或参数依赖变量、命令替换、通配符或别名时，请改用固定的文字。"
        + _UNSEEN_RECOVERY,
    ),
    "reviewer_deny": _REVIEW_COPY,
    "directory_not_named": ("本机预审未通过，最新消息没有明确指定申请读写的目录", "只需读取时请申请只读权限。"),
    "host_precheck": ("本机预审未通过，未调用审查模型", "请核对申请目标和权限范围。"),
    "risk_tag": _REVIEW_COPY,
    "reviewer_refused": ("自动审查拒绝评估这次操作", "可以换一个做法；确实需要时，请用户临时切到手动审批。"),
    "reviewer_unavailable": ("自动审查这次没能给出结论", "可以稍后再试；确实需要时，请用户临时切到手动审批。"),
    "repeat": ("和刚才被拒的调用完全相同，没有重新审查", "不要重复同样的调用。换一个做法，或者在聊天里问用户。"),
    "circuit_open": ("这个对话已经连续 3 次被拒，暂停自动审查", "停下来，把情况告诉用户，等用户回复后再继续。"),
}


_UNSEEN_HINTS = {
    "multiple_scripts": "多次调用之间无法保证脚本版本一致。请逐次提交独立的单条请求，不要重复原组合。",
    "relative_path": "脚本使用了相对路径，只能在本机检查，正文无法送审。请核对实际工作目录，改用脚本的绝对路径。",
    "script_bytes": "脚本超过 16,384 字节，不能完整核验。请缩小脚本范围。",
    "script_chars": "脚本超过当前执行环境的字符上限。常规上限为 4,000 字符，符合长脚本条件时为 8,192 字符。",
    "interpreter": "无法核实解释器。请确认项目所需的执行环境。",
    "script_unavailable": "无法在执行环境取得完整脚本。请核对文件及其访问范围。",
    "input_structure": "无法核实输入或嵌套调用。请提交可独立核验的简单操作。",
    "script_consent": "当前外发同意不涵盖长脚本。请用户在本机用 /approval review status auto long 预览审查范围。",
    "redaction": "脱敏后无法完整核实脚本的实际操作。请移除敏感材料后重新核对。",
}


def denial_text(reason: str, result: Mapping[str, Any], consecutive: int, issues: tuple[str, ...] = ()) -> str:
    why, hint = _DENIAL_COPY[reason]
    message = f"{why}。"
    if reason == "unseen_code":
        specific = "".join(text for key, text in _UNSEEN_HINTS.items() if key in issues)
        if specific:
            message, hint = specific, _UNSEEN_RECOVERY
    rationale = result.get("reason")
    detail = (f"审查器的理由：{rationale[:200]}。" if reason in {"reviewer_deny", "risk_tag"}
              and isinstance(rationale, str) and rationale else "")
    warning = "这个对话已经连续 3 次被拒，先停下来，把情况告诉用户。" if consecutive == 3 else ""
    return f"[auto 审查拒绝] 这次调用没有执行：{message}{detail}{hint}{warning}"
