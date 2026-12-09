"""Render untrusted approval fields as readable, inert plain text."""

import regex


from agent.runtime.unicode_guard import emoji_sequences


_DISPLAY = regex.compile(
    r"(?P<padding>\p{Zs}{8,})"
    r"|[\p{Default_Ignorable_Code_Point}\p{C}\u2800]|(?! )\p{Z}"
)


def visible_approval_text(value: str) -> str:
    def visible(match: regex.Match) -> str:
        text = match[0]
        if match.lastgroup == "padding":
            return f"〔连续空格 × {len(text)}〕"
        if text in "\t\n\r":
            return {"\t": r"\t", "\n": r"\n", "\r": r"\r"}[text]
        codepoint = ord(text)
        return f"\\x{codepoint:02x}" if codepoint <= 255 else f"\\u{{{codepoint:04X}}}"

    if any(c in value for c in "\u200d\ufe0e\ufe0f"):
        # Keep runs together so padding still cannot hide text beside an emoji.
        safe = emoji_sequences()
        pieces = []
        start = 0
        for cluster in regex.finditer(r"\X", value):
            if cluster[0] in safe:
                pieces.extend((_DISPLAY.sub(visible, value[start:cluster.start()]), cluster[0]))
                start = cluster.end()
            else:
                for idx, char in enumerate(cluster[0]):
                    if char not in "\ufe0e\ufe0f" or not idx:
                        continue
                    if cluster[0][idx-1:idx+1] in safe or cluster[0][idx-1:idx+2] in safe:
                        end = cluster.start() + idx
                        pieces.extend((_DISPLAY.sub(visible, value[start:end]), char))
                        start = end + 1
        return "".join(pieces) + _DISPLAY.sub(visible, value[start:])
    return _DISPLAY.sub(visible, value)
