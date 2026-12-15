"""Structured exception hierarchy.

Replaces the substring-matching style of `_format_user_error` from the
previous implementation. Each exception carries its own user-facing message,
so handlers can surface a friendly description without parsing strings.
"""

from __future__ import annotations

class MediaSurfError(Exception):
    """Base class for all plugin-specific errors.

    `user_message` is what we surface to chat. Falls back to the standard
    string representation when not provided.
    """

    def __init__(self, message: str, *, user_message: str | None = None) -> None:
        super().__init__(message)
        self.user_message = user_message or message


class NetworkError(MediaSurfError):
    """Generic network failure (DNS, timeout, connection reset, etc.)."""

    def __init__(self, message: str = "网络请求失败") -> None:
        super().__init__(message, user_message="❌ 网络连接失败,请检查网络后重试")


class BilibiliAPIError(MediaSurfError):
    """B 站接口返回了非 0 的 code。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Bilibili API code={code}: {message}")
        self.code = code
        self.api_message = message
        self.user_message = f"❌ B 站接口返回错误 ({code}):{message}"


class RiskControlError(MediaSurfError):
    """B 站触发了风控(412/-352)。通常需要更换 cookie 或更换 IP。"""

    def __init__(self, message: str = "B 站风控拦截") -> None:
        super().__init__(
            message,
            user_message="❌ B 站触发风控,可能需要重新 /B站登录 或稍后重试",
        )


class DownloadError(MediaSurfError):
    """音频/视频下载失败。"""

    def __init__(self, message: str, *, user_message: str | None = None) -> None:
        super().__init__(
            message,
            user_message=user_message or "❌ 视频音频下载失败,可能是版权限制或视频已删除",
        )


class TranscriptionError(MediaSurfError):
    """字幕获取或 ASR 转写失败。"""

    def __init__(self, reason: str, *, stage: str = "asr") -> None:
        self.stage = stage
        self.reason = reason
        super().__init__(
            f"{stage}: {reason}",
            user_message="❌ 视频转写失败,请稍后重试或尝试其他视频",
        )
