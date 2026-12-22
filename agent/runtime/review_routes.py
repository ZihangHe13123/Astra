"""Single-request approval reviewer routes and their final-text wire formats."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
import zlib
from urllib.parse import unquote

import httpx

from agent.channels.approvals import hide_credentials
from agent.cli.connections import is_local_url
from agent.cli.model_catalog import (
    CatalogEntry,
    ModelCatalog,
    ProviderEndpoint,
    _configured_paths,
    configured_model_catalog,
    provider_endpoints,
)
from agent.cli.model_preferences import model_settings_path
from agent.cli.models import model_profiles
from agent.cli.provider_connections import review_connection_profile, validate_base_url
from .anthropic_provider import _headers, _request_proxy_for_url
from .deepseek import canonical_deepseek_model
from .gemini_wire import generate_content_url, is_gemini_4_model, normalize_model_id
from .network import active_proxy_for_url
from .usage import UsagePreferences, request_cost

_PROTOCOLS = {
    "anthropic-api": "anthropic_messages",
    "openai-compatible": "openai_chat",
    "google-gemini": "gemini_generate",
}

REVIEW_PROTOCOLS = frozenset(_PROTOCOLS.values())
REVIEW_TOKEN_LIMIT = 4096
REASONING_TAG = re.compile(r"<\s*/?\s*(?:think|thinking|reasoning)\b", re.I)


class InvalidReviewOutput(ValueError):
    """Only fixed categories from the adapter may appear in audit records."""


class UnsupportedReviewRoute(ValueError):
    pass


@dataclass(frozen=True)
class ReviewDestination:
    connection: str
    protocol: str
    model: str
    endpoint: str
    connection_generation: str = ""

    @property
    def identifier(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class ReviewRoute:
    model_id: str
    base_url: str
    api_key: str | Callable[[], str] = field(repr=False, compare=False)
    prices: dict[str, float] = field(default_factory=dict, compare=False)
    connection: str = "claude-api"
    protocol: str = "anthropic_messages"
    capabilities: frozenset[str] = frozenset()
    token_limit: int = REVIEW_TOKEN_LIMIT
    connection_generation: str = ""
    config_revision: str = ""
    context_limit: int = 0

    @property
    def destination(self) -> ReviewDestination:
        return ReviewDestination(
            self.connection,
            self.protocol,
            f"{self.connection}::{self.model_id}",
            self.base_url,
            self.connection_generation,
        )

    def secret(self) -> str:
        return self.api_key() if callable(self.api_key) else self.api_key

    def url(self) -> str:
        if self.protocol == "gemini_generate":
            return generate_content_url(self.base_url, self.model_id, stream=False)
        return self.base_url + ("/messages" if self.protocol == "anthropic_messages" else "/chat/completions")

    def packet(self, prompt: str, evidence: str, key: str):
        if self.protocol == "anthropic_messages":
            body = {
                "model": self.model_id,
                "system": prompt,
                "max_tokens": self.token_limit,
                "messages": [{"role": "user", "content": evidence}],
            }
            if self.model_id == "claude-sonnet-5-5":
                body["thinking"] = {"type": "between_tools"}
            return _headers(key), body
        if self.protocol == "gemini_generate":
            generation = {"maxOutputTokens": self.token_limit, "responseMimeType": "application/json"}
            if not is_gemini_4_model(self.model_id):
                generation["temperature"] = 0
            return {"x-goog-api-key": key}, {
                "systemInstruction": {"parts": [{"text": prompt}]},
                "contents": [{"role": "user", "parts": [{"text": evidence}]}],
                "generationConfig": generation,
            }
        headers = {"Authorization": "Bearer " + key} if key else {}
        body = {
            "model": self.model_id,
            "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": evidence}],
        }
        body["max_completion_tokens" if "max_completion_tokens" in self.capabilities else "max_tokens"] = (
            self.token_limit
        )
        if "json_mode" in self.capabilities:
            body["response_format"] = {"type": "json_object"}
        if "review_temperature" in self.capabilities:
            body["temperature"] = 0
        return headers, body


def _config_revision() -> str:
    versions = []
    for source in _configured_paths():
        try:
            info = source.stat()
        except FileNotFoundError:
            versions.append(None)
        else:
            versions.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    return hashlib.sha256(json.dumps(versions).encode()).hexdigest()


def _review_catalog() -> tuple[ModelCatalog, tuple[ProviderEndpoint, ...]]:
    profiles = model_profiles()
    endpoints = provider_endpoints(profiles=profiles)
    return configured_model_catalog(profiles=profiles, endpoints=endpoints), endpoints


def resolve_review_route(model_key: str) -> ReviewRoute | None:
    config_before = _config_revision()
    catalog, endpoints = _review_catalog()
    entry = catalog.resolve_persisted(model_key)
    if entry is None:
        return None
    return _route_for_entry(entry, config_before, endpoints=endpoints)


def review_model_catalog(
    resolve: Callable[[str], ReviewRoute | None],
) -> tuple[ModelCatalog, Callable[[CatalogEntry], ReviewRoute | None]]:
    """Resolve the displayed choices using one local catalog per list request."""
    if resolve is not resolve_review_route:
        return configured_model_catalog(), lambda entry: resolve(entry.key)

    config_before = _config_revision()
    catalog, endpoints = _review_catalog()
    return catalog, lambda entry: _route_for_entry(entry, config_before, endpoints=endpoints)


def _route_for_entry(
    entry: CatalogEntry,
    config_before: str,
    *,
    endpoints: tuple[ProviderEndpoint, ...],
) -> ReviewRoute | None:
    # An offline preset can keep its factory URL after the named connection is edited.
    # The owning connection determines both the receiver and the credential resolver.
    connection = review_connection_profile(entry.provider_id, entry.model_id)
    config_revision = ""
    if connection is not None:
        profile, revision = connection
    else:
        endpoint = next((e for e in endpoints if e.id == entry.provider_id), None)
        profile = endpoint.profile if endpoint is not None else entry.profile
        revision = ""
        config_revision = _config_revision()
        if config_revision != config_before:
            return None
    protocol = _PROTOCOLS.get(profile.provider)
    if protocol is None:
        raise UnsupportedReviewRoute("This connection has no supported stateless review protocol.")
    raw = validate_base_url(profile.base_url)
    decoded = unquote(raw)
    if (
        "\\" in decoded
        or not decoded.isprintable()
        or hide_credentials(decoded) != decoded
        or any(s in raw for s in ("?", "#"))
    ):
        raise UnsupportedReviewRoute("Review endpoints must be safe to display without credentials.")
    try:
        url = httpx.URL(raw)
    except httpx.InvalidURL:
        raise UnsupportedReviewRoute("Invalid HTTP review endpoint.") from None
    if url.scheme not in {"http", "https"} or not url.host:
        raise UnsupportedReviewRoute("Review requires an HTTP(S) endpoint.")
    base = str(url).rstrip("/")
    model = canonical_deepseek_model(entry.model_id, base)
    if protocol == "gemini_generate":
        model = normalize_model_id(model)
        generate_content_url(base, model, stream=False)
    if (
        not model
        or not model.isprintable()
        or hide_credentials(entry.provider_id) != entry.provider_id
        or len(model) > 256
        or re.search(r"\s|[\x00-\x1f\x7f]", model)
        or hide_credentials(model) != model
    ):
        raise UnsupportedReviewRoute("Invalid review model identifier.")
    known = (
        entry.profile if entry.base_url.rstrip("/") == raw and entry.profile.provider == profile.provider else profile
    )
    caps = set(known.capabilities)
    if protocol == "openai_chat":
        if url.host == "api.deepseek.com" and model in {"deepseek-flash", "deepseek-v4-pro"}:
            caps.add("json_mode")
        if known.temperature is not None and "reasoning" not in caps:
            caps.add("review_temperature")
        if url.host == "api.openai.com" and re.match(r"^(?:o[1-9](?:-|$)|gpt-[5-9](?:[.-]|$))", model):
            caps.add("max_completion_tokens")
            caps.discard("review_temperature")
    prefs = UsagePreferences(model_settings_path())
    pricing = prefs.prices() if prefs.currency().upper() in {"USD", "$", "US$"} else {}
    limit = min(REVIEW_TOKEN_LIMIT, max(1, known.max_tokens))
    return ReviewRoute(
        model,
        base,
        profile.api_key,
        pricing.get(entry.key, pricing.get(model, {})),
        entry.provider_id,
        protocol,
        frozenset(caps),
        limit,
        revision,
        config_revision,
        known.context_limit,
    )


def needs_key(route: ReviewRoute) -> bool:
    return route.protocol != "openai_chat" or not is_local_url(route.base_url)


def unique_keys(pairs):
    if len(pairs) != len(dict(pairs)):
        raise InvalidReviewOutput("json")
    return dict(pairs)


def review_http_client(route: ReviewRoute, *, transport: httpx.AsyncBaseTransport | None, timeout: float | httpx.Timeout) -> httpx.AsyncClient:
    proxy = None
    if transport is None:
        proxy = (_request_proxy_for_url if route.protocol == "anthropic_messages" else active_proxy_for_url)(route.url())
    return httpx.AsyncClient(follow_redirects=False, trust_env=False, transport=transport, proxy=proxy, timeout=timeout)


async def send_bounded(
    client: httpx.AsyncClient, url: str, headers: dict, body: dict, *, limit: int, trace=None,
    on_response: Callable[[], None] | None = None, read_other_statuses: bool = False,
) -> tuple[int, bytes]:
    """Send one packet. The caller owns consent, retry decisions and output interpretation."""
    request = client.build_request("POST", url, headers={**headers, "Accept-Encoding": "gzip, deflate, identity"},
                                   json=body, extensions={"trace": trace} if trace else {})
    response = await client.send(request, stream=True)
    try:
        if on_response is not None:
            on_response()
        if response.status_code != 200 and not read_other_statuses:
            return response.status_code, b""
        try:
            raw = await read_response(response, limit)
        except InvalidReviewOutput:
            if 200 <= response.status_code < 300:
                raise
            raw = b""
        return response.status_code, raw
    finally:
        await response.aclose()


async def read_response(response: httpx.Response, limit: int) -> bytes:
    """Bound both wire and inflated bytes before handing anything to the JSON parser."""
    length = response.headers.get("content-length")
    if length is not None and (not length.isascii() or not length.isdigit() or len(length) > 12 or int(length) > limit):
        raise InvalidReviewOutput("response_size")
    encoding = response.headers.get("content-encoding", "identity").lower().strip()
    if encoding not in {"identity", "gzip", "deflate"}:
        raise InvalidReviewOutput("encoding")
    if response.is_stream_consumed:
        if len(response.content) > limit:
            raise InvalidReviewOutput("response_size")
        return response.content
    decoder = None if encoding == "identity" else zlib.decompressobj(31 if encoding == "gzip" else 15)
    data = bytearray()
    wire_size = 0
    async for chunk in response.aiter_raw(16384):
        wire_size += len(chunk)
        if wire_size > limit:
            raise InvalidReviewOutput("response_size")
        if decoder is not None:
            try:
                chunk = decoder.decompress(chunk, limit - len(data) + 1)
            except zlib.error:
                raise InvalidReviewOutput("encoding") from None
        if len(data) + len(chunk) > limit:
            raise InvalidReviewOutput("response_size")
        data.extend(chunk)
    if decoder is not None and (not decoder.eof or decoder.unused_data):
        raise InvalidReviewOutput("encoding")
    return bytes(data)


def _invalid_constant(value):
    raise InvalidReviewOutput("json")


def parse_json(data):
    try:
        return json.loads(data, object_pairs_hook=unique_keys, parse_constant=_invalid_constant)
    except (ValueError, RecursionError, UnicodeError):
        raise InvalidReviewOutput("json") from None


def _blocked(item: dict) -> bool:
    ratings = item.get("safetyRatings", [])
    return not isinstance(ratings, list) or any(
        not isinstance(r, dict) or r.get("blocked", False) is not False for r in ratings
    )


_GEMINI_BLOCKS = ("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION", "IMAGE_SAFETY",
                  "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION")


def finish_reason(protocol: str, body: dict) -> str | None:
    """Record only known wire labels, never provider-supplied prose."""
    if protocol == "anthropic_messages":
        reason = body.get("stop_reason")
        known = ("end_turn", "max_tokens", "refusal", "stop_sequence", "pause_turn", "tool_use",
                 "model_context_window_exceeded")
    else:
        chat = protocol == "openai_chat"
        items = body.get("choices" if chat else "candidates")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            return None
        reason = items[0].get("finish_reason" if chat else "finishReason")
        known = (("stop", "length", "content_filter", "refusal", "tool_calls", "function_call", "insufficient_system_resource",
                  "aborted") if chat else ("STOP", "MAX_TOKENS", "LANGUAGE", "MALFORMED_FUNCTION_CALL", *_GEMINI_BLOCKS))
    if reason is None:
        return None
    return reason if reason in known else "other"


def final_text(protocol: str, body: object) -> str:
    if not isinstance(body, dict) or body.get("error") is not None or body.get("type") == "error":
        raise InvalidReviewOutput("body")
    if protocol == "anthropic_messages":
        stop = finish_reason(protocol, body)
        if stop != "end_turn":
            raise InvalidReviewOutput(f"stop_reason:{stop or 'other'}")
        if body.get("type", "message") != "message" or body.get("role", "assistant") != "assistant":
            raise InvalidReviewOutput("content")
        blocks = body.get("content")
        if not isinstance(blocks, list):
            raise InvalidReviewOutput("content")
        texts = []
        for block in blocks:
            if not isinstance(block, dict):
                raise InvalidReviewOutput("content")
            if block.get("type") in ("thinking", "redacted_thinking"):
                continue
            if block.get("type") != "text" or not isinstance(block.get("text"), str):
                raise InvalidReviewOutput("content")
            texts.append(block["text"])
    elif protocol == "openai_chat":
        choices = body.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise InvalidReviewOutput("candidates")
        choice = choices[0]
        msg = choice.get("message")
        if choice.get("finish_reason") in ("content_filter", "refusal") or (isinstance(msg, dict) and msg.get("refusal") is not None):
            raise InvalidReviewOutput("stop_reason:refusal")
        if choice.get("finish_reason") != "stop":
            raise InvalidReviewOutput("finish_reason")
        if (
            not isinstance(msg, dict)
            or msg.get("role") != "assistant"
            or not isinstance(msg.get("content"), str)
            or msg.get("tool_calls") not in (None, [])
            or msg.get("function_call") is not None
        ):
            raise InvalidReviewOutput("content")
        texts = [msg["content"]]
    elif protocol == "gemini_generate":
        candidates = body.get("candidates")
        feedback = body.get("promptFeedback", {})
        if not isinstance(feedback, dict) or feedback.get("blockReason") or _blocked(feedback):
            raise InvalidReviewOutput("stop_reason:refusal")
        if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
            raise InvalidReviewOutput("candidates")
        item = candidates[0]
        if item.get("finishReason") in _GEMINI_BLOCKS or _blocked(item):
            raise InvalidReviewOutput("stop_reason:refusal")
        if item.get("finishReason") != "STOP":
            raise InvalidReviewOutput("finish_reason")
        content = item.get("content")
        if (
            not isinstance(content, dict)
            or content.get("role", "model") != "model"
            or not isinstance(content.get("parts"), list)
        ):
            raise InvalidReviewOutput("content")
        texts = []
        for part in content["parts"]:
            if (
                not isinstance(part, dict)
                or set(part) - {"text", "thought", "thoughtSignature"}
                or not isinstance(part.get("text"), str)
                or type(part.get("thought", False)) is not bool
            ):
                raise InvalidReviewOutput("content")
            if not part.get("thought"):
                texts.append(part["text"])
    else:
        raise InvalidReviewOutput("protocol")
    if not texts:
        raise InvalidReviewOutput("content")
    text = "".join(texts)
    if REASONING_TAG.search(text):
        raise InvalidReviewOutput("content")
    return text


def usage_fields(route: ReviewRoute, body: Mapping, *, include_cached: bool = False) -> dict:
    gemini = route.protocol == "gemini_generate"
    usage = body.get("usageMetadata" if gemini else "usage")
    if not isinstance(usage, dict):
        return {}
    keys = {
        "anthropic_messages": ("input_tokens", "output_tokens"),
        "openai_chat": ("prompt_tokens", "completion_tokens"),
        "gemini_generate": ("promptTokenCount", "candidatesTokenCount"),
    }[route.protocol]
    prompt, completion = (usage.get(k) for k in keys)
    thought = usage.get("thoughtsTokenCount", 0) if gemini else 0
    if (
        type(prompt) is not int
        or type(completion) is not int
        or type(thought) is not int
        or min(prompt, completion, thought) < 0
    ):
        return {}
    if gemini:
        cached = usage.get("cachedContentTokenCount", 0)
        reasoning = usage.get("thoughtsTokenCount")
    elif route.protocol == "openai_chat":
        details = usage.get("prompt_tokens_details")
        cached = (
            details.get("cached_tokens", 0) if isinstance(details, dict) else usage.get("prompt_cache_hit_tokens", 0)
        )
        output = usage.get("completion_tokens_details")
        reasoning = output.get("reasoning_tokens") if isinstance(output, dict) else None
    else:
        cached = 0
        output = usage.get("output_tokens_details")
        reasoning = output.get("thinking_tokens") if isinstance(output, dict) else None
    if type(cached) is not int or not 0 <= cached <= prompt:
        cached = 0
    completion += thought
    return {
        "input_tokens": prompt,
        "output_tokens": completion,
        **({"cached_tokens": cached} if include_cached else {}),
        "reasoning_tokens": reasoning if type(reasoning) is int and 0 <= reasoning <= completion else None,
        "cost_usd": request_cost(route.prices, prompt, completion, cached),
    }
