"""AstrBot B站、小红书和微博阅读。"""

from pathlib import Path

from .core.config import PluginConfig
from .core.exceptions import (
    MediaSurfError,
    NetworkError,
    TranscriptionError,
)

__all__ = [
    "MediaSurfError",
    "NetworkError",
    "PluginConfig",
    "TranscriptionError",
]


def _load_version() -> str:
    """metadata.yaml 是版本号的唯一来源;这里解析它,避免多处硬编码漂移。"""

    meta = Path(__file__).resolve().parent.parent / "metadata.yaml"
    try:
        for line in meta.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "version":
                return value.strip().strip("\"'").lstrip("vV")
    except OSError:
        pass
    return "0.0.0"


__version__ = _load_version()
