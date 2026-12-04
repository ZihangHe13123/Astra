"""Chinese item projections for the jobs tool and desktop, without evidence text."""

from .timing import local_zone, stamp

KINDS = {"event": "事件", "commitment": "承诺"}
STATES = {"open": "待提", "firing": "正在提", "mentioned": "已提", "closed": "已结束"}
PLANS = {"push": "到时在个人对话里提", "attach": "下次说话时提"}
REASONS = {"done": "办完了", "cancelled": "取消了", "dismissed": "不用跟了", "expired": "过期了",
           "not_needed": "到点时已不需要"}


def item_view(item: dict) -> dict:
    tz = local_zone()
    return {"id": item["id"], "kind": KINDS[item["kind"]], "what": item["what"], "state": STATES[item["state"]],
            "event_at": stamp(item["event_at"], tz, date_only=item["all_day"]),
            "plan_at": stamp(item["plan_at"], tz), "plan_how": PLANS[item["plan_how"]],
            "closed_reason": REASONS.get(item["closed_reason"], "")}
