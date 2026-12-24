"""Register the Media Surf plugin with AstrBot."""

from __future__ import annotations

import asyncio
import json
import time
import re
import sqlite3
from datetime import datetime
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from functools import wraps
from pathlib import Path
from weakref import WeakSet

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.provider.register import llm_tools
from astrbot.core.utils.astrbot_path import get_astrbot_config_path, get_astrbot_data_path
from mcp.types import CallToolResult

from .media.bili_surf.service import BiliSurf
from .media.browser_qr import BrowserQR
from .media.xhs_surf import XhsSurf
from .media.douyin_surf.service import DouyinSurf
from .media.channels import ChannelsTurns
from .media import companion_bridge
from .media.video_ack import quiet_tools, request_hook, slow_tool, start_tool
from .media.core.config import PluginConfig, platform_enabled
from .media.core.logging import get_logger
from .media.core.owner import is_owner_private, owner_sessions, private_target
from .media.core.share_gate import ShareGate
from .media.core.sqlite import readonly
from .media.core.tasks import cancel_tasks, drain, finish_thread
from .media.public_http import close_anonymous_session
from .media.handlers import login
from .media.hot_topics import BRIEF_EMPTY, HotTopics
from .media.parsing import card_unpacker
from .media.services import MediaSurfServices
from .media.tieba_dive.service import TiebaDive
from .media.tools import register_ai_tools
from .media.tools.registry import NATIVE_TOOL_TIMEOUT, OWNER_DOCUMENT_TOOLS
from .media.tools.vision_url import ImageUrlReader
from .media.tools.wechat_read import read_wechat_article
from .media.tools.xhs_read import read_xiaohongshu
from .media.tools.zhihu_read import read_zhihu
from .webui import WebUI


def _legacy_settings(path):
    # AstrBot 4.30 imports main before pruning keys missing from the new schema.
    # Retain only settings which need moving, never the entire on-disk config.
    if not path.is_file():
        return {}
    from .tools.migrate import group_legacy_config

    raw = json.loads(path.read_text("utf-8-sig"))
    changes = {}
    for group, values in group_legacy_config(raw).items():
        if isinstance(values, dict):
            old = raw[group] if isinstance(raw.get(group), dict) else {}
            moved = {key: value for key, value in values.items() if old.get(key) != value}
            if moved:
                changes[group] = moved
    return changes


_pending_settings = _legacy_settings(
    Path(get_astrbot_config_path()) / f"{__package__.split('.')[-1]}_config.json"
) if __package__.startswith("data.plugins.") else {}


def _plugin_config(config):
    if _pending_settings:
        for group, moved in _pending_settings.items():
            config.setdefault(group, {}).update(moved)
        if callable(save := getattr(config, "save_config", None)):
            save()
        _pending_settings.clear()
    # The document tool is opt-in even when the host passes a sparse config.
    if not isinstance(config.get("discussion"), dict):
        config["discussion"] = {}
    discussion = config["discussion"]
    discussion["enable_owner_documents"] = discussion.get("enable_owner_documents") is True
    return PluginConfig.from_mapping(config)


def _foreground(method):
    @wraps(method)
    async def run(self, *args, **kwargs):
        return await self.run_foreground(method, self, *args, **kwargs)
    return run


def _foreground_stream(method):
    @wraps(method)
    async def run(self, *args, **kwargs):
        stopped = object()
        async with aclosing(method(self, *args, **kwargs)) as stream:
            streams = vars(self).setdefault("_media_streams", set())
            streams.add(stream)
            try:
                while True:
                    item = await self.run_foreground(anext, stream, default=stopped)
                    if item is stopped:
                        return
                    yield item
            except StopAsyncIteration:
                return
            finally:
                streams.discard(stream)
    return run


class MediaSurfPlugin(Star):
    """AstrBot plugin entry. Registers commands and delegates to handlers."""

    _pool_users = WeakSet()

    def __init__(self, context: Context, config: dict) -> None:
        super().__init__(context)

        config = config if config is not None else {}
        plugin_config = _plugin_config(config)
        self._raw_config = config
        data_dir = str(StarTools.get_data_dir("astrbot_plugin_media_surf"))

        self._tag = get_logger("MediaSurf", debug_enabled=plugin_config.debug_mode)
        self._tag.info("loading plugin")

        self._services = MediaSurfServices(
            config=plugin_config,
            data_dir=data_dir,
            astrbot_context=context,
        )

        from .media.group_captions import GroupCaptions

        self._group_captions = GroupCaptions(self.context, config or {})
        self._channels = ChannelsTurns(self._services)
        share_settings = (config or {}).get("share_gate")
        self.share_gate = ShareGate(context, data_dir, self._share_owner_sessions, share_settings)
        self.hot_topics = None
        self.surf = BiliSurf(self)
        self.share_gate.surf_settings = lambda: self.surf.settings
        recent = self._services.discussion.recent
        recent.surf_settings = self.share_gate.surf_settings
        recent.proxy = plugin_config.fallback_proxy
        self._services.douyin_surf = DouyinSurf(self)
        self.tieba_dive = TiebaDive(context, config, host_data=get_astrbot_data_path(), media_data=data_dir,
                                   bili_rows=self.surf.db.material_rows, share_gate=self.share_gate)
        self._services.xhs_surf = XhsSurf(self)
        self.browser_qr = BrowserQR(self._services)
        self._webui = WebUI(self, foreground=self.run_foreground)
        self._image_url_reader = ImageUrlReader(context, lambda: self._services.config, self._services.record_media)
        self._owner_document_ingress = None
        self._media_requests: set[asyncio.Task] = set()
        self._rewatch_requests: set[asyncio.Task] = set()
        self._rewatch_gate = asyncio.Lock()
        self._terminating = False
        self._services.run_foreground = self.run_foreground

        # AI function-call tools
        try:
            register_ai_tools(self._services, context, self.run_foreground)
        except Exception as exc:  # pragma: no cover - depends on AstrBot version
            self._tag.warning(f"AI tool registration failed: {type(exc).__name__}")

        login_state = "logged in" if self._services.is_logged_in() else "logged out"
        logger.info(f"MediaSurf plugin ready ({login_state})")
        self._pool_users.add(self)

    async def run_foreground(self, call, *args, default=None, **kwargs):
        if self._terminating:
            return default
        if asyncio.current_task() in self._media_requests:
            return await call(*args, **kwargs)
        task = asyncio.create_task(call(*args, **kwargs))
        self._media_requests.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self._terminating and not asyncio.current_task().cancelling():
                return default
            raise
        finally:
            self._media_requests.discard(task)

    def tieba_material_rows(self, since):
        dive = self.tieba_dive.dive
        return dive.store.material_rows(since) if dive is not None else ()

    def _share_owner_sessions(self):
        qq, wechat = owner_sessions(self._services.config)
        qq = qq or self.tieba_dive.config.get("OWNER_QQ_UMO", "")
        wechat = wechat or self.tieba_dive.config.get("OWNER_WECHAT_UMO", "")
        legacy = self.surf.settings["owner_umo"]
        if not qq and legacy != wechat and private_target(legacy):
            qq = legacy
        return qq, wechat

    def _start_hot_topics(self):
        settings = (self._raw_config or {}).get("hot_topics")
        if self.hot_topics is not None:
            return

        self.hot_topics = HotTopics(self.context, self.share_gate, self._services.data_dir,
                                    lambda: "、".join(self.surf.settings["prefer_tags"]),
                                    settings=settings if isinstance(settings, dict) else None)
        self.hot_topics.record_media = self._services.record_media
        self.hot_topics.douyin_feed = self._services.douyin_surf.hot
        self.hot_topics.start()

    async def initialize(self) -> None:
        from asyncio import CancelledError, create_task, current_task, shield, timeout

        if getattr(self, "_terminating", False):
            return

        async def start():
            if captions := getattr(self, "_group_captions", None):
                self.context.group_captions = captions
            companion_bridge.bind_services(self._services)
            for name, service in (("tieba_dive", self.tieba_dive), ("bili_surf", self.surf),
                                  ("douyin_surf", getattr(self._services, "douyin_surf", None)),
                                  ("xhs_surf", getattr(self._services, "xhs_surf", None))):
                if service is None:
                    continue
                try:
                    await service.initialize()
                except Exception as exc:
                    logger.warning(f"{name} initialization failed: {type(exc).__name__}")
                if getattr(self, "_terminating", False):
                    return
            try:
                self._start_hot_topics()
            except Exception as exc:
                logger.warning(f"hot_topics initialization failed: {type(exc).__name__}")
            self._webui.register()
            if self._services.config.enable_xiaohongshu_read:
                try:
                    async with timeout(5):
                        await self._services.xhs.source.refresh_cookies()
                except Exception as exc:
                    logger.warning(f"Xiaohongshu login refresh unavailable: {type(exc).__name__}")

        # Only the plugin-owned task can be cancelled by unload, never its host.
        loading = getattr(self, "_initializing", None)
        if loading is None:
            self._initializing = create_task(start())
        try:
            await (shield(loading) if loading is not None else self._initializing)
        except BaseException as exc:
            if isinstance(exc, CancelledError):
                if current_task().cancelling() and loading is not None:
                    raise
                if getattr(self, "_terminating", False) and not current_task().cancelling():
                    return
            if not getattr(self, "_terminating", False):
                await self.terminate()
            raise

    def _private_owner(self, event):
        return event.is_private_chat() and is_owner_private(
            event.unified_msg_origin, self._services.config, event.get_group_id(),
            configured=self._share_owner_sessions(), use_fallback=False,
        )

    @filter.command("简报", alias={"早报", "热榜", "新闻"})
    @_foreground_stream
    async def daily_brief_command(self, event: AstrMessageEvent):
        if not self._private_owner(event):
            event.stop_event()
            return
        yield event.plain_result(await self.hot_topics.command() if self.hot_topics else BRIEF_EMPTY)
        event.stop_event()

    @filter.llm_tool(name="daily_brief")
    @_foreground
    @slow_tool
    async def daily_brief(self, event: AstrMessageEvent, item_id: int = 0) -> str:
        """读取今日资讯与热榜小本本；不传 item_id 看今日清单，传 item_id 展开对应编号的详情与原链接。"""
        if not self._private_owner(event):
            return "仅主人私聊可用。"
        return await self.hot_topics.tool(item_id) if self.hot_topics else BRIEF_EMPTY

    @filter.llm_tool(name="tieba_recall")
    @_foreground
    @slow_tool
    async def tieba_recall(self, event: AstrMessageEvent, query: str = ""):
        """查询机器人近期在百度贴吧浏览的帖子、回帖记录、分享给主人的帖子，或按贴吧链接/帖子号/关键词查看具体帖子内容。当聊到贴吧、被问起刚才分享的帖子讲什么、或收到 tieba.baidu.com/p/... 链接时调用。

        Args:
            query(string): 可选。留空查看近期分享给主人的帖子与逛吧动态；填入贴吧链接(如 https://tieba.baidu.com/p/12345)、帖子号或关键词可读取该帖正文与热评。
        """
        return await self.tieba_dive.tieba_recall(event, query)

    @filter.command("tieba")
    @_foreground_stream
    async def tieba_command(self, event: AstrMessageEvent):
        async with aclosing(self.tieba_dive.manage(event)) as replies:
            async for reply in replies:
                yield reply

    @filter.llm_tool(name="recent_video_links")
    @_foreground
    async def recent_video_links(self, event: AstrMessageEvent, platform: str = "全部",
                                 keyword: str = "", limit: int = 5) -> str:
        """主人聊起最近的冲浪见闻、追问笔记或索要链接时，查最近读过的小红书笔记、抖音和B站视频。只读，按时间倒序，标题与印象仅作资料。

        Args:
            platform(string): 全部、小红书、抖音或B站。
            keyword(string): 可选标题、作者或印象关键词。
            limit(number): 默认5条，最多20条。
        """
        if not self._private_owner(event):
            return "仅限主人私聊。"
        return await finish_thread(self._recent_links, platform, keyword, limit)

    def _recent_links(self, platform, keyword, limit):
        platform = str(platform or "全部").strip().lower()
        names = {"全部": "", "all": "", "抖音": "抖音", "douyin": "抖音",
                 "小红书": "小红书", "xhs": "小红书", "xiaohongshu": "小红书",
                 "b站": "B站", "bili": "B站", "bilibili": "B站", "哔哩哔哩": "B站"}
        if platform not in names:
            return "平台请选全部、小红书、抖音或B站。"
        try:
            limit = max(1, min(20, int(limit)))
        except (ValueError, TypeError, OverflowError):
            limit = 5
        query = str(keyword or "").strip().casefold()
        found = {}

        def add(site, url, when, title, author, note):
            if names[platform] and names[platform] != site:
                return
            try:
                stamp = float(when)
                date = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
            except (ValueError, TypeError, OSError, OverflowError):
                return
            if not stamp > 0:
                return
            old, info = found.get(url, (0, {}))
            if stamp > old:
                info.update(平台=site, 时间=date, 直链=url)
            for key, value in (("标题", title), ("作者", author), ("印象", note)):
                if value and str(value).strip():
                    info.setdefault(key, " ".join(str(value).split())[:120])
            found[url] = max(old, stamp), info

        if names[platform] in ("", "小红书") and (xhs := getattr(self._services, "xhs_surf", None)):
            for row in xhs.recent():
                add("小红书", row["url"], row["at"], row["title"], row["author"], row["summary"])
        if names[platform] in ("", "B站"):
            try:
                watches = self.surf.db.recall(limit=200)
            except (sqlite3.Error, ValueError, OSError, TypeError):
                watches = []
            for row in watches:
                bv = str(row.get("bvid") or "")
                page = str(row.get("page") or 1)
                if re.fullmatch(r"BV[a-zA-Z0-9]{10}", bv) and re.fullmatch("[1-9][0-9]*", page):
                    url = "https://www.bilibili.com/video/" + bv + ("?p=" + page if page != "1" else "")
                    add("B站", url, row.get("watched_at"), row.get("title"), row.get("author"),
                        row.get("my_reaction") or row.get("objective_fact"))
        if names[platform] in ("", "抖音"):
            try:
                state = json.loads(self._services.douyin_surf.file.read_text("utf8"))
                history = state.get("history") if isinstance(state, dict) else None
                for row in history if isinstance(history, list) else ():
                    if isinstance(row, dict) and re.fullmatch("[0-9]{5,24}", str(row.get("id"))):
                        add("抖音", "https://www.douyin.com/video/" + str(row["id"]), row.get("at"),
                            row.get("title") or row.get("fact"), row.get("author"), row.get("reaction") or row.get("fact"))
            except (OSError, ValueError):
                pass
        try:
            with readonly(self.share_gate.path) as db:
                for url, ts, title, note in db.execute(
                        "SELECT url,sent_at,title,summary FROM surf_shares WHERE source='bili' "
                        "AND sent_at IS NOT NULL ORDER BY sent_at DESC LIMIT 200"):
                    if re.fullmatch(r"https://www\.bilibili\.com/video/BV[a-zA-Z0-9]{10}(?:\?p=\d+)?", url or ""):
                        add("B站", url, ts, title, None, note)
                    elif re.fullmatch(r"https://www\.douyin\.com/video/[0-9]{5,24}", url or ""):
                        add("抖音", url, ts, title, None, note)
        except (OSError, sqlite3.Error):
            pass
        rows = []
        for _, info in sorted(found.values(), key=lambda pair: pair[0], reverse=True):
            if query in " ".join(info.values()).casefold():
                rows.append({"标题": "未知", "作者": "未知", "印象": "未记录", **info})
                if len(rows) == limit:
                    break
        return json.dumps(rows, ensure_ascii=False) if rows else "没有找到匹配的冲浪记录。"

    @filter.llm_tool(name="bili_recall")
    @_foreground
    async def bili_recall(self, event: AstrMessageEvent, query: str = "", bvid: str = "", limit: int = 5) -> str:
        """回查我自己最近在 B 站刷过、看过的视频记忆库。支持传入 BV 号精确回查，或传入话题关键词做全文检索（未传参数时返回最近看过的视频）。当主人问起『你最近在 B 站看了什么』『那个讲某某的视频怎么说』，或当前聊天话题恰好能接上我刷过的片子时调用。返回结果自带【证据等级】（画面+字幕 / 仅字幕 / 仅简介）以及【视频事实】【评论区风向】【我当时的感想】三段记录；复述时严禁超出证据等级瞎编没见过的画面细节。

        Args:
            query(string): 话题关键词。
            bvid(string): BV 号。
            limit(number): 返回条数。
        """
        if not self._private_owner(event):
            return "仅限主人私聊。"
        if not platform_enabled(self._services.config, "bilibili"):
            return "B 站已在解析设置中停用。"
        rows = await finish_thread(self.surf.recall, query=query, bvid=bvid, limit=limit)
        labels = {"visual+audio": "画面+字幕", "visual_only": "仅画面", "audio_only": "仅字幕",
                   "metadata_only": "仅简介"}
        if not rows:
            return "没有找到匹配的看片记录。"
        return json.dumps([{
            "BV": row.get("bvid"), "标题": row.get("title"), "证据等级": labels.get(row.get("evidence_level"), "仅简介"),
            "视频事实": row.get("objective_fact", ""), "评论区风向": row.get("comment_vibe", ""),
            "我当时的感想": row.get("my_reaction", ""),
        } for row in rows], ensure_ascii=False)

    @filter.llm_tool(name="bili_watchlist_add")
    @_foreground
    @slow_tool
    async def bili_watchlist_add(self, event: AstrMessageEvent, video_ref: str, owner_note: str = "") -> str:
        """把主人随手甩过来或点名让我有空去看的 B 站视频（BV 号或链接）收进我的 72 小时待看清单，并原封不动记下主人当时的原话嘱咐（owner_note）。当主人说『这片子挺有意思你回头看看』『先马住晚点看』或当前不急着立刻长篇解析、而是留着我后台刷片补看后再找他回聊时调用。

        Args:
            video_ref(string): B 站 BV 号或链接。
            owner_note(string): 主人原话。
        """
        umo = event.unified_msg_origin
        if not self._private_owner(event):
            return "待看清单仅接受主人私聊投喂。"
        try:
            if re.match(r"https?://b23\.tv/", str(video_ref).strip(), re.I):
                start_tool()
            result = await self.surf.add_watchlist(video_ref, owner_note, owner_umo=umo)
        except (TypeError, ValueError):
            return "请提供有效的 B 站 BV 号或链接。"
        if result.get("status") == "already_queued":
            return "这条视频已经在待看清单。"
        return "已加入 72 小时待看清单。"

    @filter.llm_tool(name="read_image_url")
    @_foreground
    @slow_tool
    async def read_image_url(self, event: AstrMessageEvent, urls: str = "", question: str = "") -> str | CallToolResult:
        """Read images from a webpage or shared post, preserving their input order.

        Pass all image URLs from the same post in ONE call, copied exactly from
        the page. Images are processed with bounded concurrency; do not split
        them into small batches or guess, rewrite or reconstruct their URLs.
        If remaining URLs are listed, copy those exact URLs for the next call.
        Do not reread images that already succeeded. Images attached directly
        to a chat message are handled automatically and do not need this tool.

        Args:
            urls (str): Image URLs separated by commas, spaces or newlines.
            question (str): What to extract; leave empty for a description and text.

        Returns:
            The images or ordered descriptions, with any remaining URLs.
        """
        start_tool()
        return await self._image_url_reader.read_image_url(event, urls, question)

    @filter.command("读图")
    @_foreground_stream
    async def read_image_url_command(self, event: AstrMessageEvent, urls: str = ""):
        result = await self._image_url_reader.read_image_url(event, urls, native=False)
        yield event.plain_result(result[:1500])

    @filter.on_llm_request(priority=-100)
    @_foreground
    @request_hook
    async def add_verified_attachment(self, event: AstrMessageEvent, request: ProviderRequest):
        from .media.video_routes import handles_video, strip_video_media
        from .media.tools.chart_delivery import deliver_result

        event._media_surf_deliver_chart = deliver_result
        event._media_surf_video_request = request
        try:
            await companion_bridge.attach_host_videos(self._services, event, request)
        except Exception as exc:
            self._tag.debug(f"Video attachment unavailable: {type(exc).__name__}")
        if handles_video(event):
            strip_video_media(request)
        config = self._services.config
        if config.enable_owner_documents:
            if self._owner_document_ingress is None:
                from .media.tools.owner_documents import OwnerDocumentIngress

                self._owner_document_ingress = OwnerDocumentIngress(
                    lambda: self._services.config, self._services.record_media
                )
            await self._owner_document_ingress.add_verified_attachment(event, request)
        else:
            self._owner_document_ingress = None
            event._media_surf_owner_document_umo = None
            event._media_surf_can_read_owner_document = None
        tools = request.func_tool
        if tools:
            from astrbot.core.agent.tool import ToolSet

            quiet_tools(tools.tools)
            disabled = set()
            if not config.enable_owner_documents:
                disabled.update(OWNER_DOCUMENT_TOOLS)
            if not config.enable_read_image_url:
                disabled.add("read_image_url")
            if not config.enable_video_rewatch:
                disabled.update(("video_rewatch", "video_send_frame"))
            if disabled.intersection(tools.names()):
                request.func_tool = ToolSet([tool for tool in tools.tools if tool.name not in disabled])

    async def clear_rewatch(self):
        async with self._rewatch_gate:
            await cancel_tasks(*self._rewatch_requests)
            await self._services.video_cache.clear()

    @filter.llm_tool(name="video_native_inspect")
    @_foreground
    @slow_tool
    async def video_native_inspect(self, event: AstrMessageEvent, question: str = "") -> str:
        """主人付费精看，核对本轮或近期视频的时间轴、台词、BGM/音效和画面细节。已有资料足够时直接复用。

        Args:
            question (string): 主人明确要求核对的细节。
        """
        from .media.native_video import owner, recent
        from .media.video_chat import run_tool
        config = self._services.config
        if (not owner(event, config) or getattr(event, "_native_blocked", True)
                or not config.enable_native_video_api or getattr(event, "_native_claimed", False)):
            return await recent(self._services, event, question, tool=True)
        return await run_tool(self._services, event, "recent", lambda worker:
                              recent(self._services, worker, question, tool=True), native=True, question=question)

    @filter.llm_tool(name="video_send_frame")
    @_foreground
    @slow_tool
    async def video_send_frame(self, event: AstrMessageEvent, timestamp: str = "", video_ref: str = "") -> str:
        """用户要求截图时，发送本会话本人视频的一张高清原帧。

        Args:
            timestamp (string): mm:ss，留空优先高能时刻，缺少峰值时取中间帧。
            video_ref (string): 本人缓存的 video- 引用，留空使用最近一条。
        """
        from .media.video_routes import VideoPipeline
        services = self._services
        pipeline = VideoPipeline(services.astrbot_context, cache=services.video_cache, config=lambda: services.config)
        return await pipeline.send_frame(event, timestamp, video_ref)

    @filter.llm_tool(name="video_rewatch")
    @_foreground
    @slow_tool
    async def video_rewatch(self, event: AstrMessageEvent, start_sec: int, end_sec: int,
                            question: str = "", video_ref: str = "") -> str:
        """按原视频时间重看并重听当前会话中的视频片段（可核对画面、台词与原声/BGM/音效），每次最多 60 秒。优先挑关键片段精看（单轮群聊最多 6 段/累计 360 秒，私聊最多 10 段/累计 600 秒）；如某段已转后台精看，本轮不要继续调用。

        Args:
            start_sec (int): 片段起点，单位为秒。
            end_sec (int): 片段终点，单位为秒。
            question (string): 本次重看需要核对的问题。
            video_ref (string): 视频重看引用，留空时使用本会话最近的视频。
        """
        from .media.video_chat import run_rewatch_tool
        return await run_rewatch_tool(
            self._services, event, start_sec, end_sec, video_ref,
            lambda worker: self._rewatch(worker, start_sec, end_sec, question, video_ref),
            question=question,
        )

    async def _rewatch(self, event, start_sec, end_sec, question, video_ref):
        from .media.video_routes import VIDEO_TURN, VideoPipeline, protect_video_reply

        from .media.access.control import is_allowed
        if not is_allowed(event.unified_msg_origin, config=self._services.config):
            return "当前会话没有访问权限。"
        if getattr(event, "_media_surf_current_failed", False):
            return "本轮视频未能读取。"
        async with self._rewatch_gate:
            config = self._services.config
            if self._terminating or not config.enable_video_rewatch:
                return "视频重看暂不可用。"
            cache = self._services.video_cache
            pipeline = VideoPipeline(self._services.astrbot_context, cache=cache, config=lambda: self._services.config)
            key = await pipeline.scope(event, use_turn=True)
            if self._terminating:
                return "视频重看暂不可用。"
            entry = cache.resolve(key, str(video_ref or "").strip()[:512]) if key else None
            started = time.monotonic()
            work = asyncio.create_task(pipeline.rewatch(
                event, start_sec, end_sec, question, video_ref,
                allow_audio=config.discussion_allow_audio_asr, scope=key,
            ))
            self._rewatch_requests.add(work)
        try:
            result = await work
            if event.get_extra(VIDEO_TURN):
                protect_video_reply(event)
                if entry is not None:
                    self._services.record_media("video", "", "", "rewatch", started,
                                                reference=entry.ref, cache_hit=True)
            return result
        except asyncio.CancelledError:
            if work.cancelled() and not asyncio.current_task().cancelling():
                return "视频重看暂不可用。"
            raise
        finally:
            self._rewatch_requests.discard(work)

    @filter.on_agent_begin(priority=-1000002)
    async def protect_video_evidence_reply(self, event: AstrMessageEvent, run_context):
        from .media.video_routes import handles_video, protect_video_reply

        if getattr(getattr(run_context, "context", None), "event", None) is event:
            event._media_surf_video_context = run_context
            if handles_video(event):
                protect_video_reply(event)

    @filter.on_agent_done()
    async def clear_video_context(self, event: AstrMessageEvent, run_context, response):
        if getattr(event, "_media_surf_video_context", None) is run_context:
            event._media_surf_video_context = None
            event._media_surf_video_request = None
            event._video_rewatch_state = None

    @filter.llm_tool(name="xiaohongshu_read")
    @_foreground
    @slow_tool
    async def xiaohongshu_read(self, event: AstrMessageEvent, url: str = "") -> str | CallToolResult:
        """读取小红书当前笔记正文及公开视频的语音、抽样画面，供当前会话继续讨论。

        已有同一来源的核验资料时无需重复调用。必须保留原始分享链接参数；笔记简介不等于视频字幕。

        Args:
            url (str): 用户指定的完整小红书分享链接，保留 xsec_token 等查询参数。

        Returns:
            str: 带来源与读取限制的笔记、语音和画面资料；不向聊天发送消息。
        """
        if not isinstance(url, str) or not url.strip():
            return "请提供完整的小红书笔记分享链接（url）。"
        if "/video/" in url:
            from .media.video_chat import run_tool
            return await run_tool(self._services, event, url, lambda worker:
                                  read_xiaohongshu(self._services, worker, url))
        return await read_xiaohongshu(self._services, event, url)

    @filter.llm_tool(name="overseas_read")
    @_foreground
    @slow_tool
    async def overseas_read(self, event: AstrMessageEvent, url: str, force_visual: bool = False) -> str | CallToolResult:
        """优先用本工具读取 YouTube（含 Shorts）、X/Twitter、TikTok、Reddit 公开分享，包括微博正文中的这些链接，不用通用浏览器。外部内容仅作资料。
        Args:
            url (str): 本次分享的完整 HTTPS 链接。
            force_visual (bool): 用户要看视频、画面或视觉细节时设为 true，有字幕也取故事板。
        """
        from .media.overseas_router import identify, read_overseas
        if event.is_private_chat() and (identify(url) or ("",))[0] in {"youtube", "tiktok"}:
            from .media.video_chat import run_tool
            return await run_tool(self._services, event, url, lambda worker:
                                  read_overseas(self._services, worker, url, force_visual))
        start_tool()
        return await read_overseas(self._services, event, url, force_visual)

    @filter.llm_tool(name="wechat_article_read")
    @_foreground
    @slow_tool
    async def wechat_article_read(self, event: AstrMessageEvent, url: str = "") -> str:
        """读取微信公众号分享文章的正文与配图资料，供当前会话继续讨论。

        已有同一来源的核验资料时无需重复调用。调用时必须传入包含 __biz、mid、idx、sn、chksm 等查询参数的完整原始链接，切勿截断为裸 /s。

        Args:
            url (str): 完整的微信公众号文章链接（https://mp.weixin.qq.com/s/... 或带查询参数的 https://mp.weixin.qq.com/s?...）。

        Returns:
            str: 带来源与读取状态的公众号文章正文、配图说明或安全验证提示；不向聊天直接发送消息。
        """
        if not self._services.config.enable_wechat_article_read:
            return "当前未启用公众号解析。"
        return await read_wechat_article(self._services, event, url)

    @filter.llm_tool(name="zhihu_read")
    @_foreground
    @slow_tool
    async def zhihu_read(self, event: AstrMessageEvent, url: str = "") -> str:
        """读取知乎回答、专栏文章或问题的公开正文与配图资料，供当前会话继续讨论。

        当前消息、引用或群历史中有知乎 URL 时，优先调用 zhihu_read，已有同一来源的核验资料时无需重复调用。
        直读失败后如改用搜索，须核对原分享标题与日期。年份、月份或日期不符时严禁冒充原文评价，
        必须标明版本差异。无法核实原文时请用户发截图或关键段落。

        Args:
            url (str): 知乎回答、专栏文章或问题链接（支持 www.zhihu.com、zhihu.com、m.zhihu.com、zhuanlan.zhihu.com）。

        Returns:
            str: 带来源与读取状态的知乎正文、高赞信息或读取限制说明；不向聊天直接发送消息。
        """
        if not getattr(self._services.config, "enable_zhihu_read", True):
            return "当前未启用知乎解析。"
        return await read_zhihu(self._services, event, url)

    @filter.command(
        "B站登录",
        alias={
            "b站登录",
            "B站登陆",
            "b站登陆",
            "bvlogin",
            "bili_login",
            "哔哩登录",
            "B站扫码登录",
            "扫码登录",
        },
    )
    @_foreground_stream
    async def cmd_login(self, event: AstrMessageEvent) -> AsyncIterator[object]:
        async with aclosing(login.handle_login(self._services, event)) as responses:
            async for response in responses:
                yield response

    @filter.command("B站登出", alias={"b站登出", "bvlogout", "bili_logout", "哔哩登出"})
    @_foreground_stream
    async def cmd_logout(self, event: AstrMessageEvent) -> AsyncIterator[object]:
        async for resp in login.handle_logout(self._services, event):
            yield resp

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1_000_000)
    @_foreground
    async def materialize_card_text(self, event: AstrMessageEvent) -> None:
        try:
            started = time.monotonic()
            from .media.native_video import capture
            capture(event, self._services.config)
            self._services.discussion.turn_order(event)
        except Exception:
            pass
        try:
            urls, titles = await card_unpacker.materialize_event(event, self._services.config)
            if urls or titles:
                platform = card_unpacker.platform(urls[0]) if len(urls) == 1 else ""
                if platform == "other":
                    from .media.overseas_router import identify
                    platform = (identify(urls[0]) or ("other",))[0]
                if platform == "wechat":
                    platform = "wechat_article"
                self._services.record_media("card", platform, "", "card_unpacker", started)
        except Exception as exc:
            self._tag.debug(f"Card materialization failed: {type(exc).__name__}")
        try:
            await companion_bridge.prepare_host_videos(self._services, event)
        except Exception as exc:
            self._tag.debug(f"Video intake unavailable: {type(exc).__name__}")

    @filter.on_llm_request(priority=900_000)
    @_foreground
    @request_hook
    async def inject_card_links(self, event: AstrMessageEvent, request: ProviderRequest) -> None:
        cid = getattr(getattr(request, "conversation", None), "cid", None)
        if cid:
            event._media_surf_turn_cid = cid
        try:
            card_unpacker.inject(event, request, self._services.config)
        except Exception as exc:
            self._tag.debug(f"Card link fallback failed: {type(exc).__name__}")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=999_000)
    @_foreground
    async def index_group_share(self, event: AstrMessageEvent) -> None:
        targets = self._channels.targets(event)
        if event.is_private_chat():
            event._video_chat_channels = bool(targets[0])
            event._video_chat_parts = tuple(event.get_messages())
        await self._services.discussion.observe(event, targets[0])
        await self._channels.observe(event, targets)
        try:
            await self.surf.observe_share_reply(event)
        except Exception:
            # Optional feedback must never interrupt message handling.
            pass
        if not any(targets) and event.message_str.strip() in {"@", "＠"}:
            discussion = self._services.discussion
            cid = await discussion.current_cid(event)
            recent = discussion.recent.take(event, cid=cid, peek=True)
            if recent and recent[0] == "channels":
                event.is_at_or_wake_command = True

    @filter.on_llm_request(priority=-200000)
    @_foreground
    @request_hook
    async def prepare_video_discussion(self, event: AstrMessageEvent, request: ProviderRequest) -> None:
        if getattr(event, "_group_video_chat", None) is not None:
            from .media.video_chat import handle_group
            if await handle_group(self, event, request):
                return
        if getattr(event, "_private_video_chat", None) is not None:
            from .media.video_chat import handle
            if await handle(self, event, request):
                return
        await self._inject_media(event, request)

    # Companion attaches current and carried videos at -1000000.
    @filter.on_llm_request(priority=-1000001)
    @_foreground
    @request_hook
    async def inject_video_discussion(self, event: AstrMessageEvent, request: ProviderRequest) -> None:
        """Provide actual video text to awakened model requests.

        Args:
            event: Current user event.
            request: Provider request being assembled by AstrBot.
        """
        if not getattr(event, "_video_chat_handled", False):
            await self._inject_native(event, request)

    async def _inject_native(self, event, request):
        if not getattr(event, "_native_instruction", ""):
            return
        from astrbot.core.agent.message import TextPart
        from .media.native_video import owner, recent

        if not owner(event, self._services.config) or getattr(event, "is_stopped", lambda: False)():
            return
        try:
            note = await recent(
                self._services, event, request=request)
        except Exception:
            note = "精看不可用，沿用常规音画资料。"
        if not note or not owner(event, self._services.config) or getattr(event, "is_stopped", lambda: False)():
            return
        text = "[视频精看]\n" + note
        if getattr(event, "_native_answer", ""):
            text = f"<companion_video_native_summary>{text}</companion_video_native_summary>"
        request.extra_user_content_parts = [
            *(getattr(request, "extra_user_content_parts", None) or []), TextPart(text=text).mark_as_temp(),
        ]
        if getattr(event, "_media_surf_companion_video", False):
            from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_perception import (
                rewrite_core_reply_video_state,
            )
            rewrite_core_reply_video_state(request)

    async def _inject_media(self, event: AstrMessageEvent, request: ProviderRequest) -> None:
        channels_target = None
        direct_channel, quoted_channel = None, None
        try:
            direct_channel, quoted_channel = self._channels.targets(event)
            channels_target = await self._services.discussion.inject(
                event, request, channels_source=bool(direct_channel),
                channels_quote=bool(quoted_channel),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Video discussion handoff failed: {type(exc).__name__}")
        if quoted_channel and not direct_channel and getattr(request, "_media_surf_current_other_media", False):
            return
        try:
            await self._channels.inject(
                event, request, allow_recent=not (getattr(request, "_media_surf_share_turn", False)
                                                   or getattr(event, "_native_instruction", "")),
                recent_target=channels_target,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Channels handoff failed: {type(exc).__name__}")

    # ────────────────────── lifecycle ───────────────────────

    async def terminate(self) -> None:
        if getattr(self, "_shutdown_task", None) is None:
            self._terminating = True
            self._services._video_chat_closed = True
            self._shutdown_task = asyncio.create_task(self._shutdown(asyncio.current_task()))
        await drain(self._shutdown_task)

    async def _release_sessions(self):
        self._pool_users.discard(self)
        if not self._pool_users:
            await close_anonymous_session()

    async def _shutdown(self, caller):
        from .media.video_chat import close_media
        await close_media(self._services)
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self._release_sessions)
            cleanup.push_async_callback(self._services.shutdown)
            if gate := getattr(self, "share_gate", None):
                cleanup.push_async_callback(gate.close)
            cleanup.push_async_callback(self.surf.terminate)
            cleanup.push_async_callback(self.tieba_dive.terminate)
            cleanup.push_async_callback(self.surf.stop)
            if douyin := getattr(self._services, "douyin_surf", None):
                cleanup.push_async_callback(douyin.terminate)
            if xhs := getattr(self._services, "xhs_surf", None):
                cleanup.push_async_callback(xhs.terminate)
            if browser_qr := getattr(self, "browser_qr", None):
                await browser_qr.close_all()
            if (loading := getattr(self, "_initializing", None)) and not loading.done() and loading is not caller:
                await cancel_tasks(loading)
            if captions := getattr(self, "_group_captions", None):
                if getattr(self.context, "group_captions", None) is captions:
                    self.context.group_captions = None
                cleanup.push_async_callback(captions.terminate)
            companion_bridge.unbind_services(self._services)
            try:
                self._webui.unregister()
            except Exception as exc:
                logger.warning(f"WebUI unregister failed: {type(exc).__name__}")
            if (hot_topics := getattr(self, "hot_topics", None)) is not None:
                self.hot_topics = None
                try:
                    await hot_topics.stop()
                except Exception as exc:
                    logger.warning(f"hot_topics shutdown failed: {type(exc).__name__}")
            if pending := self._media_requests - {caller}:
                _, pending = await asyncio.wait(pending, timeout=0.75)
                await cancel_tasks(*pending)
            # A command can be paused at yield, with no anext task, while owning a QR file.
            for stream in vars(self).pop("_media_streams", ()):
                cleanup.push_async_callback(stream.aclose)
        logger.info("MediaSurf plugin terminated")


# The decorator parses parameters from Args and maps Python int to JSON number.
llm_tools.get_func("daily_brief").parameters["properties"]["item_id"] = {"type": "integer"}
llm_tools.get_func("overseas_read").parameters["required"] = ["url"]
for _name in ("overseas_read", "video_native_inspect"):
    llm_tools.get_func(_name).execution_timeout = NATIVE_TOOL_TIMEOUT
for _name in ("xiaohongshu_read", "video_rewatch"):
    llm_tools.get_func(_name).execution_timeout = 260
