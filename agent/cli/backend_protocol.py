"""NDJSON input and request/reply frames shared by the desktop and terminal backend."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.cli.appshot_admission import AppshotAdmission
    from agent.runtime.react import ReActAgent
    from agent.runtime.user_questions import UserQuestionBroker
    from agent.ui.submissions import Submissions


async def read_frames(readline: Callable[[], str], send: Callable[[dict], None]) -> AsyncIterator[dict]:
    """Read the next frame only after the caller finishes dispatching the current one."""
    while line := await asyncio.to_thread(readline):
        line = line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(frame, dict):
            yield frame
        else:
            send({"type": "error", "message": "Invalid backend event: expected a JSON object."})
            send({"type": "done"})


def reject_regenerating_input(frame: dict, submissions: Submissions, send: Callable[[dict], None]) -> bool:
    """While a response is regenerating, keep control replies and /cancel available."""
    kind = frame.get("type")
    if kind in {"message", "image"}:
        sid = frame.get("submission_id")
        if sid:
            receipt = submissions.begin(frame)
            send(receipt if receipt is not None else submissions.finish(sid, False))
        else:
            send({"type": "tool_result", "name": "retry", "output": "", "code": "",
                  "error": "Wait for regeneration or stop it before sending a message."})
        return True
    if kind == "command" and str(frame.get("cmd", "")).strip().split(maxsplit=1)[:1] != ["/cancel"]:
        send({"type": "tool_result", "name": "retry", "output": "", "code": "",
              "error": "Wait for regeneration or stop it before changing the conversation."})
        return True
    return False


async def answer_ui_query(frame: dict, agent: ReActAgent, send: Callable[[dict], None]) -> None:
    from agent.ui.queries import query

    request_id = str(frame.get("request_id", ""))[:128]
    try:
        result = await asyncio.to_thread(query, frame, agent=agent)
        send({"type": "ui_query_result", "request_id": request_id, "result": result, "error": ""})
    except Exception as exc:
        send({"type": "ui_query_result", "request_id": request_id, "result": None, "error": str(exc)})


def handle_approval_reply(frame: dict, resolve: Callable[..., bool]) -> None:
    request_id = str(frame.get("request_id") or "")
    decision = str(frame.get("decision") or "deny").lower()
    delivery_id = frame.get("delivery_id")
    resolve(request_id, decision, delivery_id=delivery_id if isinstance(delivery_id, str) else "")


def send_submission_status(
    frame: dict, submissions: Submissions, appshots: AppshotAdmission, send: Callable[[dict], None],
) -> None:
    sid = frame.get("submission_id")
    if isinstance(sid, str) and len(sid) <= 128:
        send(submissions.status(sid) if sid in submissions.records else appshots.status(sid))


def handle_question_reply(frame: dict, broker: UserQuestionBroker, send: Callable[[dict], None]) -> None:
    kind = frame["type"]
    request_id = str(frame.get("request_id") or "")
    if kind == "user_question_editing":
        editing = frame.get("editing")
        if isinstance(editing, bool):
            broker.set_editing(request_id, editing)
        return
    if kind == "user_question_cancel":
        accepted, reason = broker.cancel(request_id, "The user dismissed the question request.")
        retryable = False
    else:
        # Never silently discard an attempted change to the destination.
        answers = {"answers": frame.get("answers")}
        for key in ("move_to", "move", "workspace"):
            if key in frame:
                answers[key] = frame[key]
        accepted, reason, retryable = broker.resolve(request_id, answers)
    if not accepted:
        send({"type": "user_question_response_rejected", "request_id": request_id,
              "reason": reason, "retryable": retryable})
