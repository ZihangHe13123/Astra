"""Image uploads and tool feedback use the same local bytes in a tiled model request."""

import asyncio
import base64
import io
import json

import pytest
from PIL import Image

from agent.cli.images import build_image_message_content
from agent.cli.models import model_profiles
from agent.core.msg import ContentBlock, Msg
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.image import register_image_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.vision_preprocessor import VisionPreprocessor
from test_core_fixes import CapturingVisionLLM, _collect_stream


def _agent(tmp_path, source, tool):
    class Reader(CapturingVisionLLM):
        async def chat_stream(self, messages, tools):
            self.calls.append(messages)
            if tool and len(self.calls) == 1:
                yield {"type": "tool_calls", "calls": [
                    {"id": "picture", "name": "read_image", "arguments": json.dumps({"path": str(source)})}
                ], "content": "", "usage": None}
                return
            yield {"type": "done", "content": "inspected", "usage": None}

    registry = ToolRegistry()
    register_image_tools(registry, workdir=str(tmp_path))
    llm = Reader(model_profiles()["deepseek-flash"].vision_preprocess)
    agent = ReActAgent("agent", llm, registry, max_iterations=3)
    agent.vision_preprocessor = VisionPreprocessor(tmp_path / "cache")
    agent.context.set_session(str(tmp_path / "session.json"))
    return agent, llm


def _turn(agent, blocks):
    return asyncio.run(_collect_stream(agent.reply_stream(Msg(content=blocks))))


@pytest.mark.parametrize("tool", [False, True], ids=["attachment", "read_image"])
@pytest.mark.parametrize(("format_name", "mime"), [("MPO", "jpeg"), ("PNG", "png"), ("WEBP", "webp")])
def test_tiling_reads_primary_pixels_even_if_the_suffix_says_jpeg(tmp_path, format_name, mime, tool):
    source = tmp_path / "phone.jpg"
    primary = Image.new("RGB", (900, 400), "red")
    options = {"save_all": True, "append_images": [Image.new("RGB", primary.size, "blue")]} if format_name == "MPO" else {}
    primary.save(source, format=format_name, **options)
    saved = source.read_bytes()
    agent, llm = _agent(tmp_path, source, tool)
    blocks = [ContentBlock.text("inspect")] if tool else build_image_message_content(str(source))
    events = _turn(agent, blocks)
    assert not [e for e in events if e.get("type") == "error"]
    assert any(e["type"] == "vision_preprocess" and e["protected"] for e in events)
    assert len(llm.calls) == 1 + int(tool)
    images = [part["image_url"]["url"] for message in llm.calls[-1] if isinstance(message["content"], list)
              for part in message["content"] if part["type"] == "image_url"]
    assert len(images) >= 3
    for url in images:
        with Image.open(io.BytesIO(base64.b64decode(url.partition(",")[2]))) as tile:
            red, green, blue = tile.convert("RGB").getpixel((tile.width // 2, tile.height // 2))
            assert red > 230 and max(green, blue) < 25
    assert build_image_message_content(str(source))[0].data["url"].startswith(f"data:image/{mime};base64,")
    assert source.read_bytes() == saved
    stored = SessionStore(tmp_path / "session.json").load(readonly=True)["messages"]
    assert "data:image" not in str(stored) and "phone.jpg" in str(stored)


@pytest.mark.parametrize("tool", [False, True], ids=["attachment", "read_image"])
def test_failed_preprocessing_is_recoverable_and_records_one_result(tmp_path, tool):
    source = tmp_path / "bad.jpg"
    source.write_bytes(b"not a jpeg")
    agent, llm = _agent(tmp_path, source, tool)
    events = _turn(agent, [ContentBlock.text("inspect")] if tool else build_image_message_content(str(source)))
    [error] = [e for e in events if e["type"] == "error"]
    assert error["code"] == "vision_preprocess_failed" and error["recoverable"]
    assert len(llm.calls) == int(tool)
    stored = SessionStore(tmp_path / "session.json").load(readonly=True)["messages"]
    assert sum(m.get("tool_call_id") == "picture" for m in stored) == int(tool)
    assert "data:image" not in str(stored)
    assert not [e for e in _turn(agent, [ContentBlock.text("continue")]) if e["type"] == "error"]
    assert len(llm.calls) == int(tool) + 1
