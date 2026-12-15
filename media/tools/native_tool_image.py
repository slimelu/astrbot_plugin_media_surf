"""Prepare bounded tool images for the active agent provider."""

import base64
from io import BytesIO

from mcp.types import ImageContent
from PIL import Image

from astrbot.core.agent.runners import tool_loop_agent_runner as runner

from ..core.llm_client import supports_images

MAX_IMAGE_PIXELS = 24_000_000
_MAX_ATTACHMENT_BYTES = 512 * 1024
_MAX_IMAGE_EDGE = 2048


def supports_tool_images(provider) -> bool:
    """Resolve the runner capability, or use the session outside tool execution.

    Args:
        provider: Session provider when no runner capability is bound.

    Returns:
        Whether the provider accepts images, including legacy unset modalities.
    """
    capability = getattr(runner, "tool_image_supported", None)
    if isinstance(capability, bool):
        return capability
    getter = getattr(capability, "get", None)
    try:
        current = getter() if callable(getter) else None
    except (LookupError, TypeError):
        current = None
    if isinstance(current, bool):
        return current
    return provider is not None and supports_images(provider)


def image_content(data: bytes | str) -> ImageContent | None:
    """Build Gemini and Codex compatible JPEG/PNG image content.

    Args:
        data: Downloaded image bytes or a validated image data URL.

    Returns:
        An attachment within the size budget, or None for invalid image data.
    """
    try:
        if isinstance(data, str):
            header, sep, encoded = data.partition(",")
            if (
                not sep
                or not header.startswith("data:image/")
                or not header.endswith(";base64")
            ):
                return None
            data = base64.b64decode(encoded, validate=True)
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > MAX_IMAGE_PIXELS:
                return None
            source.load()
            if (
                source.format in {"JPEG", "PNG"}
                and not getattr(source, "is_animated", False)
                and max(source.size) <= _MAX_IMAGE_EDGE
                and len(data) <= _MAX_ATTACHMENT_BYTES
            ):
                mime = Image.MIME[source.format]
            else:
                source.thumbnail(
                    (_MAX_IMAGE_EDGE, _MAX_IMAGE_EDGE), Image.Resampling.LANCZOS
                )
                rgba = source.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
                while True:
                    buffer = BytesIO()
                    rgb.save(buffer, "JPEG", quality=85)
                    if buffer.tell() <= _MAX_ATTACHMENT_BYTES:
                        data = buffer.getvalue()
                        mime = "image/jpeg"
                        break
                    rgb.thumbnail(
                        (max(1, rgb.width // 2), max(1, rgb.height // 2)),
                        Image.Resampling.LANCZOS,
                    )
        return ImageContent(
            type="image", data=base64.b64encode(data).decode("ascii"), mimeType=mime
        )
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
