"""Register the Media Surf plugin with AstrBot."""

from __future__ import annotations

import asyncio
import json
import time
import re
import socket
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from functools import wraps
from pathlib import Path
from weakref import WeakSet

import aiohttp
import httpx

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
from .media.core.decision_client import close_decision_clients
from .media.core.logging import get_logger
from .media.core.owner import is_owner_private, owner_sessions, private_target
from .media.core.share_gate import ShareGate
from .media.core.sqlite import readonly
from .media.core.surf_journal import SurfJournal
from .media.core.tasks import cancel_tasks, drain, finish_thread
from .media.public_http import close_anonymous_session
from .media.handlers import login
from .media.hot_topics import BRIEF_EMPTY, HotTopics
from .media.novel_read.service import NovelReadService
from .media.novel_read.sources import NetworkSourceError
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


_MIGRATION_SENTINEL_VERSION = "3.6.0"
_CONFIG_MIGRATE_SENTINEL_FILE = ".config_migrate_sentinel.json"
_CONFIG_MIGRATE_SENTINEL_SCOPE = "config"


def _migration_sentinel_path(config_path: Path) -> Path:
    try:
        if config_path.parent.resolve() == Path(get_astrbot_config_path()).resolve():
            return Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_media_surf" / _CONFIG_MIGRATE_SENTINEL_FILE
    except OSError:
        pass
    return config_path.with_name(f".{config_path.stem}.config_migrate_sentinel.json")


def _migration_sentinel_matches(sentinel: Path, config_path: Path) -> bool:
    try:
        data = json.loads(sentinel.read_text("utf-8-sig"))
        if (
            not isinstance(data, dict)
            or data.get("version") != _MIGRATION_SENTINEL_VERSION
            or data.get("scope") != _CONFIG_MIGRATE_SENTINEL_SCOPE
        ):
            return False
        st = config_path.stat()
        return (
            data.get("config_path") == str(config_path.resolve())
            and data.get("mtime_ns") == st.st_mtime_ns
            and data.get("size") == st.st_size
        )
    except (OSError, ValueError):
        return False


def _write_migration_sentinel(sentinel: Path, config_path: Path) -> None:
    try:
        st = config_path.stat()
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "version": _MIGRATION_SENTINEL_VERSION,
                "scope": _CONFIG_MIGRATE_SENTINEL_SCOPE,
                "config_path": str(config_path.resolve()),
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
            },
            ensure_ascii=False,
        )
        tmp = sentinel.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(sentinel)
    except OSError:
        pass


def _legacy_settings(path):
    # AstrBot 4.30 imports main before pruning keys missing from the new schema.
    # Retain only settings which need moving, never the entire on-disk config.
    path = Path(path)
    if not path.is_file():
        return {}
    sentinel = _migration_sentinel_path(path)
    if _migration_sentinel_matches(sentinel, path):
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
    if not changes:
        _write_migration_sentinel(sentinel, path)
    return changes


_pending_settings_path = (
    Path(get_astrbot_config_path()) / f"{__package__.split('.')[-1]}_config.json"
    if __package__.startswith("data.plugins.") else None
)
_pending_settings = _legacy_settings(_pending_settings_path) if _pending_settings_path is not None else {}


def _plugin_config(config):
    if _pending_settings:
        for group, moved in _pending_settings.items():
            config.setdefault(group, {}).update(moved)
        if callable(save := getattr(config, "save_config", None)):
            save()
            saved_path = getattr(config, "config_path", None) or _pending_settings_path
            if saved_path:
                cfg_file = Path(saved_path)
                if cfg_file.is_file():
                    _write_migration_sentinel(_migration_sentinel_path(cfg_file), cfg_file)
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

        self._group_captions = GroupCaptions(self.context, config or {}, usage_dir=data_dir)
        self._channels = ChannelsTurns(self._services)
        self.surf_journal = SurfJournal(data_dir)
        self._services.surf_journal = self.surf_journal
        share_settings = (config or {}).get("share_gate")
        self.share_gate = ShareGate(context, data_dir, self._share_owner_sessions, share_settings)
        self.share_gate.surf_journal = self.surf_journal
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
        self.novel_read = NovelReadService(self)
        self._services.novel_read = self.novel_read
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
        tieba_cfg = getattr(getattr(self, "tieba_dive", None), "config", None) or {}
        qq = qq or tieba_cfg.get("OWNER_QQ_UMO", "")
        wechat = wechat or tieba_cfg.get("OWNER_WECHAT_UMO", "")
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
                                  ("xhs_surf", getattr(self._services, "xhs_surf", None)),
                                  ("novel_read", getattr(self, "novel_read", None))):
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

    _OWNER_PLACEHOLDER_IDS = frozenset({"", "self", "bot", "bot_self", "unknown", "role", "none", "null"})

    def _private_owner(self, event):
        if event is None:
            return False
        try:
            is_private = event.is_private_chat()
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            return False
        if is_private is not True or group_id:
            return False
        target = private_target(umo)
        if not target or not is_owner_private(
            umo, self._services.config, group_id,
            configured=self._share_owner_sessions(), use_fallback=False,
        ):
            return False
        umo_platform, umo_user = target

        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None:
            if str(getattr(msg_obj, "group_id", "") or "").strip():
                return False
            msg_type = getattr(msg_obj, "type", None)
            if msg_type is not None:
                type_val = str(getattr(msg_type, "value", msg_type) or "").strip()
                if type_val not in {"FriendMessage", "PrivateMessage"}:
                    return False

        get_platform_id = getattr(event, "get_platform_id", None)
        get_sender_id = getattr(event, "get_sender_id", None)
        get_self_id = getattr(event, "get_self_id", None)
        if not (callable(get_platform_id) and callable(get_sender_id) and callable(get_self_id)):
            return False
        try:
            platform_id = str(get_platform_id() or "").strip()
            sender_id = str(get_sender_id() or "").strip()
            self_id = str(get_self_id() or "").strip()
        except Exception:
            return False
        if (not platform_id or platform_id != umo_platform
                or not sender_id or sender_id != umo_user
                or sender_id.casefold() in self._OWNER_PLACEHOLDER_IDS
                or not self_id or self_id.casefold() in self._OWNER_PLACEHOLDER_IDS
                or self_id == sender_id):
            return False

        pmeta = getattr(event, "platform_meta", None)
        if pmeta is not None:
            meta_pid = str(getattr(pmeta, "id", "") or "").strip()
            if not meta_pid or meta_pid != platform_id:
                return False
        if msg_obj is not None:
            sender_obj = getattr(msg_obj, "sender", None)
            if sender_obj is not None:
                obj_uid = str(getattr(sender_obj, "user_id", "") or "").strip()
                if not obj_uid or obj_uid != sender_id:
                    return False
            obj_self = getattr(msg_obj, "self_id", None)
            if obj_self is not None and str(obj_self).strip() != self_id:
                return False
            raw = getattr(msg_obj, "raw_message", None)
            if isinstance(raw, dict):
                if raw.get("group_id"):
                    return False
                if "post_type" in raw and str(raw.get("post_type") or "").strip() != "message":
                    return False
                if "message_type" in raw and str(raw.get("message_type") or "").strip() != "private":
                    return False
                if "sub_type" in raw and str(raw.get("sub_type") or "").strip() not in {"", "friend"}:
                    return False
                if "user_id" in raw and str(raw.get("user_id") or "").strip() != sender_id:
                    return False
                if "self_id" in raw and str(raw.get("self_id") or "").strip() != self_id:
                    return False

        ctx = getattr(self, "context", None)
        if ctx is None:
            return False
        verified_binding = False

        get_inst = getattr(ctx, "get_platform_inst", None)
        if callable(get_inst):
            try:
                adapter = get_inst(platform_id)
            except Exception:
                return False
            if adapter is None:
                return False
            adapter_meta = getattr(adapter, "meta", None)
            if callable(adapter_meta):
                try:
                    am = adapter_meta()
                except Exception:
                    return False
                if str(getattr(am, "id", "") or "").strip() != platform_id:
                    return False
            adapter_bots = set()
            get_client = getattr(adapter, "get_client", None)
            client = None
            if callable(get_client):
                try:
                    client = get_client()
                except Exception:
                    return False
            if client is not None:
                ev_bot = getattr(event, "bot", None)
                if ev_bot is not None and ev_bot is not client:
                    return False
                wsr = getattr(client, "_wsr_api_clients", None)
                if isinstance(wsr, (dict, set, list, tuple)):
                    adapter_bots.update(str(k).strip() for k in wsr if str(k).strip())
                c_self = getattr(client, "self_id", None)
                if c_self is not None and str(c_self).strip():
                    adapter_bots.add(str(c_self).strip())
            for attr in ("self_id", "bot_self_id"):
                val = getattr(adapter, attr, None)
                if val is not None and str(val).strip():
                    adapter_bots.add(str(val).strip())
            aconf = getattr(adapter, "config", None)
            if isinstance(aconf, dict) and str(aconf.get("self_id") or "").strip():
                adapter_bots.add(str(aconf["self_id"]).strip())
            if adapter_bots:
                if self_id not in adapter_bots:
                    return False
                verified_binding = True

        get_stars = getattr(ctx, "get_all_stars", None)
        if callable(get_stars):
            try:
                stars = get_stars() or ()
            except Exception:
                stars = ()
            if not isinstance(stars, (list, tuple, set)):
                stars = ()
            for star in stars:
                if getattr(star, "name", "") != "astrbot_plugin_private_companion" or not getattr(star, "activated", True):
                    continue
                plugin_obj = getattr(star, "star_cls", None)
                api = getattr(plugin_obj, "extension_api", None)
                if getattr(api, "api_version", None) != "companion.product.v1":
                    continue
                controller = getattr(api, "controller", None)
                settings = getattr(controller, "settings", None)
                accounts = getattr(settings, "accounts", None)
                if accounts is not None and (getattr(controller, "_multi_host", False) or len(accounts) > 0):
                    matched = [
                        acc for acc in accounts
                        if str(getattr(acc, "platform_id", "") or "").strip() == platform_id
                        and str(getattr(acc, "self_id", "") or "").strip() == self_id
                        and (not callable(getattr(settings, "private_target", None))
                             or settings.private_target(platform_id, acc.self_id, sender_id) is not None)
                    ]
                    if len(matched) != 1:
                        return False
                    verified_binding = True
                break

        return verified_binding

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

    @filter.llm_tool(name="novel_search")
    @_foreground
    @slow_tool
    async def novel_search(self, event: AstrMessageEvent, keyword: str = "", limit: int = 8) -> str:
        """当主人点名想让你看某本小说、想让你找旧书/近代散文，或发现书架里没有这本书时，请直接主动调用 novel_search 在线搜书、再调用 novel_import 导入书架，不要推托“无法下载”或让主人手动传文件；如果主人只说“你自己去淘本近代散文/老书看”，传 keyword="" 或主题词（如“近代散文”/“汪曾祺”）调 novel_search 即可自动发现精选可导入书目。

        在干净书源（优先本机 reader，不可达时降级纯静态书源与中文维基文库公版库）搜索小说与散文。返回书名、作者、来源、engine 与 book_url，可用于随后调用 novel_import 加入书架。

        Args:
            keyword(string): 书名、作者或主题词（如“近代散文”“汪曾祺”）；留空 "" 自动推荐未读近代散文与经典老书。
            limit(number): 返回条数，默认8条。
        """
        if not self._private_owner(event):
            return "小说书架仅限主人私聊使用。"
        if not getattr(self, "novel_read", None) or not self.novel_read.enabled:
            return "当前未启用小说阅读功能。"
        try:
            return await self.novel_read.tool_search(keyword, limit=limit)
        except (ValueError, TypeError) as exc:
            return f"搜书参数无效：{exc}"
        except (NetworkSourceError, aiohttp.ClientError, httpx.HTTPError, ConnectionError, TimeoutError, socket.gaierror):
            return "网络或维基文库暂不可达，已降级，请稍后再试。"

    @filter.llm_tool(name="novel_import")
    @_foreground
    @slow_tool
    async def novel_import(
        self,
        event: AstrMessageEvent,
        attachment_token: str = "",
        title: str = "",
        author: str = "",
        book_url: str = "",
        source_url: str = "",
        engine: str = "static",
        mode: str = "solo",
        kind: str = "",
    ) -> str:
        """当主人点名想让你看某本小说、想让你找旧书/近代散文，或发现书架里没有这本书时，请先调用 novel_search 搜书，再用本工具主动在线导入书架（传 book_url、source_url、title、author、engine），不要推托“无法下载”或让主人手动传文件。

        支持导入 novel_search 搜到的在线小说/维基文库公版散文，或主人私聊发来的 .txt/.md/.epub 书稿附件（传 attachment_token 或留空取最新附件）。在线导入时会自动预抓并清洗验活第 1 章；若某书源验活失败或为广告烂源会自动回滚，请直接改选 novel_search 返回的下一个候选源重试。

        Args:
            attachment_token(string): 私聊上传书稿后的暂存令牌，留空或填 latest 自动取最新书稿。
            title(string): 可选书名覆盖。
            author(string): 可选作者名。
            book_url(string): 可选，在线搜书得到的书籍详情链接或中文维基文库链接。
            source_url(string): 可选，在线搜书对应的书源地址。
            engine(string): 在线书源引擎，reader、static 或 wikisource。
            mode(string): 阅读模式，solo（自读）或 buddy（与主人共读，严格防剧透）。
            kind(string): 可选分类，novel（长篇）或 short（短篇/散文）。
        """
        if not self._private_owner(event):
            return "小说书架仅限主人私聊使用。"
        if not getattr(self, "novel_read", None) or not self.novel_read.enabled:
            return "当前未启用小说阅读功能。"
        try:
            return await self.novel_read.tool_import(
                attachment_token=attachment_token,
                title=title,
                author=author,
                book_url=book_url,
                source_url=source_url,
                engine=engine,
                mode=mode,
                kind=kind,
            )
        except zipfile.BadZipFile:
            return "导入失败：EPUB 文件损坏或不是有效的压缩包。"
        except ET.ParseError:
            return "导入失败：EPUB 内部目录 XML 格式异常。"
        except ValueError as exc:
            return str(exc)
        except (NetworkSourceError, aiohttp.ClientError, httpx.HTTPError, ConnectionError, TimeoutError, socket.gaierror):
            return "网络或维基文库暂不可达，已降级，请稍后再试或改选其他书源。"
        except OSError:
            return "导入失败：读取书稿文件时发生磁盘错误，请重新发送文件再试。"

    @filter.llm_tool(name="novel_shelf")
    @_foreground
    async def novel_shelf(self, event: AstrMessageEvent, book_query: str = "", status: str = "") -> str:
        """查看我的小说与散文书架、在读进度、印象和小本本笔记（共读模式下严格按主人已读进度截断防剧透）。若书架里没有主人提到的书，不要推托“没有书/不能下载”，请直接主动调用 novel_search 在线搜书并用 novel_import 导入书架；若主人让你现在立刻再读一两章，请调用 novel_read_now。

        Args:
            book_query(string): 可选书名或 book_id，留空列出全部书架。
            status(string): 可选筛选：reading（在读）、shelved（搁置/弃坑）、finished（已读完）。
        """
        if not self._private_owner(event):
            return "小说书架仅限主人私聊使用。"
        if not getattr(self, "novel_read", None) or not self.novel_read.enabled:
            return "当前未启用小说阅读功能。"
        return await self.novel_read.tool_shelf(book_query=book_query, status=status)

    @filter.llm_tool(name="novel_read_now")
    @_foreground
    @slow_tool
    async def novel_read_now(self, event: AstrMessageEvent, book_query: str = "", chapters: int = 1) -> str:
        """当主人让你现在立刻去读一两章书架里的小说/散文时调用本工具立即开读并返回读后感（本插件书架中的长篇小说与散文均在此读取）。

        Args:
            book_query(string): 可选书名或 book_id；留空默认读当前在读的最近一本书。
            chapters(number): 本次立即阅读章节数，默认1章，最多2章。
        """
        if not self._private_owner(event):
            return "小说书架仅限主人私聊使用。"
        if not getattr(self, "novel_read", None) or not self.novel_read.enabled:
            return "当前未启用小说阅读功能。"
        try:
            return await self.novel_read.tool_read_now(book_query=book_query, chapters=chapters)
        except (ValueError, TypeError) as exc:
            return f"即时读章参数无效：{exc}"
        except (NetworkSourceError, aiohttp.ClientError, httpx.HTTPError, ConnectionError, TimeoutError, socket.gaierror):
            return "网络或书源暂不可达，未能读取新章节，请稍后再试。"

    @filter.llm_tool(name="novel_sync_progress")
    @_foreground
    async def novel_sync_progress(self, event: AstrMessageEvent, book_query: str, chapter_idx: int) -> str:
        """同步主人在共读小说中的当前章节进度（1-based 章节号），自动解锁对应进度的笔记讨论并切为共读模式。若书架里还没有这本书，请先主动调用 novel_search 在线搜书并用 novel_import（mode="buddy"）导入后再同步进度。

        Args:
            book_query(string): 书名或 book_id。
            chapter_idx(number): 主人当前已看到的章节号（从 1 开始）。
        """
        if not self._private_owner(event):
            return "小说书架仅限主人私聊使用。"
        if not getattr(self, "novel_read", None) or not self.novel_read.enabled:
            return "当前未启用小说阅读功能。"
        try:
            return await self.novel_read.tool_sync_progress(book_query, int(chapter_idx))
        except (ValueError, TypeError) as exc:
            return f"同步进度失败：{exc}"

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

        event._dsh_deliver_chart = event._media_surf_deliver_chart = deliver_result
        event._media_surf_video_request = request
        try:
            await companion_bridge.attach_host_videos(self._services, event, request)
        except Exception as exc:
            self._tag.debug(f"Video attachment unavailable: {type(exc).__name__}")
        if handles_video(event):
            strip_video_media(request)
        config = self._services.config
        novel_enabled = bool(getattr(self, "novel_read", None) and self.novel_read.enabled)
        if config.enable_owner_documents or novel_enabled:
            if self._owner_document_ingress is None:
                from .media.tools.owner_documents import OwnerDocumentIngress

                self._owner_document_ingress = OwnerDocumentIngress(
                    lambda: self._services.config, self._services.record_media
                )
            await self._owner_document_ingress.add_verified_attachment(
                event, request, allow_novel_inbox=novel_enabled
            )
        else:
            self._owner_document_ingress = None
            event._media_surf_owner_document_umo = None
            event._dsh_can_read_owner_document = event._media_surf_can_read_owner_document = None
        is_owner = self._private_owner(event)
        novel_summary = ""
        if novel_enabled and is_owner:
            try:
                novel_summary = self.novel_read.build_prompt_summary(max_chars=300)
                if novel_summary:
                    from astrbot.core.agent.message import TextPart
                    request.extra_user_content_parts.append(TextPart(text=novel_summary).mark_as_temp())
            except Exception as exc:
                self._tag.debug(f"Novel prompt summary unavailable: {type(exc).__name__}")
        if (is_owner and getattr(self, "surf_journal", None) is not None
                and not any(getattr(p, "text", "").startswith("[近期冲浪余温")
                            for p in request.extra_user_content_parts)):
            try:
                exclude_novels = ()
                exclude_novel_book_ids = ()
                buddy_progress = {}
                buddy_progress_by_id = None
                if novel_enabled and getattr(self.novel_read, "store", None) is not None:
                    if novel_summary:
                        reading_books = self.novel_read.store.list_books(status="reading", limit=4)
                        finished_books = self.novel_read.store.list_books(status="finished", limit=2)
                        shelf_picks = (*reading_books[:3], *finished_books[:1])
                        exclude_novels = tuple(
                            b["title"] for b in shelf_picks
                            if isinstance(b, dict) and b.get("title")
                        )
                        exclude_novel_book_ids = tuple(
                            b["book_id"] for b in shelf_picks
                            if isinstance(b, dict) and b.get("book_id")
                        )
                    try:
                        buddy_books = self.novel_read.store.list_books(mode="buddy", limit=50)
                    except TypeError:
                        buddy_books = ()
                    buddy_progress = {}
                    for b in buddy_books:
                        if isinstance(b, dict) and b.get("title"):
                            bt = b["title"]
                            prog = int(b.get("user_chapter_idx") or 0)
                            buddy_progress[bt] = min(buddy_progress[bt], prog) if bt in buddy_progress else prog
                    buddy_progress_by_id = {}
                    for b in buddy_books:
                        if isinstance(b, dict) and b.get("book_id"):
                            bid = b["book_id"]
                            prog = int(b.get("user_chapter_idx") or 0)
                            buddy_progress_by_id[bid] = min(buddy_progress_by_id[bid], prog) if bid in buddy_progress_by_id else prog
                afterglow = await finish_thread(
                    self.surf_journal.render_afterglow,
                    max_chars=450,
                    exclude_novel_titles=exclude_novels,
                    exclude_novel_book_ids=exclude_novel_book_ids,
                    buddy_progress=buddy_progress,
                    buddy_progress_by_id=buddy_progress_by_id,
                )
                if afterglow:
                    from astrbot.core.agent.message import TextPart
                    request.extra_user_content_parts.append(TextPart(text=afterglow).mark_as_temp())
            except Exception as exc:
                self._tag.debug(f"Surf afterglow unavailable: {type(exc).__name__}")
        tools = request.func_tool
        if tools:
            from astrbot.core.agent.tool import ToolSet

            quiet_tools(tools.tools)
            disabled = set()
            if not config.enable_owner_documents:
                disabled.update(OWNER_DOCUMENT_TOOLS)
            if not novel_enabled:
                disabled.update(("novel_search", "novel_import", "novel_shelf", "novel_read_now", "novel_sync_progress"))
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
        task = getattr(self, "_shutdown_task", None)
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            self._terminating = True
            self._services._video_chat_closed = True
            self._shutdown_task = asyncio.create_task(self._shutdown(asyncio.current_task()))
        await drain(self._shutdown_task)

    async def _release_sessions(self):
        self._pool_users.discard(self)
        if not self._pool_users:
            try:
                await close_anonymous_session()
            finally:
                await close_decision_clients()

    async def _shutdown(self, caller):
        async def _stop_hot_topics(target):
            try:
                if getattr(self, "hot_topics", None) is target:
                    self.hot_topics = None
                await target.stop()
            except Exception as exc:
                logger.warning(f"hot_topics shutdown failed: {type(exc).__name__}")

        async def _close_browser_qr(target):
            try:
                await target.close_all()
            except Exception as exc:
                logger.warning(f"browser_qr shutdown failed: {type(exc).__name__}")

        async def _close_webui(target):
            try:
                if callable(close_fn := getattr(target, "close", None)):
                    await close_fn()
                else:
                    target.unregister()
            except Exception as exc:
                logger.warning(f"WebUI shutdown failed: {type(exc).__name__}")

        if (webui_early := getattr(self, "_webui", None)) is not None:
            try:
                webui_early.unregister()
            except Exception as exc:
                logger.warning(f"WebUI unregister failed: {type(exc).__name__}")

        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self._release_sessions)
            cleanup.push_async_callback(self._services.shutdown)
            if gate := getattr(self, "share_gate", None):
                cleanup.push_async_callback(gate.close)
            if journal := getattr(self, "surf_journal", None):
                cleanup.push_async_callback(journal.aclose)
            if surf := getattr(self, "surf", None):
                cleanup.push_async_callback(surf.terminate)
            if tieba := getattr(self, "tieba_dive", None):
                cleanup.push_async_callback(tieba.terminate)
            if surf is not None:
                cleanup.push_async_callback(surf.stop)
            if douyin := getattr(self._services, "douyin_surf", None):
                cleanup.push_async_callback(douyin.terminate)
            if xhs := getattr(self._services, "xhs_surf", None):
                cleanup.push_async_callback(xhs.terminate)
            if novel := getattr(self, "novel_read", None):
                cleanup.push_async_callback(novel.terminate)
            if captions := getattr(self, "_group_captions", None):
                ctx = getattr(self, "context", None)
                if ctx is not None and getattr(ctx, "group_captions", None) is captions:
                    ctx.group_captions = None
                cleanup.push_async_callback(captions.terminate)
            if (hot_topics := getattr(self, "hot_topics", None)) is not None:
                cleanup.push_async_callback(_stop_hot_topics, hot_topics)
            if webui := getattr(self, "_webui", None):
                cleanup.push_async_callback(_close_webui, webui)
            cleanup.callback(companion_bridge.unbind_services, self._services)
            if browser_qr := getattr(self, "browser_qr", None):
                cleanup.push_async_callback(_close_browser_qr, browser_qr)
            # A command can be paused at yield, with no anext task, while owning a QR file.
            for stream in vars(self).pop("_media_streams", ()):
                cleanup.push_async_callback(stream.aclose)

            cancelled = None
            try:
                from .media.video_chat import close_media
                await close_media(self._services)
            except asyncio.CancelledError as exc:
                cancelled = exc
                logger.warning("Video chat close cancelled during shutdown")
            except Exception as exc:
                logger.warning(f"Video chat close failed: {type(exc).__name__}")
            if (loading := getattr(self, "_initializing", None)) and not loading.done() and loading is not caller:
                try:
                    await cancel_tasks(loading)
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                except Exception as exc:
                    logger.warning(f"Init task cancel failed: {type(exc).__name__}")
            if pending := set(getattr(self, "_media_requests", ())) - {caller}:
                try:
                    _, pending = await asyncio.wait(pending, timeout=0.75)
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                except Exception as exc:
                    logger.warning(f"Media requests wait failed: {type(exc).__name__}")
                if pending:
                    try:
                        await cancel_tasks(*pending)
                    except asyncio.CancelledError as exc:
                        cancelled = cancelled or exc
                    except Exception as exc:
                        logger.warning(f"Media requests cancel failed: {type(exc).__name__}")
            if rewatch := set(getattr(self, "_rewatch_requests", ())) - {caller}:
                try:
                    await cancel_tasks(*rewatch)
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                except Exception as exc:
                    logger.warning(f"Rewatch requests cancel failed: {type(exc).__name__}")
            if cancelled is not None:
                raise cancelled
        logger.info("MediaSurf plugin terminated")


# The decorator parses parameters from Args and maps Python int to JSON number.
llm_tools.get_func("daily_brief").parameters["properties"]["item_id"] = {"type": "integer"}
llm_tools.get_func("novel_search").parameters["properties"]["limit"] = {"type": "integer"}
llm_tools.get_func("novel_read_now").parameters["properties"]["chapters"] = {"type": "integer"}
llm_tools.get_func("novel_sync_progress").parameters["properties"]["chapter_idx"] = {"type": "integer"}
llm_tools.get_func("novel_read_now").execution_timeout = 180
llm_tools.get_func("overseas_read").parameters["required"] = ["url"]
for _name in ("overseas_read", "video_native_inspect"):
    llm_tools.get_func(_name).execution_timeout = NATIVE_TOOL_TIMEOUT
for _name in ("xiaohongshu_read", "video_rewatch"):
    llm_tools.get_func(_name).execution_timeout = 260
