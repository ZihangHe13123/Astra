"""Local approval-review settings used by the interactive backend clients."""

from __future__ import annotations

import json

from agent.runtime import approval_policy, review_consent
from agent.runtime.json_preferences import update_preferences
from agent.runtime.auto_review import resolve_review_route, set_shadow_enabled, shadow_settings


def public_review_status(path):
    settings = review_consent.read_settings(path)
    access, _ = review_consent.selection(settings, resolve_review_route, "shadow")
    return settings.get("auto_review_shadow") is True, access.destination.model if access.destination else ""


def review_onboarding(path, resolve, purpose):
    access, _ = review_consent.selection(review_consent.read_settings(path), resolve, purpose)
    if not access.reason:
        return ""
    if access.destination is None or access.reason == "scope_unavailable":
        return f"审查数据外发尚未就绪（{access.reason}）。使用 /approval review model <provider::model> 选择接收方。"
    try:
        return review_consent.describe(path, resolve, purpose)
    except ValueError as exc:
        return str(exc)


def save_rules(path, value, *, check=None):
    approval_policy.rules_from({"approval_deny_rules": value})
    return update_preferences(path, lambda data: data.update(approval_deny_rules=value),
                              keep_unreadable=True, check=check)


def review_command(path, command, *, resolve=resolve_review_route):
    parts = command.split()[1:]
    section, *args = parts
    if args:
        args[0] = args[0].lower()
    if len(args) > 1 and args[0] in {"status", "allow", "revoke"}:
        args[1] = args[1].lower()
    if section.lower() == "shadow":
        if args in (["on"], ["off"]):
            set_shadow_enabled(path, args == ["on"])
        elif args != ["status"]:
            raise ValueError("Usage: /approval shadow on|off|status")
        enabled, _, _ = shadow_settings(path)
        notice = (
            f"Approval shadow review: {'on' if enabled else 'off'}. 查看外发同意请运行 /approval review status shadow"
        )
        if args == ["on"]:
            disclosure = review_onboarding(path, resolve, "shadow")
            if disclosure:
                notice += "\n" + disclosure
        return notice
    if args[:1] == ["rules"]:
        if args[1:2] == ["set"] and len(args) >= 3:
            value = json.loads(command.split(None, 4)[4])
            save_rules(path, value)
        elif len(args) != 1:
            raise ValueError("Usage: /approval review rules [set <JSON array>]")
        try:
            rules = approval_policy.installation(path.absolute()).load()
        except approval_policy.PolicyDenied as exc:
            raise ValueError(str(exc)) from exc
        from agent.channels.approval_display import visible_approval_text
        from agent.channels.approvals import hide_credentials
        coverage = {
            "tool": "匹配工具实际派发名，含 Worker 和 PTC 内层",
            "command_program": "匹配可识别的命令与包装器实际程序",
            "command_prefix": "匹配可识别的程序及开头参数",
            "path_prefix": "按路径组件检查已识别操作的逻辑路径、物理路径与挂载映射",
            "domain": "检查目标域名及子域名；逐跳检查不可用时停止网络操作",
        }
        return "\n".join(
            f"{rule.id} · {rule.kind} · {visible_approval_text(hide_credentials(rule.pattern))} · "
            f"{'manual/auto/yolo' if rule.enforce_in_yolo else '仅 manual/auto'} · 生效 · {coverage[rule.kind]}"
            for rule in rules
        ) or "全局硬拒绝规则为空。"
    if args[:1] == ["policy"]:
        if args[1:2] == ["set"] and len(args) >= 3:
            review_consent.save_policy(path, json.loads(command.split(None, 4)[4]))
            return "已保存审查偏好。使用 /approval review status 核对各用途的外发同意。"
        if len(args) == 3 and args[1] in review_consent.PURPOSES and args[2] in ("on", "off"):
            review_consent.set_policy_scope(path, args[1], args[2] == "on")
            return review_consent.describe(path, resolve, args[1])
        raise ValueError("Usage: /approval review policy set <JSON object> | policy <auto|shadow> on|off")
    if args[:1] == ["returns"] and len(args) == 2:
        review_consent.set_return_scope(path, args[1])
        return f"工具返回范围已设为 {args[1]}。使用 /approval review status 查看各用途的外发同意。"
    if args[:1] == ["model"] and len(args) == 2:
        review_consent.set_model(path, resolve, args[1])
        return "已保存审查模型。查看接收方和数据范围请运行 /approval review status"
    if args[:1] == ["allow"] and len(args) == 3:
        review_consent.allow(path, resolve, args[1], args[2])
        return f"已记录 {args[1]} 对此目的地和数据范围的外发同意。"
    if args[:1] == ["revoke"] and len(args) == 2:
        review_consent.revoke(path, args[1])
        return f"已撤回 {args[1]} 的外发同意。"
    if not args or args == ["status"]:
        return "\n\n".join(review_consent.describe(path, resolve, purpose) for purpose in review_consent.PURPOSES)
    if args[0] == "status" and set(args[2:]) <= {"long", "handoff"} and len(args[2:]) == len(set(args[2:])):
        # Naming an option adds it to what this purpose may send already; naming none previews the regular range.
        access, _ = review_consent.selection(review_consent.read_settings(path), resolve, args[1])
        granted = review_consent.granted_options(access) if args[2:] else {"long_scripts": False, "handoff": False}
        return review_consent.describe(path, resolve, args[1], long_scripts="long" in args or granted["long_scripts"],
                                       handoff="handoff" in args or granted["handoff"])
    raise ValueError(
        "Usage: /approval review model <provider::model> | returns none|tiered | status [auto|shadow] [long] [handoff] | allow <purpose> <ID> | revoke <purpose>"
    )
