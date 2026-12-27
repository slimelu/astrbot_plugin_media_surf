"""Register Bilibili tools using the discussion reader."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from ..access.control import is_allowed
from ..api.endpoints import search_videos
from ..parsing.message_router import resolve_bvid
from ..core.logging import get_logger
from ..services import MediaSurfServices
from ..video_ack import AckSession, timing, tool_result
from ..video_routes import mark_video_turn, protect_video_reply

logger = get_logger("MediaSurf/Tools")
_VIDEO_TOOL_TIMEOUT = 240
NATIVE_TOOL_TIMEOUT = 2100  # 240s preparation + 1800s native inspection + 60s cleanup
_VIDEO_EVIDENCE_LIMIT = 6000
OWNER_DOCUMENT_TOOL = "media_surf_read_owner_document"
OWNER_DOCUMENT_TOOLS = frozenset(
    prefix + name
    for name in (OWNER_DOCUMENT_TOOL, "dsh_read_owner_document")
    for prefix in ("", "mcp__markitdown-mcp__")
)

try:  # pragma: no cover - depends on installed AstrBot version
    from astrbot.core.agent.tool import FunctionTool  # type: ignore[import]
except Exception:
    FunctionTool = None  # type: ignore[assignment]


async def send_video_image(event, data):
    """Use the same in-memory image chain as chart delivery."""
    from astrbot.core.message.components import Image
    from astrbot.core.message.message_event_result import MessageChain

    async with asyncio.timeout(25):
        return await event.send(MessageChain(chain=[Image.fromBytes(data)])) is not False


def register_ai_tools(services: MediaSurfServices, astrbot_context: object, foreground=None) -> None:
    """Attach the search list/download tools to AstrBot's tool registry.

    Silently skips if `FunctionTool` is unavailable.
    """

    if FunctionTool is None or astrbot_context is None:
        logger.warning("AstrBot AI tools not available; skipping tool registration")
        return

    list_tool = _make_search_list_tool(services, foreground)
    download_tool = _make_search_download_tool(services, foreground)
    add = getattr(astrbot_context, "add_llm_tools", None)
    if not callable(add):
        logger.warning("astrbot_context.add_llm_tools missing; tools not registered")
        return
    add(list_tool)
    add(download_tool)
    logger.info("registered AI tools: bilibili_search_list, bilibili_search_download")


# ──────────────────────────── tool: list ───────────────────────────


async def _call_tool(tool, services, foreground, ctx, kwargs):
    event = getattr(getattr(ctx, "context", None), "event", None)
    with timing(tool.name):
        async with AckSession(event, tool.name, services=services, deferred=True):
            if foreground is not None:
                result = await foreground(tool._run, ctx, **kwargs)
            else:
                result = await tool._run(ctx, **kwargs)
    return tool_result(event, result)


def _make_search_list_tool(services: MediaSurfServices, foreground=None) -> object:
    @dataclass
    class _SearchListTool(FunctionTool):  # type: ignore[misc]
        name: str = "bilibili_search_list"
        suppress_tool_preamble = True
        description: str = (
            "搜索B站视频并返回视频列表(包含BV号)。"
            "仅返回搜索结果,不下载转写视频内容。"
            "如需下载转写视频内容,请将选中的BV号传给 bilibili_search_download 工具。"
        )
        parameters: dict = field(
            default_factory=lambda: {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "搜索关键词"},
                    "count": {"type": "integer", "description": "返回视频数量"},
                    "order": {
                        "type": "string",
                        "description": "totalrank/click/pubdate/dm/stow",
                    },
                    "duration": {
                        "type": "integer",
                        "description": "0=全部 1=10m内 2=10-30m 3=30-60m 4=60m+",
                    },
                },
                "required": ["keyword"],
            }
        )

        async def call(self, ctx, **kwargs):  # type: ignore[override]
            return await _call_tool(self, services, foreground, ctx, kwargs)

        async def _run(self, ctx, **kwargs):
            event = _allowed_event(services, ctx)
            if event is None:
                return "当前会话没有使用B站工具的权限。"
            keyword = str(kwargs.get("keyword") or "").strip()
            if not keyword:
                return "错误:请提供搜索关键词"
            try:
                count = max(1, min(50, int(kwargs.get("count") or services.config.default_count)))
                duration = int(kwargs.get("duration") or 0)
            except (ValueError, TypeError, OverflowError):
                return "视频数量和时长筛选需要整数。"
            order = kwargs.get("order") or "totalrank"
            if order not in ("totalrank", "click", "pubdate", "dm", "stow"):
                order = "totalrank"
            if duration not in (0, 1, 2, 3, 4):
                duration = 0
            try:
                async with AckSession(event, self.name, services=services, keyword=keyword):
                    result = await search_videos(
                        services.http_client,
                        keyword,
                        page_size=count,
                        order=order,
                        duration=duration,
                    )
            except Exception as exc:
                logger.warning("Bilibili search unavailable: %s", type(exc).__name__)
                return "暂时无法搜索B站，请稍后再试。"
            if not result or not result.results:
                return f"未找到与「{keyword}」相关的视频"
            payload = {
                "keyword": keyword,
                "total": result.num_results,
                "returned": len(result.results),
                "videos": [
                    {
                        "index": i + 1,
                        "bvid": v.bvid,
                        "title": v.title,
                        "author": v.author,
                        "play": v.play,
                        "duration": v.duration,
                        "url": v.url,
                    }
                    for i, v in enumerate(result.results)
                ],
            }
            return json.dumps(payload, ensure_ascii=False, indent=2)

    return _SearchListTool()


def _allowed_event(services, ctx):
    event = getattr(getattr(ctx, "context", None), "event", None)
    origin = getattr(event, "unified_msg_origin", "")
    if not getattr(services.config, "enable_bilibili_read", True):
        return None
    return event if origin and is_allowed(origin, config=services.config) else None


def _make_search_download_tool(services: MediaSurfServices, foreground=None) -> object:
    @dataclass
    class _ReadVideoTool(FunctionTool):
        name: str = "bilibili_search_download"
        suppress_tool_preamble = True
        description: str = "读取B站视频的字幕、元信息、热评与可用画面。已有同源素材时可直接讨论。"
        parameters: dict = field(default_factory=lambda: {
            "type": "object",
            "properties": {
                "video": {"type": "string", "description": "一个 BV号、av号、B站视频URL或 b23.tv 短链"},
            },
            "required": ["video"],
        })

        async def call(self, ctx, **kwargs):
            return await _call_tool(self, services, foreground, ctx, kwargs)

        async def _run(self, ctx, **kwargs):
            event = _allowed_event(services, ctx)
            if event is None:
                return "当前会话没有使用B站工具的权限。"
            video = kwargs.get("video") or kwargs.get("url")
            values = [video] if isinstance(video, str) else kwargs.get("bv_list")
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
                return "请提供 BV号、av号或B站视频链接。"

            from ..video_chat import run_tool
            return await run_tool(services, event, "bili:" + "|".join(values[:3]),
                                  lambda worker: self._read(worker, values))

        async def _read(self, event, values):
            discussion = services.discussion
            umo = event.unified_msg_origin
            order = discussion.turn_order(event)
            values = list(dict.fromkeys(values))
            records = []
            try:
                from ..native_video import extra_timeout
                timeout = min(_VIDEO_TOOL_TIMEOUT, services.config.processing_timeout)
                async with asyncio.timeout(timeout + extra_timeout(event, services.config)):
                    scope = await discussion.scope_for_event(event)
                    bvids = []
                    for value in values[:3]:
                        bvid = await resolve_bvid(services, value)
                        if bvid and bvid not in bvids:
                            bvids.append(bvid)
                    if not bvids:
                        return "没有找到有效的B站视频。"
                    mark_video_turn(event)
                    protect_video_reply(event)
                    for bvid in bvids:
                        record = await discussion.read_video(
                            bvid, umo=umo, scope=scope, event=event,
                            detail=any(type(part).__name__ == "Reply" for part in event.get_messages()),
                        )
                        if not await discussion.still_current(event, scope, umo, [record], is_allowed):
                            return "当前会话已切换，请重新读取。"
                        await discussion.remember(scope, record, sender_id=discussion.sender_id(event), turn_order=order)
                        records.append(record)
            except TimeoutError:
                if not records:
                    return "视频读取超时，暂未取得资料。"
            except Exception as exc:
                logger.warning("Bilibili tool unavailable: %s", type(exc).__name__)
            if not records:
                return "暂未读到视频资料。"
            if not await discussion.still_current(event, scope, umo, records, is_allowed):
                return "当前会话已切换，请重新读取。"
            if getattr(event, "_video_chat_worker", False):
                event._video_chat_tool_ok = any(
                    r.get("basis") not in {"unavailable", "metadata_only"}
                    and r.get("evidence_level") != "metadata_only" for r in records)
            result = discussion.render_records(records, umo=umo)
            suffix = "\n（单次可读三条，其余可另读）" if len(values) > 3 else ""
            if len(result) + len(suffix) > _VIDEO_EVIDENCE_LIMIT:
                suffix = "\n（结果已节选）" + suffix
                result = result[:_VIDEO_EVIDENCE_LIMIT - len(suffix)]
            return result + suffix

    return _ReadVideoTool(execution_timeout=NATIVE_TOOL_TIMEOUT)
