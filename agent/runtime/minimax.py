"""MiniMax OpenAI-compatible request rules from the mainland and global API docs (2026-12-06).

https://platform.minimax.cn/docs/api-reference/text-openai-api
https://platform.minimax.io/docs/api-reference/text-openai-api

MiniMax renders the effort as <effort>...</effort> at the end of its own system block, ahead of the
client's system prompt, tools and history (chat_template.jinja of MiniMaxAI/MiniMax-M3.1-Flash on Hugging
Face), so a request with another effort shares almost no prompt-cache prefix with the conversation so far.
"""

from urllib.parse import urlsplit


MINIMAX_HOSTS = frozenset({"api.minimax.cn", "api.minimax.io", "api.minimaxi.com"})
MINIMAX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CONTEXT_LIMIT = 1_000_000
MAX_OUTPUT_TOKENS = 131_072

# Retired on MiniMax's model list (https://platform.minimax.io/docs/faq/models, 2026-12-06). Its /models
# listing still names some of them; a request fails, or an M Plan key is routed to M3.1-Flash.
MINIMAX_RETIRED_MODELS = frozenset({
    "minimax-m2.7", "minimax-m2.7-highspeed", "minimax-m2.5", "minimax-m2.5-highspeed",
    "minimax-m2.1", "minimax-m2.1-highspeed", "minimax-m2", "m2-her",
})


def is_minimax_endpoint(base_url: str) -> bool:
    return (urlsplit(base_url).hostname or "").lower() in MINIMAX_HOSTS


def is_retired_minimax_model(model_id: str) -> bool:
    return model_id.strip().lower() in MINIMAX_RETIRED_MODELS


def minimax_effort(requested: str | None, levels: tuple[str, ...]) -> str | None:
    """Choose the highest declared effort up to the request, falling back to the lowest."""
    if requested is None or requested not in MINIMAX_EFFORTS:
        return None
    at_or_below = MINIMAX_EFFORTS[:MINIMAX_EFFORTS.index(requested) + 1]
    for level in reversed(at_or_below):
        if level in levels:
            return level
    return next((level for level in MINIMAX_EFFORTS if level in levels), None)


def minimax_image_detail(messages: list[dict]) -> list[dict]:
    """Project image detail onto the wire format without modifying replay history."""
    result = messages
    for index, message in enumerate(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        parts = content
        for part_index, part in enumerate(content):
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url")
            if not isinstance(image, dict) or "detail" not in image:
                continue
            detail = image["detail"]
            if detail in ("low", "high"):
                continue
            wire_image = image.copy()
            if detail == "original":
                wire_image["detail"] = "high"
            else:
                del wire_image["detail"]
            if parts is content:
                parts = content.copy()
            parts[part_index] = {**part, "image_url": wire_image}
        if parts is not content:
            if result is messages:
                result = messages.copy()
            result[index] = {**message, "content": parts}
    return result
