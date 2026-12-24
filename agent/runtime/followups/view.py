"""Chinese item projections for the jobs tool and desktop, without evidence text."""

from .timing import local_zone, stamp

KINDS = {"event": "事件", "commitment": "承诺", "followup": "后台跟进"}
STATES = {"open": "待提", "firing": "正在提", "mentioned": "已提", "closed": "已结束"}
PLANS = {"push": "到时在个人对话里提", "attach": "下次说话时提", "check": "下次检查"}
REASONS = {"done": "办完了", "cancelled": "取消了", "dismissed": "不用跟了", "expired": "过期了",
           "not_needed": "到点时已不需要"}
CHECKED = {"done": "已查到", "expired": "没查到新消息", "unchecked": "没查成",
           "unchecked_unauthorized": "没查成：执行模型未授权", "unchecked_unavailable": "没查成：执行模型不可用"}


def item_view(item: dict) -> dict:
    tz = local_zone()
    view = {"id": item["id"], "kind": KINDS[item["kind"]], "what": item["what"], "state": STATES[item["state"]],
            "event_at": stamp(item["event_at"], tz, date_only=item["all_day"]),
            "plan_at": stamp(item["plan_at"], tz), "plan_how": PLANS[item["plan_how"]],
            "closed_reason": REASONS.get(item["closed_reason"], "")}
    if item["kind"] == "followup":
        view.update(state={"open": "待查", "firing": "正在查"}.get(item["state"], view["state"]),
                    window={"from": stamp(item["window_from"], tz), "to": stamp(item["window_to"], tz)},
                    checks=f"已查 {item['checks_done']}/4",
                    last_report_at=stamp(item["last_report_at"], tz) if item["last_report_at"] is not None else "",
                    flags=[label for key, label in (("waiting", "你在等它"), ("urgent", "紧急")) if item[key]],
                    closed_reason=CHECKED.get(item["closed_reason"], view["closed_reason"]))
    return view
