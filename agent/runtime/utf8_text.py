"""Display non-Unicode filename bytes and incomplete UTF-16 as visible escapes."""

import re
from typing import Any

_SURROGATE = re.compile("[\ud800-\udfff]")


def utf8_text(text: str) -> str:
    # Python's surrogateescape lets a filesystem path round-trip arbitrary bytes.
    # Only escape them when they become text, never when opening a file.
    if text.isascii() or not _SURROGATE.search(text):
        return text
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _escaped_mapping(value: dict) -> dict:
    """Render filename keys without overwriting a path that literally contains the escape."""
    result = {}
    for key, item in value.items():
        label = utf8_text(key) if isinstance(key, str) else key
        if label is not key:
            base, suffix = label, 2
            while label in value or label in result:
                label = f"{base} ({suffix})"
                suffix += 1
        result[label] = utf8_values(item)
    return result


def utf8_values(value: Any) -> Any:
    """Clean text in JSON-shaped messages without modifying callers or copying intact history."""
    if isinstance(value, str):
        return utf8_text(value)
    if not isinstance(value, (dict, list, tuple)):
        return value
    result: Any = value
    for key, item in (value.items() if isinstance(value, dict) else enumerate(value)):
        if isinstance(key, str) and not key.isascii() and _SURROGATE.search(key) and isinstance(value, dict):
            return _escaped_mapping(value)
        clean = utf8_values(item)
        if clean is not item:
            if result is value:
                result = value.copy() if isinstance(value, dict) else list(value)
            result[key] = clean
    return tuple(result) if isinstance(value, tuple) and result is not value else result
