"""Boundary values for the shared estimate used by budget and fingerprint consumers."""
import pytest

from agent.runtime.token_estimator import estimate_messages_tokens, estimate_value_tokens


@pytest.mark.parametrize(("text", "expected"), [
    ("", 1),
    ("plain", 2),
    ("{}[],:\"", 3),
    ("\\" * 9, 3),
    (":" * 8, 3),
    (":" * 9, 5),
    ("\u4dff\u4e00\u9fff\ua000", 3),
    ("汉🙂e\u0301{}", 4),
    ("A" * 79, 20),
    ("A" * 80, 10),
    ("+" * 80 + "/", 11),
    ("=" * 80 + "_" + "Z" * 79, 30),
    ("Z" * 80 + "-" + "Z" * 80, 21),
    ("汉" + "a" * 79 + ":" + "b" * 80, 32),
])
def test_estimates_text_at_boundaries(text, expected):
    assert estimate_value_tokens(text) == expected


def test_nested_content_and_provider_state_keep_separate_estimates():
    text = "A" * 80
    image = {"type": "image_url", "image_url": {"url": text, "detail": "high"}}
    hidden = {"role": "assistant", "content": text, "_provider_state": {"reasoning_tokens": 7, "blob": text}}
    clear = {"role": "assistant", "content": text}
    assert estimate_value_tokens(image) == 4096
    assert estimate_value_tokens(hidden) == estimate_value_tokens(clear) + 7
    assert estimate_messages_tokens([image, hidden]) == 4096 + estimate_value_tokens(clear) + 7


def test_string_subclass_keeps_its_iteration_rules():
    class ProjectedString(str):
        def __iter__(self):
            return iter("汉汉汉汉::::")

    assert estimate_value_tokens(ProjectedString("a" * 8)) == 6
