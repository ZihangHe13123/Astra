"""User-only /memory wiki commands. All model-readable memory APIs stay separate."""

from __future__ import annotations

import json
from math import ceil

from .common import local_day
from .coverage import describe
from .input_coverage import describe_inputs
from .preferences import MERGE_HINT, STAGES
from .read import PageUsage, current_page, logical_id, page_usage, parse_page_id
from .writer import LIMIT

USAGE = (
    "/memory wiki [status|on|off|run|pages|show <页面 id>|forget <页面 id>|history [n]|undo <pass_id>]\n"
    "/memory wiki model digest|merge <键>\n"
    "/memory wiki allow digest|merge <目的地 id>\n"
    "/memory wiki revoke [digest|merge]\n"
    "/memory wiki recover [--dry-run|status|resume|backup|rollback <恢复编号>|ignore <claim ID>] [--extra-requests N]"
)


def status(writer):
    from .recovery import _counts, inspect, progress

    prefs = writer.preferences
    settings = prefs.settings()
    enabled = settings.get("memory_wiki") == "on"
    now = writer.clock()
    summary = writer.storage.summary(local_day(now))
    usage = page_usage(writer.storage.repo)
    reads = sum(page.reads for page in usage.values())
    recalls = sum(page.recalls for page in usage.values())
    reasons = [] if enabled else ["mode_off"]
    lines = ["Wiki: " + ("on" if enabled else "off")]
    for stage in STAGES:
        model = prefs.current_selection(settings, stage).status
        lines.append(
            f"{stage}: {model.model or '未选'} · 主机 {model.endpoint_host or '—'} · "
            f"授权 {model.egress or '—'} · 目的地 id {model.destination_id or '—'}"
        )
        if model.reason:
            reasons.append(f"{stage} {model.reason}")
            if model.reason == "model_unsupported":
                lines.append("订阅提供方不支持后台 wiki 整理。")
            if stage == "merge" and model.reason == "no_model":
                lines.append(MERGE_HINT)
        budget = summary["budget"].get(stage, {})
        n = budget.get("requests", 0)
        if n >= LIMIT[stage]:
            reasons.append(stage + "_daily_limit")
        cost = (
            "，".join(f"{unit} {amount:.6f}" for unit, amount in sorted(budget.get("costs", {}).items()))
            or "无已知花费"
        )
        if budget.get("unknown"):
            cost += f"，{budget['unknown']} 次计费未知"
        if budget.get("unpriced"):
            cost += f"，{budget['unpriced']} 次有用量但未定价"
        lines.append(f"上次 {stage}: {summary[stage + '_last'] or '—'} · 今日 {n}/{LIMIT[stage]} 次，{cost}")
        label = "第一段" if stage == "digest" else "第二段"
        if count := summary["deferred"][stage]:
            lines.append(f"{label}最近一次扫描有 {count} 块被放在一边")
        cooldown = summary["backoffs"][stage]
        if cooldown.get("until", 0) > now:
            minutes = ceil((cooldown["until"] - now) / 60)
            duration = f"{minutes // 60} 小时" if minutes % 60 == 0 else f"{minutes} 分钟"
            cause = f"HTTP {cooldown['http']}" if (cooldown.get("http") or 0) >= 400 else cooldown["error"]
            if cooldown["error"] == "invalid_response":
                prefix = f"HTTP {cooldown['http']} " if cooldown.get("http") else ""
                cause = prefix + "未收到模型消息"
            lines.append(f"{label}：{cause}，{duration}后重试")
            reasons.append(f"{stage} backoff")
    if enabled and not reasons and writer.pause in {"busy", "model_unsupported", "destination_changed"}:
        reasons.append(writer.pause)
    if enabled and writer.pause == "merge_input_limit":
        reasons.append("合并输入超过模型窗口，摘要保留待处理")
    queued = "未扫描"
    if enabled:
        changes, paused = writer.source.survey(now, status_only=True)
        queued = str(len(changes))
        if "digest_daily_limit" in paused and "digest_daily_limit" not in reasons:
            reasons.append("digest_daily_limit")
    else:
        paused = {}
        for row in writer.storage.observations().values():
            if row["error"] and row["retry_at"] > now:
                name = row["error"]
                paused[name] = paused.get(name, 0) + 1
    details = "，".join(f"{name} {n}" for name, n in sorted(paused.items()))
    lines.append(f"暂停会话 {sum(paused.values())}" + (f"（{details}）" if details else ""))
    lines.extend(
        [
            f"待扫描会话 {queued} · pending 摘要 {summary['pending']} · merge_skipped {summary['merge_skipped']} · 页面 {summary['pages']}",
            f"页面：{summary['pages']} 页 · 被打开 {reads} 次 · 出现在搜索结果里 {recalls} 次",
            f"已移除含凭据的说法 {summary['dropped_credential_claims']} 条"
            f"（摘要 {summary['dropped_by_stage']['digest']}，合并 {summary['dropped_by_stage']['merge']}）",
            "暂停原因 " + ("，".join(reasons) or "无"),
        ]
    )
    report = inspect(writer)
    if enabled:
        lines.extend(describe_inputs(writer.source, now))
    for stage, failure in summary["recent_errors"].items():
        recovery = f" · 已恢复 {failure['recovered_at']}" if failure.get("recovered_at") else ""
        lines.append(f"最近请求错误 {stage} · {failure['at']} · {failure['error']}{recovery}")
    if not summary["recent_errors"]:
        if summary["last_error"]:
            lines.append(f"最近请求错误 {summary['last_error'].get('error')}（历史记录，时间未知）")
        elif report.counts["ready"]:
            lines.append("最近请求没有报错，但有未写入页面的引用。用 /memory wiki recover --dry-run 核对。")
        else:
            lines.append("最近请求错误 无")
    lines.append(f"合并批次 {_counts(report.passes)} · 操作失败 {sum(report.causes.values())} · "
                 f"版本纠正写入 {report.recovered_checks} · 原因 {_counts(report.causes)}")
    lines.append(f"历史遗漏引用 {report.attempts} 次 · 去重 {len(report.losses)} · "
                 f"当前可恢复 {report.counts['ready']} · {_counts(report.counts)}")
    for batch in writer.storage.supplements():
        lines.append(f"合并 #{batch['pass_id']} · {describe(batch)}")
    lines.append(progress(writer.storage))
    return "\n".join(lines)


def _history_operation(op):
    details = []
    if "skipped" in op:
        details.append(op["skipped"])
    if "chars" in op:
        details.append(f"{op['chars']:,} 字")
    if lost := op.get("lost"):
        details.append(f"{len(lost)} 条新内容没写进 wiki")
    if op.get("repaired") is True:
        details.append("修过一次")
    if "cause" in op:
        details.append(op["cause"])
    check = op.get("version_check")
    if check:
        received = check.get("received_version", check["received_type"])
        details.append(f"{op.get('page', '')} 期望 v{check['expected_version']}，收到 {received}，"
                       f"{check['cause']}，纠错 {check['attempts']} 次 {check['result']}")
    label = f"{op['op']} {op.get('title', '')}"
    return label + (f" ({'，'.join(details)})" if details else "")


def execute(writer, args):
    cmd, *rest = args or ["status"]
    prefs = writer.preferences
    if cmd == "status" and not rest:
        return status(writer), ""
    if cmd == "recover":
        from .recovery import command

        return command(writer, rest)
    if cmd in {"on", "off"} and not rest:
        prefs.mode(cmd == "on")
        if cmd == "off":
            writer.storage.discard_staged(current_controls=prefs.control_ids)
        writer.next_check = 0
    elif cmd == "model" and len(rest) == 2:
        before = prefs.model(prefs.settings(), rest[0])
        prefs.set_model(*rest)
        model = prefs.model(prefs.settings(), rest[0])
        if before != model:
            if rest[0] == "merge":
                writer.storage.requeue_merge(model)
            else:
                writer.storage.requeue_digest(model)
                writer.storage.discard_staged(current_controls=prefs.control_ids)
    elif cmd == "allow" and len(rest) == 2:
        prefs.allow(*rest)
        if rest[0] == "digest":
            writer.storage.discard_staged(current_controls=prefs.control_ids)
    elif cmd == "revoke" and len(rest) <= 1:
        prefs.revoke(*rest)
        if not rest or rest[0] == "digest":
            writer.storage.discard_staged(current_controls=prefs.control_ids)
    elif cmd == "run" and not rest:
        if not prefs.enabled():
            return "", "Wiki is off."
        writer.request()
        return "已安排在下次空闲时运行 wiki 两段整理。", ""
    elif cmd == "pages" and not rest:
        usage = page_usage(writer.storage.repo)
        lines = [
            f"#{logical_id(r.metadata)} {r.metadata['title']} · {r.metadata['summary']} "
            f"· {r.metadata['page_type']} · {r.metadata['scope']} · {r.last_confirmed_at} "
            f"· 打开 {usage.get(logical_id(r.metadata), PageUsage()).reads} 次"
            for r in writer.storage.pages()
        ]
        return "\n".join(lines) or "暂无 wiki 页面。", ""
    elif cmd == "show" and len(rest) == 1:
        key = parse_page_id(rest[0]) or rest[0]
        record = current_page(writer.storage.repo, key)
        if record is None:
            return "", f"No current wiki page {key}."
        lines = [record.content.rstrip(), "", "出处明细"]
        for c in record.metadata["citations"]:
            lines.append(
                f"[{c['number']}] {c['date'] or '日期未知'} · {c['grade']} · {c['ref']}"
                + (f" · {c['excerpt']}" if c.get("excerpt") else "")
            )
        return "\n".join(lines), ""
    elif cmd == "forget" and len(rest) == 1:
        key = parse_page_id(rest[0]) or rest[0]
        record = writer.storage.forget_page(key, writer.clock())
        if record is None:
            return "", f"未找到现行 wiki 页面 {key}。"
        return f"已忘记 wiki 页 #{key} {record.metadata['title']}。", ""
    elif cmd == "history" and len(rest) <= 1:
        limit = int(rest[0]) if rest else 10
        if limit < 1:
            return "", USAGE
        from .losses import skipped_ids
        from .recovery import progress
        lines = []
        for row in writer.storage.history(limit):
            ops = row["operations"]
            lines.append(f"#{row['id']} {row['started_at']} · {row['model']} · {row['status']} "
                         + "、".join(_history_operation(op) for op in ops))
            if row["total"] is not None and (detail := describe(row)):
                lines.append(detail)
            for op in ops:
                if op.get("removed"):
                    lines.append(f"{op['page']} 旧引用减少 {len(op['removed'])}，原引用全失 {op['uncited_lines']} 行")
            failures = [op for op in ops if "skipped" in op]
            if failures:
                ids = set(json.loads(row["digest_ids"]))
                lost = set().union(*(skipped_ids(op, ids) for op in failures))
                lines.append(f"操作失败 {sum(op.get('count', 1) for op in failures)} · 涉及新引用 {len(lost)} 条")
            if row["error_type"]:
                lines.append(f"失败原因 {row['error_type']}")
        if lines:
            lines.append(progress(writer.storage))
        return "\n".join(lines) or "暂无合并。", ""
    elif cmd == "undo" and len(rest) == 1:
        pass_id = int(rest[0].lstrip("#"))
        skipped = writer.storage.undo(pass_id, writer.clock())
        return f"已撤销 wiki 合并 #{pass_id}。" + (" 已跳过：" + "、".join(skipped) if skipped else ""), ""
    else:
        return "", USAGE
    return status(writer), ""
