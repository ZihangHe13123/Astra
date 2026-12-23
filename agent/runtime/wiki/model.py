"""Packet redaction, response validation, retry decisions and accounting for both wiki stages."""

from dataclasses import dataclass, field
import re

import httpx

from agent.channels.approvals import hide_credentials
from agent.runtime import anthropic_provider
from agent.runtime.review_routes import InvalidReviewOutput, ReviewRoute, final_text, parse_json, usage_fields

from .clean import redact


def contains_key(value, keys):
    """Match literal provider keys in JSON strings, including strings requiring JSON escapes."""
    if not keys:
        return False
    if isinstance(value, str):
        return any(key in value for key in keys)
    if isinstance(value, dict):
        return any(contains_key(k, keys) or contains_key(v, keys) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_key(item, keys) for item in value)
    return False


def scrub_body(value, counts=None):
    if isinstance(value, str):
        return redact(value, counts)
    if isinstance(value, list):
        return [scrub_body(item, counts) for item in value]
    if isinstance(value, dict):
        return {key: scrub_body(item, counts) for key, item in value.items()}
    return value


def request_packet(route, system, text, key, *, overrides=None, counts=None):
    headers, body = route.packet(system, text, key)
    for name, value in (overrides or {}).items():
        if value is None:
            body.pop(name, None)
        else:
            body[name] = value
    return headers, scrub_body(body, counts)


def http_call(route: ReviewRoute, headers: dict, body: dict) -> httpx.Response:
    """Synchronous P1 transport. The idle writer dispatches through the bounded review transport."""
    url = route.url()
    proxy = anthropic_provider._request_proxy_for_url(url) if route.protocol == "anthropic_messages" else None
    with httpx.Client(timeout=300, proxy=proxy, trust_env=False) as client:
        return client.post(url, headers=headers, json=body)


def parse_items(route, wrapper, field_name, on_fence=None):
    text = final_text(route.protocol, wrapper).strip()
    fence = re.fullmatch(r"\x60{3}(?:json)?[ \t]*\r?\n?(.*?)\r?\n?\x60{3}", text, re.S | re.I)
    if fence:
        if on_fence is not None:
            on_fence()
        text = fence[1].strip()
    parsed = parse_json(text)
    if not isinstance(parsed, dict) or set(parsed) != {field_name} or not isinstance(parsed[field_name], list):
        raise InvalidReviewOutput("shape")
    return parsed[field_name]


@dataclass
class Attempt:
    status: str
    http: int | None = None
    items: list | None = None
    usage: dict = field(default_factory=dict)
    error: dict | None = None

    @property
    def billing_unknown(self):
        return self.status == "transport_error"

    @property
    def has_model_message(self):
        return self.status in {"ok", "invalid_output", "truncated"}


def transport_failure(error: httpx.RequestError) -> Attempt:
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError)):
        return Attempt("connection_error")
    return Attempt("transport_error")


def _has_model_message(protocol, payload):
    """Recognize the reply envelope before validating the model-generated content."""
    if not isinstance(payload, dict) or payload.get("error") is not None or payload.get("type") == "error":
        return False
    if protocol == "anthropic_messages":
        return (
            payload.get("type", "message") == "message"
            and payload.get("role", "assistant") == "assistant"
            and ("type" in payload or "role" in payload)
            and isinstance(payload.get("content"), list)
        )
    choices = payload.get("choices" if protocol == "openai_chat" else "candidates")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        if protocol == "openai_chat":
            message = choice.get("message")
            if (
                isinstance(message, dict)
                and message.get("role", "assistant") == "assistant"
                and message.keys() & {"content", "refusal", "tool_calls", "function_call"}
            ):
                return True
        elif protocol == "gemini_generate":
            content = choice.get("content")
            if (
                isinstance(content, dict)
                and content.get("role", "model") == "model"
                and isinstance(content.get("parts"), list)
            ):
                return True
    return False


def _ended_early(protocol, payload):
    """Whether the provider stopped a generated, billed reply before its normal end.

    Sending the same packet again would stop the same way, so these replies are not retried: an
    Anthropic `max_tokens` stop, or any OpenAI `finish_reason` other than `stop`, content filters
    included. Read the stop label from the reply itself. The parser's error labels serve review
    diagnostics and group stops differently: it reports an OpenAI content filter as a refusal.
    """
    if not isinstance(payload, dict) or payload.get("error") is not None or payload.get("type") == "error":
        return False
    if protocol == "anthropic_messages":
        return payload.get("stop_reason") == "max_tokens"
    if protocol == "openai_chat":
        choices = payload.get("choices")
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        return isinstance(choice, dict) and choice.get("finish_reason") != "stop"
    return False


def response_attempt(
    route: ReviewRoute, status: int, raw: bytes, field_name: str, on_fence=None, *, require_model_message=False,
) -> Attempt:
    try:
        payload = parse_json(raw)
    except InvalidReviewOutput:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    error = error if isinstance(error, dict) else None
    if not 200 <= status < 300:
        return Attempt("http_error", status, error=error)
    if require_model_message and not _has_model_message(route.protocol, payload):
        return Attempt("invalid_response", status, error=error)
    usage = usage_fields(route, payload, include_cached=True) if isinstance(payload, dict) else {}
    try:
        items = parse_items(route, payload, field_name, on_fence)
    except InvalidReviewOutput:
        truncated = _ended_early(route.protocol, payload)
        return Attempt("truncated" if truncated else "invalid_output", status, usage=usage)
    return Attempt("ok", status, items=items, usage=usage)


def error_fields(error, excluded=()):
    """Only short diagnostic identifiers may leave the provider's error envelope."""
    fields = {}
    for name in ("type", "code"):
        value = (error or {}).get(name)
        if not isinstance(value, (int, str)):
            continue
        text = str(value)
        if (
            re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", text)
            and hide_credentials(text) == text
            and not any(secret and secret in text for secret in excluded)
        ):
            fields["error_" + name] = value
    return fields


# Explicit refusals for which a later idle pass may resend the same evidence.
RETRYABLE_REFUSALS = {429, 503}


def attempt_cost(route, status, http, usage, billing_unknown=False):
    if billing_unknown:
        return None
    if status == "connection_error" or http == 429 or (http is not None and 500 <= http < 600):
        return 0.0
    succeeded = http is not None and 200 <= http < 300
    return usage.get("cost_usd", 0.0 if not succeeded and route.prices else None)


@dataclass
class Retries:
    transient: int = 0
    invalid: int = 0

    @property
    def retried(self):
        return bool(self.transient or self.invalid)

    def next_delay(self, attempt: Attempt) -> int | None:
        if attempt.status == "invalid_output" and not self.invalid:
            self.invalid += 1
            return 0
        if attempt.status == "connection_error" or attempt.http == 429 or (attempt.http and 500 <= attempt.http < 600):
            if self.transient < 2:
                delay = (5, 20)[self.transient]
                self.transient += 1
                return delay
        return None
