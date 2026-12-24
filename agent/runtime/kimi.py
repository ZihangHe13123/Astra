"""Kimi OpenAI-compatible request rules, from the official docs (2026-12-23).

Kimi sells the same models on two platforms whose keys and model IDs do not mix:

* Kimi Code, a membership: https://www.kimi.com/code/docs/kimi-code/models.html
* The open platform, billed per token: https://platform.kimi.com/docs/api/models-overview

Both always think, keep earlier thinking in the conversation, fix the sampling parameters, and drop
the conversation's prompt cache when the effort changes.
"""

import hashlib
import json
from urllib.parse import urlsplit


KIMI_HOSTS = frozenset({"api.kimi.com", "api.kimi.ai", "api.moonshot.cn", "api.moonshot.ai"})
KIMI_EFFORTS = ("low", "high", "max")
# A model a listing names without a context length gets the smallest window in the series.
CONTEXT_LIMIT = 262_144
MAX_OUTPUT_TOKENS = 131_072

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_FIXED_SAMPLING = frozenset({"temperature", "top_p", "presence_penalty"})
_UNSUPPORTED_SAMPLING = frozenset({"top_k", "min_p", "repetition_penalty", "repeat_penalty"})
_SCHEMA_MAPS = ("properties", "$defs")
_SCHEMA_LISTS = ("anyOf", "oneOf", "allOf")
_SCHEMA_NODES = ("items", "additionalProperties", "not")
_COMBINERS = frozenset({*_SCHEMA_LISTS, "$ref"})


def is_kimi_endpoint(base_url: str) -> bool:
    return (urlsplit(base_url).hostname or "").lower() in KIMI_HOSTS


def kimi_effort(requested: str | None, levels: tuple[str, ...]) -> str | None:
    """Choose the lowest declared effort from the request up, as Kimi Code maps other tools' values."""
    if requested is None or requested not in _EFFORT_ORDER:
        return None
    at_or_above = _EFFORT_ORDER[_EFFORT_ORDER.index(requested):]
    return next((level for level in at_or_above if level in levels),
                next((level for level in reversed(_EFFORT_ORDER) if level in levels), None))


def kimi_request(kwargs: dict) -> dict:
    """Project a finished Chat Completions request onto what Kimi accepts; the input is not modified."""
    request = {key: value for key, value in kwargs.items() if key not in _FIXED_SAMPLING}
    request["messages"] = _messages(kwargs["messages"])
    if kwargs.get("tools"):
        request["tools"] = [_tool(tool) for tool in kwargs["tools"]]
    extra = {key: value for key, value in (kwargs.get("extra_body") or {}).items()
             if key not in _UNSUPPORTED_SAMPLING}
    extra["prompt_cache_key"] = _cache_key(request["messages"])
    request["extra_body"] = extra
    return request


def _cache_key(messages: list[dict]) -> str:
    """One key per conversation: its opening, up to the first user message, stays the same as it grows."""
    first_user = next((i for i, message in enumerate(messages) if message.get("role") == "user"), 0)
    opening = json.dumps(messages[:first_user + 1], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(opening.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _messages(messages: list[dict]) -> list[dict]:
    """Give every tool-call turn its thinking field, and send images without a detail setting.

    Kimi rejects a tool-call turn without reasoning_content. One is missing when another model made
    the call, or when Kimi called the tool without thinking first; an empty string counts as missing.
    """
    result = []
    for message in messages:
        if message.get("tool_calls") and not str(message.get("reasoning_content") or "").strip():
            message = {**message, "reasoning_content": " "}
        if isinstance(message.get("content"), list):
            message = {**message, "content": [_part(part) for part in message["content"]]}
        result.append(message)
    return result


def _part(part):
    image = part.get("image_url") if isinstance(part, dict) else None
    if not isinstance(image, dict) or "detail" not in image:
        return part
    return {**part, "image_url": {key: value for key, value in image.items() if key != "detail"}}


def _tool(tool: dict) -> dict:
    function = tool.get("function")
    if not isinstance(function, dict):
        return tool
    parameters = {"type": "object", "properties": {}, **(function.get("parameters") or {})}
    return {**tool, "function": {**function, "parameters": _schema(parameters)}}


def _schema(node):
    """Rewrite a JSON Schema into the subset Kimi validates tools against.

    https://github.com/MoonshotAI/walle/blob/main/docs/mfjs-spec.md: one type per node, no type
    beside anyOf, enums of one scalar type. Kimi also refuses objects without a required list, names
    in it that are not properties, and null or empty enum values. Astra checks the arguments of a
    call against the tool's own schema, so what this drops is still enforced.
    """
    if not isinstance(node, dict):
        return node
    node = dict(node)
    types = node.get("type")
    if isinstance(types, list):
        node.pop("type")
        if len(types) == 1:
            node["type"] = types[0]
        elif not _COMBINERS & node.keys():
            shared = {key: node.pop(key) for key in ("description", "default") if key in node}
            branches = [{"type": "null"} if kind == "null" else {**node, "type": kind} for kind in types]
            node = {**shared, "anyOf": branches}
    elif types and "anyOf" in node:
        node.pop("type")
        node["anyOf"] = [branch if not isinstance(branch, dict) or _COMBINERS & branch.keys()
                         else {"type": types, **branch} for branch in node["anyOf"]]
    if "type" not in node and not _COMBINERS & node.keys():
        node["type"] = _inferred_type(node)
    if isinstance(node.get("enum"), list):
        node["enum"] = [value for value in node["enum"] if value is not None and value != ""]
        if not node["enum"]:
            del node["enum"]
    for key in _SCHEMA_MAPS:
        if isinstance(node.get(key), dict):
            node[key] = {name: _schema(value) for name, value in node[key].items()}
    for key in _SCHEMA_LISTS:
        if isinstance(node.get(key), list):
            node[key] = [_schema(value) for value in node[key]]
    for key in _SCHEMA_NODES:
        if key in node:
            node[key] = _schema(node[key])
    if node.get("type") == "object":
        known = node.get("properties") or {}
        node["required"] = [name for name in node.get("required") or [] if name in known]
    return node


def _inferred_type(node: dict) -> str:
    if {"properties", "required", "additionalProperties"} & node.keys():
        return "object"
    if "items" in node:
        return "array"
    sample = node["const"] if "const" in node else next(iter(node.get("enum") or [""]), "")
    if isinstance(sample, bool):
        return "boolean"
    return "integer" if isinstance(sample, int) else "number" if isinstance(sample, float) else "string"
