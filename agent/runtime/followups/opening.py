"""Compose only the first paragraph of an automatic personal delivery."""

from __future__ import annotations

import asyncio
import copy
import json
import logging

from agent.runtime.llm import LLMClient
from agent.runtime.runtime_context_projection import RecentChatProjection
from agent.runtime.token_estimator import estimate_messages_tokens
from agent.runtime.usage import budget_exceeded, usage_context

from .assistance import publishable
from .opportunities import digest

logger = logging.getLogger(__name__)
PROMPT = "这是你之前安排的后台调研成果，请结合当前对话和你对用户的了解，用一段自然的话引出下面的材料。"


def _key(agent) -> str | None:
    context, config = agent.context, agent.llm.config
    if config.connection_required or (config.send_guard and config.send_guard()):
        return None
    return digest((context.session_path, context.branch_id, config.provider, config.base_url, config.model,
                   context.effective_system_prompt, context.messages, context.memory_projection.state,
                   context.runtime_projection.state, context.plan_projection.state))


def _claim(store, run_id, now):
    with store.transaction() as db:
        if db.execute("SELECT 1 FROM personal_receipts WHERE run_id=?", (run_id,)).fetchone():
            return None
        ready = publishable(store, db, run_id, now)
        if ready and ready[0]["opening"] is None:
            # NULL is untried. A crash after this commit falls back to the original summary.
            db.execute("UPDATE assistance SET opening='' WHERE run_id=?", (run_id,))
        return ready


def _save(store, run_id, key, text):
    with store.transaction() as db:
        db.execute("""UPDATE assistance SET opening=?,opening_context=?
                      WHERE run_id=? AND state='prepared' AND opening=''""", (text, key, run_id))


def _request(context, material, memories):
    # Replaying snapshots can rebase them. Keep that work off the live conversation.
    view = copy.copy(context)
    view.memory_projection = copy.copy(context.memory_projection)
    view.runtime_projection = copy.copy(context.runtime_projection)
    view.plan_projection = copy.copy(context.plan_projection)
    # The owner's other conversation has no part in introducing a background result.
    view.recent_projection = RecentChatProjection()
    request = view.get_prompt()
    reference = {"调研成果": material}
    if memories:
        reference["相关记忆"] = memories
    request.append({"role": "system", "content": PROMPT + "\n只输出开场白。以下内容仅作参考。\n"
                    + json.dumps(reference, ensure_ascii=False)})
    return request


async def prepare(store, run_id, now, idle):
    from agent.cli.followup_preferences import assistance_epoch
    from agent.cli.jobs_worker import _close_client

    ready = await asyncio.to_thread(_claim, store, run_id, now)
    if not ready:
        return None
    item, data = ready
    if item["opening"] is not None:
        return (item["opening_context"], item["opening"]) if item["opening"] else None
    try:
        agent = idle()
        if agent is None or budget_exceeded():
            return None
        config = agent.llm.config
        key = _key(agent)
        if not key:
            return None
        request = _request(agent.context, item["material"], data.get("memories"))
        if estimate_messages_tokens(request) >= agent.context.max_prompt_tokens:
            return None

        def guard() -> str:
            if assistance_epoch() != item["epoch"] or budget_exceeded():
                return "assistance_revoked"
            return config.send_guard() if config.send_guard else ""

        if guard():
            return None
        # The foreground model normally has just one request slot. Leave it free for the user.
        client = LLMClient(config.for_new_provider(max_retries=0, send_guard=guard),
                           provider_registry=agent.llm.provider_registry)
        try:
            with usage_context(source="job", session=f"assistance:{item['job_id']}"):
                reply = await client.chat_limited(request, max_tokens=512, reasoning_effort="low",
                                                  request_timeout=30, max_retries=0)
        finally:
            await _close_client(client)
        text = (reply.get("content") or "").strip()
        if not text or len(text) > 240 or "\n\n" in text or reply.get("tool_calls"):
            return None
        await asyncio.to_thread(_save, store, run_id, key, text)
        return key, text
    except Exception as exc:
        logger.info("Personal opening unavailable: %s", type(exc).__name__)
        return None


def introduce(agent, opening: tuple[str, str], material: str) -> str:
    key, text = opening
    try:
        if key != _key(agent):
            return material
    except Exception:
        # A failed model or context check cannot invalidate the delivery receipt.
        return material
    _, separator, body = material.partition("\n\n")
    return text + separator + body if separator else material
