"""Bilibili API surface."""

from .client import BilibiliHTTPClient
from .endpoints import (
    get_hot_comments,
    get_video_info,
    search_videos,
)
from .wbi import sign_params

__all__ = [
    "BilibiliHTTPClient",
    "get_hot_comments",
    "get_video_info",
    "search_videos",
    "sign_params",
]
