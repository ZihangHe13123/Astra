"""Installation consent for one reviewer, one purpose and one version of the outbound evidence."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import secrets
import re
from typing import TYPE_CHECKING
import uuid

from . import approval_policy
from .json_preferences import update_preferences

if TYPE_CHECKING:
    from .review_routes import ReviewDestination

DEFAULT_MODEL = "claude-api::claude-sonnet-5-5"
GRANTS = "auto_review_egress"
SHADOW_GENERATION = "auto_review_shadow_generation"
PURPOSES = ("auto", "shadow")
FIELDS = {
    "version": 1,
    "policy_version": 1,
    "identifiers": ["tool", "call_id", "step"],
    "arguments": "redacted",
    "human_messages": [500, 300, 300],
    "host_facts": True,
    "draft": "metadata",
    "scripts": [2, 4000],
    "tool_returns": "none",
    "smart_policy": False,
}
# Characters of a task another session gave this one: its first request and the requester's latest message.
HANDOFF_FIELDS = {"request": 2000, "latest": 1000}


def read_settings(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def model_key(settings):
    key = settings.get("auto_review_model", DEFAULT_MODEL)
    return key if isinstance(key, str) else ""


def record_for(settings, purpose):
    records = settings.get(GRANTS)
    row = records.get(purpose) if isinstance(records, dict) else None
    return row if isinstance(row, dict) else {}


@dataclass(frozen=True)
class ReviewAccess:
    purpose: str
    selection: str
    destination: ReviewDestination | None = None
    generation: str = ""
    shadow_generation: str = ""
    reason: str = ""
    config_revision: str = ""
    tool_returns: str = "none"
    sends_policy: bool = False
    policy_version: str = ""
    tightening_required: bool = False
    policy_generation: str = ""
    long_scripts: bool = False
    handoff: bool = False


def selection(settings, resolve, purpose):
    from .review_routes import REVIEW_PROTOCOLS, UnsupportedReviewRoute

    key = model_key(settings)
    if purpose not in PURPOSES:
        raise ValueError("Choose auto or shadow.")
    try:
        route = resolve(key) if key else None
    except UnsupportedReviewRoute:
        return ReviewAccess(purpose, key, reason="unsupported_route"), None
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        route = None
    if route is None:
        return ReviewAccess(purpose, key, reason="model_unavailable"), None
    if route.protocol not in REVIEW_PROTOCOLS:
        return ReviewAccess(purpose, key, reason="unsupported_route"), None
    return access_for(settings, route, purpose), route


def _valid_acceptance(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def disclosure_fields(scope, policy_version="", *, long_scripts=False, handoff=False):
    fields = FIELDS
    if scope == "tiered":
        fields = {**FIELDS, "tool_returns": "tiered", "return_policy": 1,
                "return_window": 16, "return_limit": 4, "return_chars": 640,
                "return_fields": ["step", "operation", "exit_code", "omitted_count"]}
    if long_scripts:
        # Version 1 remains byte-for-byte stable. Version 2 adds an alternative
        # single-file envelope, never an extra file alongside the original two.
        fields = {**fields, "version": 2, "single_script": {"characters": 8192, "bytes": 16384}}
    if handoff:
        # Independent of long scripts: version 3 may or may not hold single_script. Grants of versions 1 and 2
        # stay valid as they are and send no background.
        fields = {**fields, "version": 3, "handoff": HANDOFF_FIELDS}
    if policy_version:
        return {**fields, "smart_policy": {"version": policy_version, "limit": 2000,
                "fields": ["environment", "allow_guidance", "deny_guidance"], "response": "matched_policy_v1"}}
    return fields


def access_for(settings, route, purpose) -> ReviewAccess:
    dest = route.destination
    row = record_for(settings, purpose)
    shadow_generation = settings.get(SHADOW_GENERATION, "") if purpose == "shadow" else ""
    generation = row.get("generation", "")
    granted = row["fields"] if isinstance(row.get("fields"), dict) else {}
    extended, handoff = "single_script" in granted, "handoff" in granted
    scope = settings.get("auto_review_include_tool_returns", "none")
    options = settings.get("auto_review_policy_scopes", {})
    sends = isinstance(options, dict) and options.get(purpose) is True
    version = ""
    required = False
    try:
        policy = approval_policy.preferences(settings)
        required = bool(policy["deny_guidance"])
        if sends or required:
            version = approval_policy.preference_version(policy)
        valid = isinstance(options, dict) and all(k in PURPOSES and type(v) is bool for k, v in options.items())
    except ValueError:
        valid = False
    if not valid or not isinstance(shadow_generation, str) or scope not in ("none", "tiered"):
        reason = "scope_unavailable"
    elif (
        row.get("purpose") != purpose
        or row.get("destination") != asdict(dest)
        or json.dumps(row.get("fields"), sort_keys=True) != json.dumps(disclosure_fields(
            scope, version if sends else "", long_scripts=extended, handoff=handoff), sort_keys=True)
        or not _valid_acceptance(row.get("accepted_at"))
        or not isinstance(generation, str)
        or not re.fullmatch(r"[a-f0-9]{32}", generation)
    ):
        reason = "consent_required"
    elif purpose == "shadow" and settings.get("auto_review_shadow") is not True:
        reason = "shadow_disabled"
    else:
        reason = ""
    return ReviewAccess(
        purpose, model_key(settings), dest, generation, shadow_generation, reason, route.config_revision, scope if isinstance(scope, str) else "",
        sends, version, required, settings.get("auto_review_policy_generation", ""), extended, handoff,
    )


def granted_options(access) -> dict[str, bool]:
    """The optional parts of the evidence this purpose may send now."""
    valid = access.reason in ("", "shadow_disabled")
    return {"long_scripts": valid and access.long_scripts, "handoff": valid and access.handoff}


def consent_identifier(access, settings, *, long_scripts=None, handoff=None):
    fields = [
        access.purpose,
        asdict(access.destination),
        disclosure_fields(access.tool_returns, access.policy_version if access.sends_policy else "",
                          long_scripts=access.long_scripts if long_scripts is None else long_scripts,
                          handoff=access.handoff if handoff is None else handoff),
        access.selection,
        settings.get("auto_review_selection_generation", ""),
        access.generation,
        access.shadow_generation,
        access.config_revision,
        access.policy_generation,
    ]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:24]


def disclosure(path, resolve, purpose, *, long_scripts=False, handoff=False) -> tuple[str, str]:
    return disclosure_from_settings(read_settings(path), resolve, purpose, long_scripts=long_scripts, handoff=handoff)


def disclosure_from_settings(settings, resolve, purpose, *, long_scripts=False, handoff=False) -> tuple[str, str]:
    access, route = selection(settings, resolve, purpose)
    dest = access.destination
    if dest is None or route is None or access.reason == "scope_unavailable":
        raise ValueError(
            f"Review destination unavailable ({access.reason}). Use /approval review model <provider::model> and /approval review returns none or tiered."
        )
    fields = (
        "发送脱敏候选参数（执行代码最多 4,000 字，其余各 640 字）、工具与调用标识、步号、"
        "最近三条人工消息摘要（500/300/300 字）、宿主事实、草稿元数据和最多两份各 4,000 字的完整脱敏脚本。"
        + ("另可单独发送一份完整长脚本，最多 8,192 字符且不超过 16,384 字节，不能同时附第二份。"
           if long_scripts else "本次同意不含长脚本。")
        + (f"另发送派活背景：由其他会话派来的任务启动的一轮里，附上该任务最初的要求（最多 {HANDOFF_FIELDS['request']:,} 字）"
           f"和派活方最近一条消息（最多 {HANDOFF_FIELDS['latest']:,} 字），先脱敏，超长时省略中段并标明。它只用来理解任务，不算你的授权。"
           if handoff else "本次同意不含派活背景。")
        + ("工具返回为 tiered：最近 16 条中最多 4 条宿主核验的操作或退出码，每条最多 640 字；"
           "外部和不明来源仅计省略数。" if access.tool_returns == "tiered" else "工具返回为 none。")
        + ("本用途发送脱敏后的 environment、allow_guidance、deny_guidance 与 ID，合计最多 2,000 字。"
           if access.sends_policy else "策略文本外发关闭。")

    )
    if access.sends_policy:
        from .auto_review import redact
        projected = approval_policy.outbound_preferences(approval_policy.preferences(settings), redact)
        fields += "\n本次策略 " + json.dumps(projected, ensure_ascii=False)
    elif access.tightening_required:
        fields += "当前配置有收紧偏好，本用途须先同意发送策略才能自动审查。"
    granted = granted_options(access)
    names = {"long_scripts": "单份长脚本", "handoff": "派活背景"}
    current = "待确认"
    if access.reason in ("", "shadow_disabled"):
        current = "、".join(["已允许常规范围", *(name for key, name in names.items() if granted[key])])
    chosen = {"long_scripts": long_scripts, "handoff": handoff}
    dropped = "、".join(name for key, name in names.items() if granted[key] and not chosen[key])
    notice = (
        f"{'正式审查' if purpose == 'auto' else '影子审查'} · {dest.model} · {dest.protocol}\n"
        f"连接 {dest.connection} · {route.url()}\n{fields}\n"
        f"同意状态 {current}。确认将替换此用途原有的外发范围。" + (f"确认后不再包含{dropped}。" if dropped else "")
    )
    return notice, consent_identifier(access, settings, **chosen)


def describe(path, resolve, purpose, *, long_scripts=False, handoff=False) -> str:
    notice, identifier = disclosure(path, resolve, purpose, long_scripts=long_scripts, handoff=handoff)
    return f"{notice}\n确认此目的地与数据范围请运行 /approval review allow {purpose} {identifier}"


def allow(path, resolve, purpose, identifier, *, check=None):
    def change(settings):
        access, _ = selection(settings, resolve, purpose)
        # The identifier the person confirms belongs to exactly one combination of the optional parts.
        options = next((
            chosen for chosen in ({"long_scripts": script, "handoff": handed} for script in (False, True) for handed in (False, True))
            if access.destination is not None and identifier.isascii()
            and secrets.compare_digest(consent_identifier(access, settings, **chosen), identifier)
        ), None)
        if options is None or access.destination is None or access.reason == "scope_unavailable":
            raise ValueError("目的地、用途或数据范围已变化，请重新查看 /approval review status。")
        records = settings.setdefault(GRANTS, {})
        if not isinstance(records, dict):
            raise ValueError("Invalid review consent settings.")
        records[purpose] = {
            "purpose": purpose,
            "destination": asdict(access.destination),
            "fields": disclosure_fields(access.tool_returns, access.policy_version if access.sends_policy else "", **options),
            "accepted_at": datetime.now(UTC).isoformat(),
            "generation": uuid.uuid4().hex,
        }

    update_preferences(path, change, keep_unreadable=True, check=check)


def revoke(path, purpose, *, check=None):
    if purpose not in PURPOSES:
        raise ValueError("Choose auto or shadow.")

    def change(settings):
        rows = settings.get(GRANTS)
        if not isinstance(rows, dict):
            rows = settings[GRANTS] = {}
        rows[purpose] = {"generation": uuid.uuid4().hex}

    update_preferences(path, change, keep_unreadable=True, check=check)


def set_model(path, resolve, key, *, check=None):
    def change(settings):
        access, _ = selection({**settings, "auto_review_model": key}, resolve, "auto")
        if access.destination is None:
            raise ValueError(f"Review model is unavailable ({access.reason}).")
        destination_key = access.destination.model
        if model_key(settings) != destination_key:
            settings["auto_review_model"] = destination_key
            settings["auto_review_selection_generation"] = uuid.uuid4().hex
            settings.pop(GRANTS, None)

    update_preferences(path, change, keep_unreadable=True, check=check)


def set_return_scope(path, scope, *, check=None):
    if scope not in ("none", "tiered"):
        raise ValueError("Choose none or tiered.")

    def change(settings):
        if settings.get("auto_review_include_tool_returns", "none") != scope:
            settings["auto_review_include_tool_returns"] = scope
            settings["auto_review_selection_generation"] = uuid.uuid4().hex
            settings.pop(GRANTS, None)

    update_preferences(path, change, keep_unreadable=True, check=check)


def set_policy_scope(path, purpose, enabled, *, check=None):
    if purpose not in PURPOSES or type(enabled) is not bool:
        raise ValueError("Choose auto or shadow and on or off.")

    def change(settings):
        options = settings.setdefault("auto_review_policy_scopes", {})
        if not isinstance(options, dict):
            raise ValueError("Invalid smart policy scopes.")
        if options.get(purpose, False) != enabled:
            options[purpose] = enabled
            settings.setdefault(GRANTS, {})[purpose] = {"generation": uuid.uuid4().hex}
    update_preferences(path, change, keep_unreadable=True, check=check)


def save_policy(path, value, *, check=None):
    from .auto_review import redact
    data = approval_policy.preferences({"auto_review_smart_policy": value})
    approval_policy.outbound_preferences(data, redact)

    def change(settings):
        if settings.get("auto_review_smart_policy") != value:
            settings["auto_review_smart_policy"] = value
            settings["auto_review_policy_generation"] = uuid.uuid4().hex
            options = settings.get("auto_review_policy_scopes", {})
            for purpose in PURPOSES:
                if options.get(purpose):
                    settings.setdefault(GRANTS, {})[purpose] = {"generation": uuid.uuid4().hex}
    update_preferences(path, change, keep_unreadable=True, check=check)
