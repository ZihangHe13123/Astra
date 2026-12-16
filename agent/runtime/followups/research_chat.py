"""One private, in-memory conversation per public assistance job."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from pathlib import Path

from agent.core.msg import ContentBlock, Msg
from agent.runtime.llm import LLMClient
from agent.runtime.prompt_budget import prompt_token_budget
from agent.runtime.react import ReActAgent

from .public_research import PublicResearch

FINAL_JSON = """Research is over. Do not request tools. Use completed evidence only.
Return exactly one final JSON object as specified by the system: suggest, publish or silent.
Include only verified source IDs. If the evidence is insufficient return {"action":"silent"}.
No prose, commentary, Markdown fences or additional actions."""


def work_seconds(seconds: float) -> float:
    """Leave 90s in a normal 15-minute occurrence, proportionally less for shorter jobs."""
    return seconds - min(90.0, seconds / 4)


class _Stopped(Exception):
    """A revoked, exhausted or unauthorized turn has no deliverable."""


class ResearchClient(LLMClient):
    """Count provider turns, including retries and the agent's final synthesis."""

    def __init__(self, config, research: PublicResearch, rounds: int, usage: dict):
        super().__init__(config)
        self.research = research
        self.rounds = rounds
        self.usage = usage
        self.stopped = False
        self.work_window: asyncio.Timeout | None = None
        self.final_started = False

    async def chat_stream(self, messages, tools=None, tool_choice=None, omit_tool_choice=False,
                          generation_overrides=None):
        if self.stopped or self.final_started or self.usage["requests"] >= self.rounds or self.research.guard():
            self.stopped = True
            raise _Stopped
        self.usage["requests"] += 1
        self.research.remaining_rounds = self.rounds - self.usage["requests"]
        final = not tools or self.research.closed or not self.research.remaining_rounds
        if final:
            # Disarm only the research cutoff. The occurrence deadline still owns this
            # one in-flight synthesis, including provider cleanup. Never send it twice.
            self.final_started = True
            self.research.closed = True
            if self.work_window is not None and not self.work_window.expired():
                self.work_window.reschedule(None)
            tools = []
            tool_choice = None
            messages = [*messages, {"role": "user", "content": FINAL_JSON}]
        allowed = {tool["function"]["name"] for tool in tools or []}
        events = super().chat_stream(messages, tools, tool_choice, omit_tool_choice, generation_overrides)
        async with aclosing(events) as stream:
            async for event in stream:
                if event["type"] in ("done", "tool_calls"):
                    tokens = event.get("usage") or {}
                    for key in ("prompt_tokens", "completion_tokens"):
                        self.usage[key] += int(tokens.get(key) or 0)
                    self.usage["cache_hit_tokens"] += int(tokens.get("prompt_cache_hit_tokens")
                                                          or tokens.get("cache_hit_tokens") or 0)
                    if any(call.get("name") not in allowed for call in event.get("calls") or []):
                        self.stopped = True
                        raise _Stopped
                yield event


async def run_chat(client: ResearchClient, prompt: str, data: dict, run: dict, progress: Path, seconds: int) -> str:
    """Use the normal conversation loop without a session path, project context or foreground hooks."""
    config = client.config
    research = client.research
    registry = research.conversation_tools()
    names = set(registry.tool_names)
    agent = ReActAgent("proactive-research", client, registry, system_prompt=prompt,
                       max_iterations=client.rounds, tool_concurrency=1, progressive_tools=False,
                       timing_log_enabled=False, query_profile_enabled=False, turn_timeout_seconds=seconds)
    agent.stop_response_instruction = "Use only completed evidence and follow the system's JSON response format."
    agent.tool_allowlist = names
    agent._sandbox = research.sandbox
    agent.context.max_prompt_tokens = prompt_token_budget(
        config.context_limit or 16384, config.max_tokens, model=config.model, provider=config.provider,
        auto_compact_token_limit=config.auto_compact_token_limit,
    )
    # Keep the selected evidence in scope. No additional summarizer calls in a bounded one-shot.
    agent.context.compressor = None
    msg = Msg(sender="user", role="user", content=[ContentBlock.text(json.dumps(data, ensure_ascii=False))],
              metadata={"source": "scheduled_job", "request_id": run["id"]})
    try:
        window = asyncio.timeout(work_seconds(seconds))
        client.work_window = window
        try:
            async with window:
                async for event in agent.reply_stream(msg):
                    progress.touch()
                    if event.get("code") == "turn_budget_exhausted":
                        return ""
        except TimeoutError:
            if not window.expired():
                raise
        finally:
            client.work_window = None
        task = asyncio.current_task()
        if task and task.cancelling():
            raise asyncio.CancelledError
        if client.stopped or not agent.context.messages:
            return ""
        if window.expired():
            # The interrupted history can end mid-tool. Only carry completed sources into one
            # new, tool-free synthesis, subject to the same guard and remaining request limit.
            if research.sources and not client.final_started and client.usage["requests"] < client.rounds:
                snapshot = {**data, "public_research": False, "public_sources": research.sources}
                messages = [{"role": "system", "content": prompt},
                            {"role": "user", "content": json.dumps(snapshot, ensure_ascii=False)}]
                async with aclosing(client.chat_stream(messages, tools=[])) as stream:
                    async for event in stream:
                        progress.touch()
                        if event["type"] == "done":
                            return str(event.get("content") or "")
            return ""
        last = agent.context.messages[-1]
        if last.get("role") != "assistant" or last.get("tool_calls"):
            return ""
        return str(last.get("content") or "")
    except _Stopped:
        return ""
    finally:
        agent.end_session("proactive_research_finished")
        await agent.close_external_memory()
