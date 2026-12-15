"""Xiaohongshu read tool implementation."""

from __future__ import annotations

import asyncio
import html
import re
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from astrbot.api import logger
from .native_tool_image import image_content, supports_tool_images
from mcp.types import CallToolResult, TextContent

from ..activity import observed
from ..access.control import is_allowed
from ..parsing.message_router import event_sources
from ..core.tasks import finish_thread
from ..xhs_source import _HOSTS, log_xhs_failure

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

    from ..services import MediaSurfServices


_NOTE = re.compile(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?")
_CHANGED = "当前会话已经切换，本次读取结果未加入新会话，请重新读取。"


def _images(data_urls):
    return [image for data in data_urls[:6] if (image := image_content(data)) is not None]


async def read_xiaohongshu(
    services: MediaSurfServices,
    event: AstrMessageEvent,
    url: str,
) -> str | CallToolResult:
    """Resolve the current note and return its evidence to the calling model."""
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if (
        not services.config.enable_xiaohongshu_read
        or not umo
        or not is_allowed(umo, config=services.config)
    ):
        return "小红书读取未开启或当前会话没有访问权限。"
    discussion = services.discussion
    order = discussion.turn_order(event)
    scope = await discussion.scope_for_event(event)
    if not scope:
        return "当前会话尚未就绪，请稍后重新读取。"
    try:
        url = html.unescape(url.strip())
        requested = urlsplit(url)
        note = _NOTE.fullmatch(requested.path)
        current_notes: dict[str, set[str]] = {}
        for source in event_sources(event):
            try:
                original = urlsplit(source)
                original_note = _NOTE.fullmatch(original.path)
                if (
                    original.scheme == "https"
                    and original.hostname in _HOSTS
                    and original.port in {None, 443}
                    and not original.username
                    and original_note
                ):
                    signed = current_notes.setdefault(original_note[1].lower(), set())
                    if parse_qs(original.query).get("xsec_token"):
                        signed.add(original.geturl())
            except ValueError:
                continue
        if current_notes and (not note or note[1].lower() not in current_notes):
            return "工具链接与当前消息分享的小红书笔记不一致，请使用本次分享的完整链接，不能改读另一条笔记。"
        if (
            requested.scheme == "https"
            and requested.hostname in _HOSTS
            and requested.port in {None, 443}
            and not requested.username
            and note
            and not parse_qs(requested.query).get("xsec_token")
        ):
            matches = current_notes.get(note[1].lower(), set())
            if len(matches) == 1:
                url = matches.pop()
        record = await observed(services, "xiaohongshu", "xiaohongshu_read", asyncio.wait_for(
            services.xhs.read(url, umo=umo, event=event),
            timeout=min(300, max(30, services.config.processing_timeout)),
        ))
        if not await discussion.still_current(event, scope, umo, [record], is_allowed):
            return _CHANGED
        attachments = []
        if record.get("note_type") == "video":
            from ..video_routes import mark_video_turn, protect_video_reply

            mark_video_turn(event)
            protect_video_reply(event)
        elif record.get("images"):
            try:
                context = services.astrbot_context
                provider = context.get_using_provider(umo) if context else None
                if supports_tool_images(provider):
                    images = await services.xhs.image_parts(record)
                    attachments = await finish_thread(_images, images)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Xiaohongshu attachments unavailable: %s", type(exc).__name__
                )
        text = await discussion.finish_read(event, scope, umo, order, record, is_allowed)
        if not text:
            return _CHANGED
        if attachments:
            image_count = len(record.get("gallery_urls") or record["images"])
            text += f"\n配图共 {image_count} 张，本次已附 {len(attachments)} 张。"
            return CallToolResult(
                content=[TextContent(type="text", text=text), *attachments]
            )
        return text
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log_xhs_failure(url, exc)
        return "未获得这条小红书笔记的内容，请确认完整分享链接或稍后重试。"
