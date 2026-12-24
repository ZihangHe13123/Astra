"""Private desktop controls for the selected runtime and its installation settings."""

from __future__ import annotations

import hashlib
import json
import uuid
from functools import lru_cache
from pathlib import Path

from agent.channels.approval_display import visible_approval_text
from agent.channels.approvals import hide_credentials
from agent.cli.review_commands import save_rules
from agent.cli.sandbox_preferences import VALID_SANDBOX_MODES, sandbox_settings_path
from agent.runtime import approval_policy, review_consent
from agent.runtime.auto_review import redact, set_auto_no_card, set_shadow_enabled
from agent.runtime.json_preferences import unique_object, update_preferences
from agent.runtime.review_routes import UnsupportedReviewRoute, resolve_review_route, review_model_catalog
from agent.sandbox.capabilities import capabilities_of
from agent.sandbox.native import NativeSandbox
from agent.sandbox.router import SandboxRouter


def display(value: str) -> str:
    return visible_approval_text(hide_credentials(value))


def revision(*values: object) -> str:
    encoded = json.dumps(values, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def settings_at(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("设置文件不可读。") from None
        try:
            approval_policy.installation(path).load()
        except approval_policy.PolicyDenied:
            raise ValueError("原有设置已不可用，请恢复后重新载入。") from None
        return {}
    except (ValueError, OSError, RecursionError):
        raise ValueError("无法读取设置，请检查文件后重新载入。") from None
    if not isinstance(data, dict):
        raise ValueError("设置文件应为 JSON 对象。")
    return data


class EditorRowError(ValueError):
    def __init__(self, group: str, row: int, message: str):
        self.field = {"group": group, "row": row}
        label = {"rules": "拒绝规则", "allow_guidance": "允许倾向", "deny_guidance": "收紧要求"}[group]
        super().__init__(f"{label}第 {row + 1} 条：{message}")


class SettingsConflict(ValueError):
    def __init__(self):
        super().__init__("设置已变化，请重新载入后核对。")


def section_revision(data: dict, section: str) -> str:
    if section == "review":
        return revision(review_consent.model_key(data), data.get("auto_review_include_tool_returns", "none"),
                        data.get("auto_review_selection_generation"))
    if section == "no_card":
        return revision(data.get("auto_no_card") is True)
    if section == "rules":
        return revision(data.get("approval_deny_rules", []))
    if section == "policy":
        return revision(data.get("auto_review_smart_policy", {}), data.get("auto_review_policy_generation"))
    if section in review_consent.PURPOSES:
        scopes = data.get("auto_review_policy_scopes", {})
        return revision(section_revision(data, "review"), review_consent.record_for(data, section),
                        scopes.get(section, False) if isinstance(scopes, dict) else None,
                        data.get(review_consent.SHADOW_GENERATION) if section == "shadow" else None)
    raise ValueError("未知的设置区块。")


class DesktopPermissions:
    def __init__(self, router: SandboxRouter, settings: Path, *, sandbox_path: Path | None = None, resolve=resolve_review_route):
        self.router = router
        self.settings = settings
        self.sandbox_path = sandbox_path or sandbox_settings_path()
        self.instance = uuid.uuid4().hex
        self.resolve = resolve

    def check_installation(self, _data):
        """Called under the settings lock before a desktop write, including a tier change."""
        try:
            approval_policy.installation(self.settings).load()
        except approval_policy.PolicyDenied:
            raise OSError("安装策略不可用，设置未写入。") from None

    def sandbox_revision(self, settings: dict) -> str:
        return revision(self.instance, self.router.selection_generation, self.router.mode, settings.get("sandbox_mode"))

    def sandbox_status(self, settings: dict) -> dict:
        router = self.router
        version = self.sandbox_revision(settings)
        active = router.current
        caps = capabilities_of(active)
        verification, description = active.verification_report() if isinstance(active, NativeSandbox) else (None, router.description)
        detail = [display(line) for line in description.splitlines()]
        if active is router:
            detail = ["等待首次执行确定后端。"]
        elif router.mode == "local":
            detail = ["直接在宿主执行，可按宿主权限访问工作区和网络。超时和危险操作守卫生效。"]
        elif caps.mount:
            mount = caps.mount
            detail = [f"{display(redact(mount.host)[0])} → {display(mount.guest)}（{'可写' if mount.writable else '只读'}）",
                      "外网" + ("允许" if caps.allows_network else "阻断") + "。容器使用自己的回环地址。",
                      "直接访问宿主 localhost：" + ("允许" if caps.allows_host_localhost else "阻断"),
                      "镜像就绪状态在实际执行时检查。"]
        if version != self.sandbox_revision(settings):
            raise SettingsConflict()
        return {"active": router.mode, "workspace": display(redact(str(router.workdir))[0]), "saved": settings.get("sandbox_mode") if settings.get("sandbox_mode") in VALID_SANDBOX_MODES else None,
                "detail": detail, "version": version,
                "available": verification in (None, "passed"), "verification": verification}

    def switch_sandbox(self, value, expected) -> dict:
        if value not in VALID_SANDBOX_MODES:
            raise ValueError("请选择 Native、Docker 或 Local。")
        switched = False
        previous = {}

        def change(data):
            nonlocal switched, previous
            if self.sandbox_path == self.settings:
                self.check_installation(data)
            if self.sandbox_revision(data) != expected:
                raise SettingsConflict()
            previous = dict(data)
            mode = self.router.switch(value)
            switched = True
            data["sandbox_mode"] = mode

        try:
            update_preferences(self.sandbox_path, change, keep_unreadable=True)
        except OSError:
            if not switched:
                raise
            return {"sandbox": self.sandbox_status(previous), "warning": "执行后端已切换，启动偏好保存失败。"}
        return {"sandbox": self.sandbox_status(settings_at(self.sandbox_path))}

    def review_status(self, data):
        resolve = lru_cache(maxsize=1)(self.resolve)
        purposes = {}
        for purpose in review_consent.PURPOSES:
            access, route = review_consent.selection(data, resolve, purpose)
            dest = access.destination
            granted = review_consent.granted_options(access)
            purposes[purpose] = {
                "consented": access.reason in ("", "shadow_disabled"), "reason": access.reason,
                "longScripts": granted["long_scripts"], "handoff": granted["handoff"],
                "canPreview": bool(dest and access.reason != "scope_unavailable"),
                "hasReceipt": bool(review_consent.record_for(data, purpose).get("accepted_at")),
                "sendsPolicy": access.sends_policy, "tightening": access.tightening_required,
                "endpoint": display(route.url()) if route else "",
                "version": section_revision(data, purpose),
            }
        return {"model": display(review_consent.model_key(data)),
                "returns": data.get("auto_review_include_tool_returns", "none"),
                "shadow": data.get("auto_review_shadow") is True, "purposes": purposes,
                "version": section_revision(data, "review")}

    def models(self):
        catalog, resolve = review_model_catalog(self.resolve)
        models = []
        for entry in catalog.entries:
            if display(entry.key) != entry.key:
                continue
            try:
                route = resolve(entry)
            except (UnsupportedReviewRoute, ValueError, OSError):
                route = None
            models.append({"key": entry.key, "label": display(entry.provider_label), "available": route is not None})
        return models

    def review_action(self, request):
        action, value = request["action"], request.get("value")
        purpose = request.get("purpose")
        if action in {"preview", "allow", "revoke", "policy_scope"} and purpose not in review_consent.PURPOSES:
            raise ValueError("请选择正式审查或影子审查。")
        section = "review" if action in {"model", "returns"} else action if action in {"shadow", "no_card"} else purpose
        def check(data):
            if section_revision(data, section) != request.get("version"):
                raise SettingsConflict()
            self.check_installation(data)

        if action == "models":
            return {"models": self.models()}
        if action == "preview":
            notice, ticket = review_consent.disclosure_from_settings(
                settings_at(self.settings), self.resolve, purpose, long_scripts=request.get("longScripts") is True,
                handoff=request.get("handoff") is True,
            )
            return {"preview": {"purpose": purpose, "notice": "\n".join(display(line) for line in notice.split("\n")),
                                "ticket": ticket}}
        if action == "allow":
            if not isinstance(value, str):
                raise ValueError("请重新预览此用途。")
            review_consent.allow(self.settings, self.resolve, purpose, value, check=self.check_installation)
        elif action == "revoke":
            review_consent.revoke(self.settings, purpose, check=check)
        elif action == "model" and isinstance(value, str):
            review_consent.set_model(self.settings, self.resolve, value, check=check)
            try:
                return {"review": self.review_status(settings_at(self.settings))}
            except (OSError, ValueError):
                return {"warning": "审查模型已保存，无法确认最新状态，请重新读取。"}
        elif action == "returns":
            review_consent.set_return_scope(self.settings, value, check=check)
        elif action == "shadow" and type(value) is bool:
            set_shadow_enabled(self.settings, value, check=check)
        elif action == "no_card" and type(value) is bool:
            set_auto_no_card(self.settings, value, check=check)
        elif action == "policy_scope":
            review_consent.set_policy_scope(self.settings, purpose, value, check=check)
        else:
            raise ValueError("无效的审查设置。")
        return {}

    def editor_snapshot(self, section):
        data = settings_at(self.settings)
        if section == "rules":
            self.check_installation(data)
            approval_policy.rules_from(data)
            value = data.get("approval_deny_rules", [])
        else:
            value = approval_policy.preferences(data)
        return {"value": value, "version": section_revision(data, section)}

    def editor_receipt(self, section, expected, affected=()):
        snapshot = self.editor_snapshot(section)
        reply = {"editor": snapshot, "invalidated": list(affected)}
        if snapshot["value"] != expected:
            reply.update(error="设置已保存，但又被其他窗口修改。请核对最新版本。", conflict=True)
        return reply

    def editor_action(self, request):
        section = request.get("section")
        if section not in ("rules", "policy"):
            raise ValueError("未知的编辑区。")
        if request["action"] == "edit":
            return {"editor": self.editor_snapshot(section)}

        value = request.get("value")
        def check(data):
            if section_revision(data, section) != request.get("version"):
                raise SettingsConflict()
            self.check_installation(data)

        if section == "rules":
            try:
                save_rules(self.settings, value, check=check)
            except SettingsConflict:
                raise
            except ValueError as exc:
                if isinstance(value, list) and len(value) <= 256:
                    seen = set()
                    for i, row in enumerate(value):
                        try:
                            (rule,) = approval_policy.rules_from({"approval_deny_rules": [row]})
                            if rule.id in seen:
                                raise ValueError("ID 已重复。")
                            seen.add(rule.id)
                        except (ValueError, RuntimeError) as row_error:
                            raise EditorRowError("rules", i, str(row_error)) from None
                raise exc
            return self.editor_receipt(section, value)

        affected = []
        def check_policy(data):
            check(data)
            if approval_policy.preferences(data) == approval_policy.preferences({"auto_review_smart_policy": value}):
                return
            for purpose, row in self.review_status(data)["purposes"].items():
                if row["consented"] and row["sendsPolicy"]:
                    affected.append(purpose)
        try:
            review_consent.save_policy(self.settings, value, check=check_policy)
        except SettingsConflict:
            raise
        except ValueError:
            # Identify the bad or duplicate row using the same validator as persistence.
            seen = set()
            for key in ("deny_guidance", "allow_guidance"):
                rows = value.get(key) if isinstance(value, dict) else None
                if not isinstance(rows, list) or len(rows) > 32:
                    continue
                for i, row in enumerate(rows):
                    try:
                        approval_policy.preferences({"auto_review_smart_policy": {key: [row]}})
                        if row["id"] in seen:
                            raise ValueError("ID 已重复。")
                        seen.add(row["id"])
                    except ValueError as exc:
                        raise EditorRowError(key, i, str(exc)) from None
            raise
        return self.editor_receipt(section, approval_policy.preferences({"auto_review_smart_policy": value}), affected)

    def handle(self, request: dict, *, scope: str, sandbox_allowed: bool) -> dict:
        action = request.get("action")
        if action == "overview":
            data = settings_at(self.settings)
            rules = approval_policy.rules_from(data)
            policy = approval_policy.preferences(data)
            sandbox_data = data if self.settings == self.sandbox_path else settings_at(self.sandbox_path)
            return {"scope": scope, "sandboxAllowed": sandbox_allowed,
                    "sandbox": self.sandbox_status(sandbox_data),
                    "noCard": {"enabled": data.get("auto_no_card") is True, "version": section_revision(data, "no_card")},
                    "review": self.review_status(data), "ruleCount": len(rules),
                    "policyCount": len(policy["allow_guidance"]) + len(policy["deny_guidance"]),
                    "hasEnvironment": bool(policy["environment"])}
        if request.get("scope") != scope:
            raise SettingsConflict()
        if action == "sandbox":
            if not sandbox_allowed:
                raise ValueError("当前会话暂时不能切换沙箱。")
            return self.switch_sandbox(request.get("value"), request.get("version"))
        if action in {"edit", "save"}:
            return self.editor_action(request)
        if action == "measure":
            # Draft rows may still have an empty ID or text. Count the exact redacted wire projection.
            raw = request.get("value")
            if not isinstance(raw, dict) or not isinstance(raw.get("environment"), str):
                raise ValueError("无效的偏好草稿。")
            for key in ("allow_guidance", "deny_guidance"):
                rows = raw.get(key)
                if not isinstance(rows, list) or len(rows) > 32 or any(
                    not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("id", "text"))
                    for row in rows
                ):
                    raise ValueError("无效的偏好条目。")
            projection = approval_policy.projected_preferences(raw, redact)
            return {"characters": approval_policy.policy_characters(projection)}
        return self.review_action(request)
