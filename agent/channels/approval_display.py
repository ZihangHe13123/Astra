"""Render untrusted approval fields as readable, inert plain text."""

import regex


# Match the UI's Unicode properties for emoji joiners and variation selectors.
# Escape other default-ignorables, controls and Unicode line separators even
# when a messaging client would render them as an ordinary blank.
_DISPLAY = regex.compile(
    r"(?P<emoji>(?<=\p{Extended_Pictographic})\uFE0F|"
    r"(?<=\p{Extended_Pictographic}[\p{Grapheme_Extend}\p{Emoji_Modifier}]*+)\u200D(?=\p{Extended_Pictographic}))"
    r"|(?P<padding>\p{Zs}{8,})"
    r"|[\p{Default_Ignorable_Code_Point}\p{C}\u2800]|(?! )\p{Z}"
)


def visible_approval_text(value: str) -> str:
    def visible(match: regex.Match) -> str:
        text = match[0]
        if match.lastgroup == "emoji":
            return text
        if match.lastgroup == "padding":
            return f"〔连续空格 × {len(text)}〕"
        if text in "\t\n\r":
            return {"\t": r"\t", "\n": r"\n", "\r": r"\r"}[text]
        codepoint = ord(text)
        return f"\\x{codepoint:02x}" if codepoint <= 255 else f"\\u{{{codepoint:04X}}}"

    return _DISPLAY.sub(visible, value)
