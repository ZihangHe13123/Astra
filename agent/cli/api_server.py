"""Astra OpenAI-compatible API server.

Exposes the ReAct agent through a standard /v1/chat/completions endpoint
so external tools (AstrBot, Hermes, curl) can use Astra as a drop-in
LLM provider with full tool capabilities.

Usage:
    python -m agent.cli.api_server                  # 127.0.0.1:8900
    ASTRA_API_PORT=9000 python -m agent.cli.api_server
    ASTRA_API_KEY=<secret> ASTRA_API_HOST=0.0.0.0 python -m agent.cli.api_server

ASTRA_API_KEY, when set, requires Authorization: Bearer <secret> on the model
and health endpoints. Job webhooks always require a job-specific signature.
Non-loopback bindings require an API key. Without a key the Host header must
name localhost, 127.0.0.1 or [::1]. Browser-origin model requests also require
configured authentication, including on loopback.

Endpoints:
    GET  /v1/models              — list available models
    POST /v1/chat/completions    — chat completion (streaming + non-streaming)
    GET  /health                 — health check
    POST /v1/jobs/{id}/webhook   — enqueue a signed delivery
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

# Keep direct script launches working as well as the documented module entry.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

if __name__ == "__main__":
    from agent.launcher.locking import protect_backend
    protect_backend()

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from agent.cli.context_index_preferences import load_context_index_preferences
from agent.cli.jobs_webhook import WEBHOOK_PATH, receive as receive_job_webhook
from agent.cli.sessions import (
    ChannelSessionReadOnly,
    SessionNameError,
    api_session_path,
    require_writable_session_name,
    validate_api_session_id,
)
from agent.runtime.context import AgentContext
from agent.runtime.context_compressor import ContextCompressor
from agent.runtime.context_index import create_context_index_broker
from agent.runtime.context_index.workspace import resolve_workspace
from agent.runtime.conversation_folder import rebind_system_context
from agent.runtime.session_recall import hide_turn_messages, restore_turn_messages, turn_messages
from agent.runtime.session_store import SessionWriteConflict
from agent.runtime.tools.context_index import register_context_index_tools

if TYPE_CHECKING:
    from agent.runtime.react import ReActAgent
    from agent.runtime.session_recall import SessionRecall

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
logger = logging.getLogger("astra.api")

# ---------------------------------------------------------------------------
# Globals — populated during startup
# ---------------------------------------------------------------------------
_agent: ReActAgent | None = None
_agent_lock = asyncio.Lock()
_sessions: dict[str, AgentContext] = {}
_session_recall: SessionRecall | None = None


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            return address.ipv4_mapped.is_loopback
        return address.is_loopback
    except ValueError:
        return False


def _configured_api_key() -> str:
    return os.getenv("ASTRA_API_KEY", "").strip()


def _validate_bind_host(host: str) -> None:
    if not _is_loopback(host) and not _configured_api_key():
        raise RuntimeError("ASTRA_API_KEY is required for a non-loopback ASTRA_API_HOST")


def _local_api_host(host: str) -> bool:
    """Match a local Host field with an optional port, including bracketed IPv6."""
    match = re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", host, re.ASCII | re.IGNORECASE)
    return match is not None and (match[1] is None or int(match[1]) <= 65535)


def _authorize(request: Request) -> JSONResponse | None:
    """Reject requests before parsing input or touching model/session state."""
    key = _configured_api_key()
    if key:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(token.encode(), key.encode()):
            return None
        return JSONResponse(
            {"error": {"message": "Invalid or missing API key", "type": "authentication_error"}},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    # An ASGI launcher may set its own host without calling main(). Validate
    # the accepted socket address as well; do not trust forwarded headers.
    server = getattr(request, "scope", {}).get("server")
    if server and not _is_loopback(str(server[0])):
        return JSONResponse(
            {"error": {"message": "API authentication is required for this binding", "type": "server_error"}},
            status_code=503,
        )
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or not _local_api_host(hosts[0]):
        return JSONResponse(
            {"error": {"message": "A local Host header is required without an API key", "type": "invalid_request_error"}},
            status_code=421,
        )
    if "origin" in request.headers:
        return JSONResponse(
            {"error": {"message": "Browser requests require API authentication", "type": "authentication_error"}},
            status_code=403,
        )
    return None


def _current_memory_session() -> str:
    """Match the backend's branch-specific memory scope."""
    if _agent is None:
        return ""
    return _agent.context.session_scope


def _api_session_recall():
    """Return the lazy Session Recall writer shared by API turns."""
    global _session_recall
    if _session_recall is None:
        from agent.runtime.session_recall import SessionRecall

        recall = SessionRecall()
        recall.init_db()
        _session_recall = recall
    return _session_recall


# ---------------------------------------------------------------------------
# Bootstrap — mirrors backend.py initialization
# ---------------------------------------------------------------------------
async def _execution_sandbox(workdir: str):
    from agent.cli.sandbox_preferences import startup_sandbox

    # The API has no interactive host approval broker. An automatic selection
    # must never grant host execution, even on Windows or after a failed probe.
    return await startup_sandbox(
        timeout=30, workdir=workdir, warn=logger.warning,
        allow_automatic_host=False, verify_native=False,
    )


async def _bootstrap_agent():
    """Initialize the ReAct agent with full tool stack."""
    from agent.cli.backend import (
        configured_model_catalog,
        is_local_url,
        load_project_env,
        read_selected_model,
    )
    from agent.cli.vision_tile_preferences import load_vision_tiles_enabled
    from agent.runtime.llm import LLMClient, LLMConfig
    from agent.runtime.memory import MemoryStore
    from agent.runtime.prompts import DEFAULT_SYSTEM_PROMPT
    from agent.runtime.react import ReActAgent
    from agent.runtime.skills import SkillStore
    from agent.runtime.tools.registry import ToolRegistry

    load_project_env(PROJECT_ROOT)

    # Resolve model
    catalog = configured_model_catalog()
    selected = read_selected_model()
    entry = (
        catalog.resolve_persisted(selected)
        or catalog.resolve(os.getenv("LLM_MODEL", ""))
        or (catalog.entries[0] if catalog.entries else None)
    )
    if entry is None:
        raise RuntimeError("No configured model. Check models.yaml.")

    api_key = entry.profile.api_key()
    if not api_key and (is_local_url(entry.base_url) or not entry.profile.api_key_env):
        api_key = "local"
    if not api_key:
        raise RuntimeError(f"{entry.profile.api_key_env} not set for {entry.model_id}")

    llm_config = LLMConfig(
        provider=entry.profile.provider,
        model=entry.model_id,
        api_key=api_key,
        base_url=entry.base_url,
        capabilities=entry.profile.capabilities,
        **entry.profile.generation_settings(),
    )

    from agent.cli.mode_preferences import apply_reasoning_effort

    llm = LLMClient(apply_reasoning_effort(llm_config))
    tools = ToolRegistry()
    memory_store = MemoryStore()
    skill_store = SkillStore()
    context_index_broker = create_context_index_broker(
        load_context_index_preferences(), os.getcwd()
    )
    context_index_broker.start_background(memory_store.path)

    # The API exposes a subset of the interactive tool families.
    from agent.runtime.tools.image import register_image_tools, select_vision_tiles_from_holder
    from agent.runtime.tools.memory import register_memory_tools
    from agent.runtime.tools.session_recall import register_session_recall_tools
    from agent.runtime.tools.skills import register_skill_tools
    from agent.runtime.tools.web import register_web_tools
    from agent.runtime.tools.workspace import register_workspace_tools
    router = await _execution_sandbox(os.getcwd())
    # Bind the fixed backend directly. The API has no mode switches or
    # separate Minimal-mode host Bash sidecar.
    sandbox = router.current
    agent_holder = {}
    register_workspace_tools(tools, sandbox, workdir=os.getcwd())
    register_memory_tools(tools, memory_store, session_id=_current_memory_session,
                          messages=lambda: _agent.context.messages if _agent is not None else [],
                          external=lambda: _agent.external_memory_provider if _agent is not None else None)
    register_skill_tools(tools, skill_store)
    register_session_recall_tools(tools)
    register_context_index_tools(tools, context_index_broker)
    register_web_tools(tools, sandbox)
    register_image_tools(
        tools,
        workdir=os.getcwd(),
        select_tiles=lambda tile_set_id, tile_ids: select_vision_tiles_from_holder(
            agent_holder,
            tile_set_id,
            tile_ids,
        ),
    )

    # Build system prompt with persona
    system_prompt = DEFAULT_SYSTEM_PROMPT

    agent = ReActAgent(
        name="Astra",
        llm_client=llm,
        tool_registry=tools,
        system_prompt=system_prompt,
        max_iterations=30,
        memory_store=memory_store,
        skill_store=skill_store,
        context_index_broker=context_index_broker,
    )
    agent._sandbox = router
    agent.set_vision_tiles_enabled(load_vision_tiles_enabled())
    agent_holder["agent"] = agent

    logger.info(
        "Agent ready: model=%s base_url=%s tools=%d",
        entry.model_id, entry.base_url, len(tools.tool_names),
    )
    return agent


# ---------------------------------------------------------------------------
# OpenAI-compatible handlers
# ---------------------------------------------------------------------------
async def health(request: Request) -> JSONResponse:
    denied = _authorize(request)
    if denied is not None:
        return denied
    return JSONResponse({"status": "ok", "agent": _agent is not None})


async def list_models(request: Request) -> JSONResponse:
    denied = _authorize(request)
    if denied is not None:
        return denied
    model_id = _served_model()
    return JSONResponse({
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "astra",
            }
        ],
    })


def _served_model() -> str:
    llm = getattr(_agent, "llm", None)
    value = getattr(llm, "model", None) or getattr(getattr(llm, "config", None), "model", None)
    return value if isinstance(value, str) and value else "astra"


@dataclass(frozen=True)
class ChatInput:
    text: str
    blocks: list
    history: list[dict]


def _chat_input(body: dict, session_id: str | None) -> str | ChatInput:
    from agent.core.msg import ContentBlock

    options = body.get("stream_options")
    if options is not None and (not isinstance(options, dict) or
                                ("include_usage" in options and not isinstance(options["include_usage"], bool))):
        raise ValueError("stream_options must be an object with an optional boolean include_usage")

    requested = body.get("model", "astra")
    if requested not in {"astra", _served_model()}:
        raise ValueError(f"Unknown model {requested!r}; this endpoint serves {_served_model()!r}")
    messages = body["messages"]
    if not messages or messages[-1]["role"] != "user":
        raise ValueError("messages must end with a user message")
    if session_id is not None and len(messages) != 1:
        raise ValueError("Astra session_id accepts one new user message; omit session_id to submit full history")
    clean = []
    for message in messages:
        role = message["role"]
        if role not in {"system", "developer", "user", "assistant"} or message.get("tool_calls") or message.get("function_call"):
            raise ValueError("Client tool execution history is unsupported; submit text history without tool calls")
        content = message.get("content")
        if content is None and role == "assistant":
            continue
        if isinstance(content, list):
            if role != "user":
                raise ValueError("Only user messages accept multimodal content")
            parts = []
            for block in content:
                if block["type"] == "text":
                    parts.append({"type": "text", "text": block["text"]})
                elif block["type"] == "image_url":
                    image = block.get("image_url")
                    if not isinstance(image, dict) or not isinstance(image.get("url"), str):
                        raise ValueError("image_url must contain a URL string")
                    if not image["url"].startswith(("http://", "https://", "data:image/")):
                        raise ValueError("Unsupported image URL scheme")
                    detail = image.get("detail", "auto")
                    if not isinstance(detail, str) or detail not in {"auto", "low", "high"}:
                        raise ValueError("Unsupported image detail")
                    parts.append({"type": "image_url", "image_url": {"url": image["url"], "detail": detail}})
                else:
                    raise ValueError(f"Unsupported content part: {block['type']}")
            content = parts
        # Whitelist canonical input fields: no imported grants, tool receipts or execution metadata.
        clean.append({"role": role, "content": content})
    latest = clean[-1]["content"]
    blocks = ([ContentBlock.text(latest)] if isinstance(latest, str) else [
        ContentBlock.text(part["text"]) if part["type"] == "text" else
        ContentBlock.image_url(part["image_url"]["url"], part["image_url"]["detail"]) for part in latest])
    if not blocks or not any(block.data.get("text", "").strip() or block.type == "image_url" for block in blocks):
        raise ValueError("No user content found")
    text = "\n".join(block.data["text"] for block in blocks if block.type == "text") or "[Image]"
    return latest if isinstance(latest, str) and len(clean) == 1 else ChatInput(text, blocks, clean[:-1])


def _validate_chat_body(body: Any) -> dict[str, Any]:
    """Validate consumed fields while allowing ordinary OpenAI history fields."""
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")
    if not isinstance(body.get("stream", False), bool):
        raise ValueError("stream must be a boolean")
    if not isinstance(body.get("model", "astra"), str):
        raise ValueError("model must be a string")
    if "messages" not in body:
        raise ValueError("messages is required")
    messages = body["messages"]
    if not isinstance(messages, list):
        raise ValueError("messages must be an array")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise ValueError("Each message must be an object with a string role")
        content = message.get("content")
        # Assistant tool-call messages commonly have null content.
        if content is None and message["role"] != "user":
            continue
        if isinstance(content, str):
            continue
        if not isinstance(content, list):
            raise ValueError("Message content must be text or an array of content parts")
        for block in content:
            if not isinstance(block, dict) or not isinstance(block.get("type"), str):
                raise ValueError("Each content part must be an object with a string type")
            if block["type"] == "text" and not isinstance(block.get("text"), str):
                raise ValueError("Text content parts must contain a text string")
    return body


def _request_session_id(
    body: dict[str, Any],
    headers: Mapping[str, str],
) -> str | None:
    """Resolve and validate the optional Astra API session extension."""
    present_in_body = "session_id" in body
    raw = body.get("session_id") if present_in_body else headers.get("X-Astra-Session-Id")
    if raw is None and not present_in_body:
        return None
    if not isinstance(raw, str):
        raise SessionNameError("session_id must be a string")
    session_id = validate_api_session_id(raw)
    require_writable_session_name(session_id)
    return session_id


async def chat_completions(request: Request) -> Any:
    """Handle POST /v1/chat/completions."""
    denied = _authorize(request)
    if denied is not None:
        return denied
    if _agent is None:
        return JSONResponse(
            {"error": {"message": "Agent not initialized", "type": "server_error"}},
            status_code=503,
        )

    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse(
            {"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}},
            status_code=400,
        )

    try:
        body = _validate_chat_body(body)
        session_id = _request_session_id(body, request.headers)
        user_input = _chat_input(body, session_id)
    except ChannelSessionReadOnly as exc:
        failure = TurnFailed(400, str(exc), exc.code, "invalid_request_error")
        return JSONResponse(failure.payload(), status_code=failure.status)
    except (SessionNameError, ValueError) as exc:
        return JSONResponse(
            {"error": {"message": str(exc), "type": "invalid_request_error"}},
            status_code=400,
        )
    stream = body.get("stream", False)

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    model = _served_model()
    session_headers = (
        {"X-Astra-Session-Id": quote(session_id, safe="._-")}
        if session_id is not None
        else {}
    )

    if stream:
        return StreamingResponse(
            _stream_response(completion_id, created, model, user_input, session_id,
                             include_usage=bool((body.get("stream_options") or {}).get("include_usage"))),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                **session_headers,
            },
        )

    # Non-streaming: collect full response
    try:
        usage: dict = {}
        response_text = await _run_agent(user_input, session_id, usage=usage)
    except TurnFailed as failure:
        logger.warning("API turn failed code=%s status=%d", failure.code, failure.status)
        return JSONResponse(failure.payload(), status_code=failure.status, headers=session_headers)
    except Exception as e:
        logger.exception("Agent error")
        failure = _raised_failure(e)
        return JSONResponse(failure.payload(), status_code=failure.status, headers=session_headers)

    response_payload = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": response_text},
                "finish_reason": "stop",
            }
        ],
        "usage": usage or None,
    }
    if session_id is not None:
        response_payload["session_id"] = session_id
    return JSONResponse(response_payload, headers=session_headers)


def _context_for_session(session_id: str | None) -> AgentContext:
    """Build or load an isolated API context from the parked agent context."""
    if _agent is None:
        raise RuntimeError("Agent not initialized")
    path = api_session_path(session_id) if session_id is not None else None
    if session_id is not None and path is not None:
        cached = _sessions.get(session_id)
        if cached is not None:
            if cached.matches_saved_head(path):
                return cached
            _sessions.pop(session_id)

    template = _agent.context
    context = AgentContext(
        system_prompt=template.system_prompt,
        max_messages=template.max_messages,
        max_prompt_tokens=template.max_prompt_tokens,
        show_reasoning=template.show_reasoning,
        compaction_enabled=template.compaction_enabled,
    )
    context.persona_id = template.persona_id
    context.persona_definition_version = template.persona_definition_version
    context.persona_state_revision = template.persona_state_revision
    context.persona_active_mode = template.persona_active_mode
    context.persona_relationship_context = template.persona_relationship_context
    context.persona_affect = template.persona_affect
    context.tool_risk_provider = template.tool_risk_provider
    context.set_stable_system_suffix(getattr(template, "_stable_system_suffix", ""))
    context.set_tools_token_cost(getattr(template, "_tools_token_cost", 0))
    context.compressor = ContextCompressor(
        _agent.llm,
        hooks=getattr(_agent.tools, "hooks", None),
    )

    if session_id is not None and path is not None:
        context.set_session(str(path))
        context.load()
        rebind_system_context(context, "api")
        _sessions[session_id] = context
    return context


async def _agent_events(user_text: str | ChatInput, session_id: str | None, usage: dict | None = None):
    """Yield one agent turn while owning context swap and persistence."""
    from agent.core.msg import ContentBlock, Msg

    async with _agent_lock:
        if _agent is None:
            raise RuntimeError("Agent not initialized")
        previous = _agent.context
        context = _context_for_session(session_id)
        initial_usage = (context.total_prompt_tokens, context.total_completion_tokens)
        if isinstance(user_text, ChatInput):
            for message in user_text.history:
                if message["role"] == "user":
                    context.add_user(message["content"])
                else:
                    context.add_assistant_raw(dict(message))
            blocks = user_text.blocks
            log_text = user_text.text
        else:
            blocks = [ContentBlock.text(user_text)]
            log_text = user_text
        previous_memory_state = (
            getattr(_agent, "memory_store", None),
            getattr(_agent, "memory_router", None),
            getattr(_agent, "memory_retainer", None),
        )
        previous_allowlist = getattr(_agent, "tool_allowlist", None)
        _agent.context = context
        if session_id is None:
            _agent.memory_store = None
            _agent.memory_router = None
            _agent.memory_retainer = None
            stateless_tools = (
                set(previous_allowlist)
                if previous_allowlist is not None
                else {
                    name
                    for name in _agent.tools.tool_names
                    if (
                        (tool := _agent.tools.get(name)) is not None
                        and tool.expose_by_default
                    )
                }
            )
            stateless_tools.discard("memory")
            _agent.tool_allowlist = stateless_tools
        msg = Msg(
            sender="user",
            role="user",
            content=blocks,
        )
        recall = None
        recall_session_id = ""
        assistant_chunks: list[str] = []
        write_conflicted = False
        hidden_token = None
        try:
            if session_id is not None:
                try:
                    recall = _api_session_recall()
                    source_key = Path(context.session_path).stem
                    workspace = resolve_workspace(Path(os.getcwd()))
                    recall_session_id = recall.get_or_create_session(
                        source_key,
                        title=source_key,
                        personality=context.persona_id,
                        workspace_key=workspace.key,
                        workspace_root=workspace.root,
                    )
                    message_id = recall.log_message(recall_session_id, "user", log_text)
                    # session_search must not hand this turn its own request back.
                    hidden_token = hide_turn_messages(turn_messages(recall, message_id))
                except Exception:
                    recall = None
                    logger.exception("session recall: API user logging failed")
            reply_events = _agent.reply_stream(msg)
            try:
                async for event in reply_events:
                    if event.get("type") == "chunk":
                        assistant_chunks.append(str(event.get("content") or ""))
                    yield event
                if recall is not None and recall_session_id and assistant_chunks:
                    try:
                        recall.log_message(
                            recall_session_id,
                            "assistant",
                            "".join(assistant_chunks),
                        )
                    except Exception:
                        logger.exception("session recall: API assistant logging failed")
            finally:
                await reply_events.aclose()
            if usage is not None:
                prompt = context.total_prompt_tokens - initial_usage[0]
                completion = context.total_completion_tokens - initial_usage[1]
                if prompt or completion:
                    usage.update(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion)
        except SessionWriteConflict:
            write_conflicted = True
            raise
        finally:
            if hidden_token is not None:
                restore_turn_messages(hidden_token)
            try:
                if session_id is not None and not write_conflicted:
                    context.save()
            finally:
                # The conflict can arise inside reply_stream or on the final
                # flush above. Retain the conflict copy; only a new client
                # request may load the current journal and start another turn.
                if (session_id is not None and (write_conflicted or context.session_write_conflicted)
                        and _sessions.get(session_id) is context):
                    _sessions.pop(session_id)
                (
                    _agent.memory_store,
                    _agent.memory_router,
                    _agent.memory_retainer,
                ) = previous_memory_state
                _agent.tool_allowlist = previous_allowlist
                _agent.context = previous


_TIMEOUT_CODES = frozenset({"idle_timeout", "overall_timeout", "turn_budget_exhausted"})


class TurnFailed(Exception):
    """A turn that ended without an answer, reported as an OpenAI-style error rather than assistant text."""

    def __init__(self, status: int, message: str, code: str, kind: str = "server_error"):
        super().__init__(message)
        self.status = status
        self.code = code
        self.kind = kind

    def payload(self) -> dict[str, Any]:
        return {"error": {"message": str(self), "type": self.kind, "code": self.code}}


def _failed_turn(event: Mapping[str, Any], started: bool) -> TurnFailed | None:
    """The error event that ends a turn (react.reply_stream); other recoverable ones are notes in the answer."""
    code = str(event.get("code") or "")
    message = str(event.get("message") or "The turn failed.")
    if code == "vision_preprocess_failed":
        # The turn stops here even though the event is "recoverable". Before any model output it
        # was the request's own image, which never reached the model; later, a tool's image.
        return TurnFailed(502, message, code) if started else TurnFailed(400, message, code, "invalid_request_error")
    if event.get("recoverable") is not False:
        return None
    code = code or "turn_failed"
    return TurnFailed(504 if code in _TIMEOUT_CODES else 502, message, code)


class _TurnOutcome:
    """Whether a turn's events end in an answer or in the failure to report instead of one."""

    def __init__(self) -> None:
        self.started = False
        self.answered = False
        self.failure: TurnFailed | None = None
        self.note: Mapping[str, Any] | None = None

    def is_note(self, event: Mapping[str, Any]) -> bool:
        """Record one event; True for an error the turn went on from, shown in the answer as before."""
        etype = event.get("type")
        if etype in {"chunk", "tool_calls"}:
            self.started = True
            self.answered = self.answered or (etype == "chunk" and bool(event.get("content")))
        elif etype == "error":
            failed = _failed_turn(event, self.started)
            if failed is None:
                self.note = event
                return True
            self.failure = self.failure or failed
        return False

    def result(self) -> TurnFailed | None:
        """The failure, if any; a turn that produced no answer at all is one too."""
        if self.failure is not None or self.answered:
            return self.failure
        note = self.note or {}
        return TurnFailed(502, str(note.get("message") or "The turn ended without an answer."),
                          str(note.get("code") or "no_answer"))


def _raised_failure(exc: Exception) -> TurnFailed:
    """Classify an exception that escaped the turn without echoing provider text."""
    if isinstance(exc, ChannelSessionReadOnly):
        return TurnFailed(400, str(exc), exc.code, "invalid_request_error")
    if isinstance(exc, SessionWriteConflict):
        return TurnFailed(409, str(exc), exc.code)
    from agent.runtime import llm as llm_module
    from agent.runtime.provider_errors import summarize_provider_error

    if isinstance(exc, llm_module.RetryAfterTooLong):
        return TurnFailed(502, exc.public_message, exc.public_code)
    llm_module._ensure_openai_loaded(only_if_imported=True)
    summary = summarize_provider_error(exc)
    if summary.category == "timeout" or summary.status_code == 504:
        own = str(exc) if isinstance(exc, TimeoutError) else ""
        return TurnFailed(504, own or "The model provider did not respond in time.", "upstream_timeout")
    if (summary.status_code is not None or summary.category in {"rate_limit", "rejected", "transport"}
            or isinstance(exc, (llm_module.APIError, llm_module.LLMResponseError, *llm_module.TRANSPORT_REQUEST_ERRORS))):
        status = f" (HTTP {summary.status_code})" if summary.status_code is not None else ""
        return TurnFailed(502, f"The model provider request failed{status}.", "upstream_error")
    return TurnFailed(500, str(exc) or type(exc).__name__, "internal_error")


async def _run_agent(user_text: str | ChatInput, session_id: str | None = None, *, usage: dict | None = None) -> str:
    """Run user text through the selected API session and collect the response."""

    chunks: list[str] = []
    outcome = _TurnOutcome()
    events = _agent_events(user_text, session_id, usage)
    try:
        async for event in events:
            etype = event.get("type")
            if outcome.is_note(event):
                error_msg = event.get("message", "Unknown error")
                if chunks:
                    chunks.append(f"\n[Error: {error_msg}]")
                else:
                    chunks.append(f"[Error: {error_msg}]")
            elif etype == "chunk":
                chunks.append(event.get("content", ""))
    finally:
        await events.aclose()

    if (failure := outcome.result()) is not None:
        raise failure
    return "".join(chunks)


async def _stream_response(
    completion_id: str,
    created: int,
    model: str,
    user_text: str | ChatInput,
    session_id: str | None = None,
    *, include_usage: bool = False,
):
    """SSE streaming generator — yields SSE data lines directly.

    The 200 status is sent before the turn runs, so a failed turn ends with an error frame and
    finish_reason "error" instead of an answer, and the stream still closes with [DONE].
    """
    usage: dict = {}
    failure: TurnFailed | None = None
    outcome = _TurnOutcome()
    # A note is sent with the answer text that follows it; a turn that ends without one reports an error instead.
    notes: list[str] = []
    events = _agent_events(user_text, session_id, usage)
    try:
        async for event in events:
            etype = event.get("type")
            if outcome.is_note(event):
                error_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"\n[Error: {event.get('message', '')}]"},
                            "finish_reason": None,
                        }
                    ],
                }
                notes.append(f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n")
            elif etype == "chunk":
                for note in notes:
                    yield note
                notes.clear()
                chunk_data = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": event.get("content", "")},
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk_data, ensure_ascii=False)}\n\n"
        failure = outcome.result()
    except Exception as exc:
        # Raised mid-stream: report it in the stream instead of cutting the connection.
        logger.exception("Agent error")
        failure = _raised_failure(exc)
    finally:
        await events.aclose()

    if failure is not None:
        yield f"data: {json.dumps(failure.payload(), ensure_ascii=False)}\n\n"
    else:
        for note in notes:
            yield note
    # Final chunk with finish_reason
    final = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop" if failure is None else "error"}],
    }
    yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
    if include_usage:
        yield "data: " + json.dumps({"id": completion_id, "object": "chat.completion.chunk", "created": created,
                                     "model": model, "choices": [], "usage": usage or None}) + "\n\n"
    yield "data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# App + startup
# ---------------------------------------------------------------------------
async def job_webhook(request: Request) -> JSONResponse:
    from agent.runtime.paths import state_dir

    server = request.scope.get("server")
    if server and not _is_loopback(str(server[0])) and not _configured_api_key():
        return JSONResponse({"error": "API authentication is required for this binding."}, status_code=503)
    return await receive_job_webhook(request, state_dir())


routes = [
    Route(WEBHOOK_PATH, job_webhook, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
    Route("/v1/models", list_models, methods=["GET"]),
    Route("/v1/chat/completions", chat_completions, methods=["POST"]),
]

@asynccontextmanager
async def lifespan(app: Starlette):
    """Bootstrap the agent once at startup (modern Starlette lifespan)."""
    global _agent
    from agent.cli.backend import load_project_env

    load_project_env(PROJECT_ROOT)
    _validate_bind_host(os.getenv("ASTRA_API_HOST", "127.0.0.1"))
    logger.info("Bootstrapping Astra agent...")
    agent = await _bootstrap_agent()
    _agent = agent
    try:
        logger.info("Astra API server ready.")
        yield
    finally:
        _agent = None
        if agent._sandbox is not None:
            await agent._sandbox.close()


app = Starlette(routes=routes, lifespan=lifespan)


def main():
    import uvicorn

    from agent.cli.backend import load_project_env

    load_project_env(PROJECT_ROOT)
    port = int(os.getenv("ASTRA_API_PORT", "8900"))
    host = os.getenv("ASTRA_API_HOST", "127.0.0.1")
    _validate_bind_host(host)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    print(f"🚀 Astra API server starting on http://{host}:{port}")
    print("   POST /v1/chat/completions  — chat with Astra")
    print("   GET  /v1/models            — list models")
    print("   GET  /health               — health check")

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
