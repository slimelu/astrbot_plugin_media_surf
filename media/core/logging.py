"""Tagged AstrBot logger with optional debug output."""

from __future__ import annotations

from typing import Any


class TaggedLogger:
    """Thin wrapper that prefixes a tag onto every log record."""

    __slots__ = ("_debug_enabled", "_tag")

    def __init__(self, tag: str, *, debug_enabled: bool = False) -> None:
        self._tag = tag
        self._debug_enabled = debug_enabled

    def set_debug(self, enabled: bool) -> None:
        self._debug_enabled = enabled

    def _emit(self, level: str, msg: str, *args: Any, **kwargs: Any) -> None:
        # Standalone media workers must not initialize the AstrBot host on import.
        from astrbot.api import logger

        method = getattr(logger, level, None) or logger.info
        method(f"[{self._tag}] {msg}", *args, **kwargs)

    # public API ---------------------------------------------------------
    def exception(self, msg: str, *a: Any, **kw: Any) -> None:
        self._emit("exception", msg, *a, **kw)

    def info(self, msg: str, *a: Any, **kw: Any) -> None:
        self._emit("info", msg, *a, **kw)

    def warning(self, msg: str, *a: Any, **kw: Any) -> None:
        self._emit("warning", msg, *a, **kw)

    def error(self, msg: str, *a: Any, **kw: Any) -> None:
        self._emit("error", msg, *a, **kw)

    def debug(self, msg: str, *a: Any, **kw: Any) -> None:
        """Debug logs only emit when debug mode is on; downgrade to info so
        AstrBot's default INFO-level logger surfaces them, mirroring the
        previous codebase's convention."""

        if not self._debug_enabled:
            return
        self._emit("info", f"DBG {msg}", *a, **kw)


def get_logger(tag: str, *, debug_enabled: bool = False) -> TaggedLogger:
    return TaggedLogger(tag, debug_enabled=debug_enabled)
