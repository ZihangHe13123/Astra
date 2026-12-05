"""MiniMax OpenAI-compatible request rules from the mainland and global API docs (2026-12-06).

https://platform.minimax.cn/docs/api-reference/text-openai-api
https://platform.minimax.io/docs/api-reference/text-openai-api
"""

from urllib.parse import urlsplit


MINIMAX_HOSTS = frozenset({"api.minimax.cn", "api.minimax.io", "api.minimaxi.com"})
MINIMAX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CONTEXT_LIMIT = 1_000_000
MAX_OUTPUT_TOKENS = 131_072


def is_minimax_endpoint(base_url: str) -> bool:
    return (urlsplit(base_url).hostname or "").lower() in MINIMAX_HOSTS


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
