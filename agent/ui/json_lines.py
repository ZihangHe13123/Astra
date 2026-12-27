"""JSON lines sent to the desktop and terminal clients."""

import json

from agent.runtime.utf8_text import utf8_text


def encode_frame(event: dict) -> str:
    # U+2028 and U+2029 are legal JSON data, but some readers treat them as line
    # endings. Escape on the wire only. A private editor can also contain a lone
    # UTF-16 code unit, which utf8_text renders as a reversible JSON escape here.
    payload = json.dumps(event, ensure_ascii=False)
    return utf8_text(payload).replace("\u2028", r"\u2028").replace("\u2029", r"\u2029")
