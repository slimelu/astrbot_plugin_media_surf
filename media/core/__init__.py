"""Core domain primitives: config, types, constants, errors, logging."""

from .config import PluginConfig
from .constants import (
    BILI_DOMAINS,
    BV_REGEX,
    DEFAULT_USER_AGENT,
    LONG_URL_REGEX,
    SHORT_URL_REGEX,
)
from .exceptions import (
    MediaSurfError,
    NetworkError,
    TranscriptionError,
)
from .logging import get_logger

__all__ = [
    "BILI_DOMAINS",
    "BV_REGEX",
    "DEFAULT_USER_AGENT",
    "LONG_URL_REGEX",
    "SHORT_URL_REGEX",
    "MediaSurfError",
    "NetworkError",
    "PluginConfig",
    "TranscriptionError",
    "get_logger",
]
