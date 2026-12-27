"""Image attachment helpers shared by CLI frontends."""

import mimetypes
import re
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

from agent.core.msg import APPSHOT_UNTRUSTED_PREFIX, ContentBlock


SUPPORTED_IMAGE_MIME_TYPES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
}

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

# Keep automatic file probes bounded for large pastes, as in the terminal.
_MAX_DROP_BYTES = 16_384
_MAX_DROP_PARTS = 64
_MAX_RELATIVE_PARTS = 10  # Up to 55 possible filename spans.
_DROP_TOO_LONG = "图片路径过多或过长，已保留原文。请分批粘贴。"
_DROP_AMBIGUOUS = "图片路径有多种拆分方式，已保留原文。请给每个路径加引号。"


class ImageTooLarge(ValueError):
    pass


def _oversize_notice(max_bytes: int, position: int = 1) -> str:
    return f"第 {position} 张图片超过 {max_bytes:,} 字节，未上传。"


def build_image_message_content(
    path: str, prompt: str = "", max_bytes: int = 10 * 1024 * 1024, *,
    original_command: str | None = None, on_notice: Callable[[str], None] | None = None,
) -> list[ContentBlock]:
    image_path = _resolve_path(path)

    if not image_path.exists():
        raise FileNotFoundError(f"Image not found: {image_path}")
    if not image_path.is_file():
        raise ValueError(f"Not a file: {image_path}")

    size = image_path.stat().st_size
    if size > max_bytes:
        # An explicit /image may have no prompt at all. Keep the path as
        # text and tell both the user and the model that no image arrived.
        if original_command is not None:
            note = _oversize_notice(max_bytes)
            if on_notice:
                on_notice(note)
            return [ContentBlock.text(f"{original_command}\n[{note}]")]
        raise ImageTooLarge(f"Image is too large: {size} bytes > {max_bytes} bytes")

    mime, _ = mimetypes.guess_type(str(image_path))
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in SUPPORTED_IMAGE_MIME_TYPES:
        raise ValueError(f"Unsupported image type: {mime or image_path.suffix or 'unknown'}")

    blocks = []
    if prompt.strip():
        blocks.append(ContentBlock.text(prompt.strip()))
    blocks.append(ContentBlock.local_image(image_path.read_bytes(), mime, str(image_path)))
    return blocks


# Only /image has arguments. In ordinary prose even a quoted file name can be
# the subject of a question or the destination of a rename.
_IMAGE_ARGUMENT = re.compile(
    r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|([a-z]:[\\/][^\r\n]*?\.(?:png|jpe?g|webp|gif))|(\S+))"""
    r"""(?=\s|$|[a-z]:[\\/])""",
    re.IGNORECASE,
)
_DRIVE = re.compile(r"^[a-z]:[\\/](?![\\/])", re.IGNORECASE)


def _local_image(path: str) -> bool:
    # A UNC lookup can contact a remote host before we even read the file.
    return (path == path.strip() and path.lower().endswith(IMAGE_EXTENSIONS)
            and "://" not in path
            and not re.search(r"^[\\/]{2}|[\r\n\x00]", path)
            and (not re.match(r"^[a-z][a-z\d.+-]*:", path, re.IGNORECASE) or bool(_DRIVE.match(path))))


def _existing_image(path: str) -> bool:
    try:
        return _local_image(path) and _resolve_path(path).is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _leading_images(payload: str) -> tuple[list[str], str]:
    paths = []
    while match := _IMAGE_ARGUMENT.match(payload):
        path = next(value for value in match.groups() if value is not None)
        # Never consume a prompt word like "output.png" as another /image argument.
        if not _existing_image(path):
            break
        paths.append(path)
        payload = payload[match.end():].lstrip()
    return paths, payload


def _relative_drop(value: str, ends: list[int], on_notice: Callable[[str], None] | None) -> list[str]:
    # Retain at most two ways to read each prefix. Multiple complete readings
    # could send an unintended file, so require explicit quotes in that case.
    if len(ends) > _MAX_RELATIVE_PARTS:
        if on_notice:
            on_notice(_DROP_TOO_LONG)
        return []
    options: list[list[list[str]]] = [[[]]]
    for end in ends:
        choices = []
        for i, prior in enumerate(options):
            if not prior:
                continue
            path = value[ends[i - 1] if i else 0:end].lstrip()
            if _existing_image(path):
                choices.extend([*prefix, path] for prefix in prior)
                if len(choices) > 1:
                    break
        options.append(choices[:2])
    if len(options[-1]) > 1 and on_notice:
        on_notice(_DROP_AMBIGUOUS)
    return options[-1][0] if len(options[-1]) == 1 else []


def _standalone_images(text: str, on_notice: Callable[[str], None] | None = None) -> list[str]:
    value = text.strip()
    if (not re.search(r"""\.(?:png|jpe?g|webp|gif)["']?$""", value, re.IGNORECASE)
            or re.search(r"""[\n\r\x00]|(?:^|\s)["']?[\\/]{2}|://""", value)):
        return []
    if len(value) > _MAX_DROP_BYTES or len(value.encode("utf-8", "replace")) > _MAX_DROP_BYTES or len(re.findall(
        r"""\.(?:png|jpe?g|webp|gif)(?=["']?(?:\s|$)|[a-z]:[\\/])""", value, re.IGNORECASE
    )) > _MAX_DROP_PARTS:
        if on_notice:
            on_notice(_DROP_TOO_LONG)
        return []
    if value.startswith(("'", '"')) or (_DRIVE.match(value) and value.endswith(("'", '"'))):
        paths, remainder = _leading_images(value)
        return paths if not remainder else []
    if not _local_image(value):
        return []
    # Each file in an absolute-path drop has its own root. A filename
    # like "first.png copy.jpg" never selects a separate local copy.jpg.
    if _DRIVE.match(value):
        boundary = r"(?=\s*[a-z]:[\\/]|$)"  # Explorer can omit spaces.
    elif value.startswith(("/", "~/")):
        boundary = r"(?=\s+~?/|$)"
    else:
        boundary = r"(?=\s|$)"
    ends = [m.end() for m in re.finditer(r"\.(?:png|jpe?g|webp|gif)" + boundary, value, re.IGNORECASE)]
    if len(ends) < 2:
        return [value]
    if not _DRIVE.match(value) and not value.startswith(("/", "~/")):
        return _relative_drop(value, ends, on_notice)
    if _existing_image(value):
        return [value]
    paths = [value[start:end].lstrip() for start, end in zip([0, *ends[:-1]], ends, strict=True)]
    return paths if all(_existing_image(path) for path in paths) else []


def build_user_message_content(
    text: str, max_bytes: int = 10 * 1024 * 1024, *,
    image_paths: list[str] | None = None, on_notice: Callable[[str], None] | None = None,
) -> list[ContentBlock]:
    """Attach intentional images without removing their names from ordinary text."""
    prompt = text
    selected = image_paths is not None
    command = None
    if image_paths is None:
        command = re.match(r"^/image\s+", text, re.IGNORECASE)
        if command:
            image_paths, remaining = _leading_images(text[command.end():])
            if image_paths:
                selected = True
                prompt = remaining or "Describe this image."
        else:
            image_paths = _standalone_images(text, on_notice)
    elif not isinstance(image_paths, list) or not all(
        isinstance(path, str) and _local_image(path) and (path in text or path.replace('"', r'\"') in text)
        for path in image_paths
    ):
        raise ValueError("Invalid image selection")

    images = []
    skipped = []
    for position, path in enumerate(dict.fromkeys(image_paths), 1):
        try:
            images.extend(build_image_message_content(path, max_bytes=max_bytes))
        except ImageTooLarge:
            note = _oversize_notice(max_bytes, position)
            if command:
                skipped.append(f"[{note}]")
            if on_notice:
                on_notice(note)
        except (ValueError, RuntimeError, OSError):
            if selected and on_notice:
                on_notice("无法读取所选图片，已跳过该附件并保留原文。")
    if skipped:
        return [ContentBlock.text("\n".join([text, *skipped])), *images]
    return [ContentBlock.text(prompt if images else text), *images]


def _image_label(source: object) -> str:
    # Saved conversations can move between operating systems. Keep only the
    # filename, never the original directory, inline bytes or URL credentials.
    if not isinstance(source, str) or source[:5].lower() == "data:":
        return "[Image: attached image]"
    if "://" in source:
        try:
            source = urlsplit(source).path
        except ValueError:
            return "[Image: attached image]"
    return f"[Image: {PureWindowsPath(source).name or 'attached image'}]"


def message_display_text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)

    lines = []
    for part in content:
        if not isinstance(part, dict):
            continue
        metadata = part.get("metadata")
        source = (metadata.get("source_path") if isinstance(metadata, dict) else None) or part.get("source_path")
        if part.get("type") == "text":
            text = part.get("text", "")
            # Stored labels can already contain a query string or part of a
            # data URL. Rebuild only attachment labels, leaving user prose alone.
            if source and isinstance(text, str) and text.startswith("[Image: ") and text.endswith("]"):
                lines.append(_image_label(source))
            elif isinstance(text, str) and text:
                lines.append("[Appshot UI context]" if text.startswith(APPSHOT_UNTRUSTED_PREFIX) else text)
        elif part.get("type") == "appshot_image":
            lines.append("[Appshot image]")
        elif part.get("type") == "image_url":
            image = part.get("image_url", {})
            lines.append(_image_label(source or (image.get("url") if isinstance(image, dict) else image)))
    return "\n".join(lines)


def _resolve_path(path: str) -> Path:
    image_path = Path(path.strip()).expanduser()
    if not image_path.is_absolute():
        image_path = Path.cwd() / image_path
    return image_path.resolve()
