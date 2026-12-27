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


def _leading_images(payload: str) -> tuple[list[str], str]:
    paths = []
    while match := _IMAGE_ARGUMENT.match(payload):
        path = next(value for value in match.groups() if value is not None)
        if not _local_image(path):
            break
        # Never consume a prompt word like "output.png" as another /image argument.
        try:
            if not _resolve_path(path).is_file():
                break
        except (OSError, RuntimeError, ValueError):
            break
        paths.append(path)
        payload = payload[match.end():].lstrip()
    return paths, payload


def _standalone_images(text: str) -> list[str]:
    value = text.strip()
    if not value or any(c in value for c in "\n\r\x00"):
        return []
    if value.startswith(("'", '"')) or _DRIVE.match(value):
        # Quoted and adjacent Windows paths are a common multi-file drag.
        paths, remainder = _leading_images(value)
        return paths if not remainder else []
    if not _local_image(value):
        return []
    # Prefer a single real filename, even when it includes spaces and an
    # extension. Split only an entire drop, never paths embedded in prose.
    matches = list(re.finditer(r"\.(?:png|jpe?g|webp|gif)(?=\s|$)", value, re.IGNORECASE))
    if len(matches) < 2:
        return [value]
    paths = []
    start = 0
    for match in matches:
        paths.append(value[start:match.end()].lstrip())
        start = match.end()
    try:
        if _resolve_path(value).is_file():
            return [value]
        if all(_local_image(path) and _resolve_path(path).is_file() for path in paths):
            return paths
    except (OSError, RuntimeError, ValueError):
        pass
    return []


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
            image_paths = _standalone_images(text)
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
