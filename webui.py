"""AstrBot authenticated endpoints for media and the Bilibili workbench."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import hmac
import inspect
import json
import math
import re
import secrets
import shutil
import sqlite3
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, timedelta
from functools import wraps
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import aiohttp
from astrbot.core.provider.register import llm_tools
from astrbot.api.web import (
    error_response,
    json_response,
    request,
)

from .media import activity, daily_brief_web, xhs_surf
from .media.novel_read import service as novel_read_svc
from .media.novel_read.sources import NetworkSourceError
from .media.activity import MediaActivity, PLATFORMS
from .media.core import share_gate
from .media.media_io import find_ffmpeg
from .media.public_http import public_target
from .media.auth.qrlogin import LoginStatus
from .media.browser_qr import desktop_available
from .media.core.config import (DOUYIN_BOUNDS, LEGACY_SWITCHES, MEDIA_BOUNDS, PLATFORMS as PLATFORM_LABELS, PluginConfig, _coerce_int,
                                _flatten_groups, persona_name, platform_enabled, platform_key, resolve_visual_provider)
from .media.core.llm_client import CODEX_PORT, OPENCLAW_PORT, is_codex_gateway, is_openclaw_gateway
from .media.bili_surf.inbox import _safe_incoming
from .media.bili_surf.settings import CLOCKS, CHOICES, DEFAULTS, LIMITS, manual_times, normalize_settings, schedule_times
from .media.bili_surf.store import EVIDENCE_CN
from .media.core.surf_clock import build_clock
from .media.core.tasks import finish_thread
from .media.parsing.message_router import bili_target, split_bili_reference
from .media.tieba_dive.store import safe_text

if TYPE_CHECKING:
    from .main import MediaSurfPlugin


PLUGIN = "astrbot_plugin_media_surf"
CODEX_LANE_ORDER: tuple[str, ...] = ("astra63_chat", "astra63_fast", "astra63", "astra63_surf")
PLATFORM_SWITCHES: tuple[tuple[str, str], ...] = (
    ("enable_bilibili_read", "B 站"),
    ("enable_douyin_read", "抖音"),
    ("enable_xiaohongshu_read", "小红书"),
    ("enable_channels_read", "视频号"),
    ("enable_wechat_article_read", "公众号"),
    ("enable_zhihu_read", "知乎"),
    ("enable_native_video_read", "原生视频"),
)

_DEFAULTS = PluginConfig()
MEDIA_BOOL_DEFAULTS = dict.fromkeys((
    "auto_read_video_links", *(key for key, _ in PLATFORM_SWITCHES),
    "enable_video_visual_understanding", "discussion_allow_audio_asr", "enable_card_unpacker",
    "enable_forward_video", "enable_video_rewatch", "enable_read_image_url",
), True) | {"enable_bcut": False, "enable_owner_documents": False}
MEDIA_INT_LIMITS = {key: (*bounds, getattr(_DEFAULTS, key)) for key, bounds in MEDIA_BOUNDS.items()}
MEDIA_STR_DEFAULTS = dict.fromkeys(("video_visual_provider_id", "vision_provider_id", "video_stt_provider_id"), "")

MEDIA_GROUPS: dict[str, str] = {
    "video_visual_provider_id": "general",
    "storyboard_timeout_sec": "general",
    "processing_timeout": "general",
    "video_stt_provider_id": "summary",
    "enable_bcut": "summary",
    "short_video_threshold_sec": "summary",
    "allowed_groups": "access", "access_mode": "access", "group_list": "access",
}

MEDIA_FIELDS = frozenset({
    *MEDIA_BOOL_DEFAULTS,
    *MEDIA_INT_LIMITS,
    *MEDIA_STR_DEFAULTS,
    "allowed_groups", "access_mode", "group_list", "disabled_platforms",
})

WORKBENCH_SECTIONS = {
    "xhs_surf": xhs_surf.DEFAULTS,
    "novel_read": novel_read_svc.DEFAULTS,
    "public_persona": {"mode": "name", "persona_id": "", "custom_prompt": ""},
    "douyin_surf": {"enabled": False, "share_enabled": False, "rounds_per_day": 2, "per_round_limit": 3, "min_gap_minutes": 150},
    "hot_topics": {"enabled": False, "share_enabled": False},
    "share_gate": {"route_mode": "active_recent", "daily_limit": 4, "qq_video_card": True},
}


def _workbench_values(raw):
    return {group: {key: (raw.get(group) or {}).get(key, default) for key, default in defaults.items()}
            for group, defaults in WORKBENCH_SECTIONS.items()}


def _workbench_patch(body):
    changes = {}
    for group in WORKBENCH_SECTIONS.keys() & body.keys():
        items = body[group]
        defaults = WORKBENCH_SECTIONS[group]
        if not isinstance(items, dict) or items.keys() - defaults.keys():
            raise ValueError("未知的工作台设置")
        for key, value in items.items():
            if group == "xhs_surf":
                if not xhs_surf.valid(key, value):
                    raise ValueError("小红书冲浪参数超出范围或格式不正确")
                continue
            if group == "novel_read":
                if not novel_read_svc.valid_setting(key, value):
                    raise ValueError("小说阅读参数超出范围或格式不正确")
                continue
            if type(value) is not type(defaults[key]):
                raise ValueError("工作台配置格式不正确")
            if key == "mode" and value not in {"name", "host", "custom"}:
                raise ValueError("请选择有效的人设模式")
            if key == "persona_id":
                if len(value.strip()) > 64 or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", value):
                    raise ValueError("人设 ID 限 64 字，不能包含换行或控制字符")
                items[key] = value.strip()
            if key == "custom_prompt" and (len(value) > 2000 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", value)):
                raise ValueError("自定义人设限 2000 字，不能包含非法控制字符")
            if key == "route_mode" and value not in {"active_recent", "qq_only"}:
                raise ValueError("请选择有效的私聊投递方式")
            if type(value) is int:
                low, high = (0, 100) if key == "daily_limit" else DOUYIN_BOUNDS.get(key, (1, defaults[key]))
                if not low <= value <= high:
                    raise ValueError(f"请填写 {low} 到 {high} 的整数")
        if items:
            changes[group] = items
    return changes


GROUP_ID_RE = re.compile(r"(?:[0-9]{1,24}(?:@chatroom)?|chatroom_[A-Za-z0-9_-]{1,64}|[A-Za-z0-9_.:-]{3,120})")
PROVIDER_ID_RE = re.compile(r"[A-Za-z0-9_.:/@-]{0,128}")
CLOCK_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")

QR_MESSAGES = {
    "waiting": "请用哔哩哔哩手机客户端扫码确认",
    "scanned": "已扫码，请在手机客户端确认",
    "success": "B 站扫码登录成功",
    "expired": "二维码已过期，请重新扫码",
    "error": "扫码登录失败，请重试",
}

REFRESH_MESSAGES = {
    "current": "当前 B 站凭据有效，暂无需续期",
    "refreshed": "B 站 Cookie 续期成功并已原子落盘确认",
    "refreshed_unconfirmed": "新凭据已落盘生效，旧令牌注销确认待重试",
    "login_required": "缺少有效凭据或 refresh_token，请重新扫码登录",
    "credentials_changed": "检测到凭据刚更新，本次续期已跳过",
    "incomplete_credentials": "续期返回字段不完整，已保留原凭据",
    "save_failed": "新凭据落盘校验失败，已安全中止注销旧令牌",
    "refresh_failed": "续期接口暂不可达，已保留原凭据",
    "worker_closed": "后台冲浪任务正在关闭，请稍后重试",
    "unavailable": "后台冲浪续期模块尚未挂载",
}

def _ok(data: Any, *, no_store: bool = False):
    headers = {"Cache-Control": "no-store"} if no_store else None
    return json_response({"status": "ok", "data": data}, headers=headers)


async def _gateway_up(port: int) -> bool:
    try:
        async with asyncio.timeout(0.15):
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
        return True
    except (OSError, TimeoutError):
        return False


async def _probe(port):
    started = time.monotonic()
    up = await _gateway_up(port)
    return {"up": up, "port": port, "latency_ms": round((time.monotonic() - started) * 1000) if up else None}


def _page(default, maximum=100):
    try:
        limit = max(1, min(maximum, int(_query_param("limit", str(default)))))
    except ValueError:
        limit = default
    try:
        offset = max(0, min(2**63 - 1, int(_query_param("offset", "0"))))
    except ValueError:
        offset = 0
    return limit, offset


def _local_dashboard():
    local = ("127.0.0.1", "::1")
    return request.client_host in local and all(
        address.strip() in local
        for value in request.headers.getlist("x-forwarded-for")
        for address in value.split(",")
    )


def _query_param(name: str, default: str = "") -> str:
    try:
        query = getattr(request, "query", None)
        if query is not None:
            val = query.get(name, None)
            if val is not None:
                return str(val)
        args = getattr(request, "args", None)
        if args is not None:
            val = args.get(name, None)
            if val is not None:
                return str(val)
    except Exception:
        pass
    return default


def _day_start_ts(now: datetime | None = None) -> float:
    current = now or datetime.now()
    return current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _format_ts(ts: Any, fmt="%m-%d %H:%M") -> str:
    try:
        value = float(ts)
        return datetime.fromtimestamp(value).strftime(fmt) if value > 0 else ""
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _format_clock(ts: Any) -> str:
    return _format_ts(ts, "%H:%M")


def _mask_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean:
        return ""
    if len(clean) == 1:
        return clean + "***"
    if len(clean) == 2:
        return clean[0] + "*"
    return clean[0] + "***" + clean[-1]


def _extract_video_ref(raw: str) -> tuple[str, str]:
    reference = bili_target(raw)
    if not reference:
        return "", ""
    if parsed := split_bili_reference(reference):
        return (reference, parsed[0]) if parsed[0].startswith("BV") else ("", "")
    return reference, ""


def _managed(owner, handler, foreground):
    """AstrBot authenticates extension routes and binds the verified dashboard identity."""
    @wraps(handler)
    async def handle():
        if not owner._active:
            return error_response("插件正在重载", status_code=503)
        try:
            username = getattr(request, "username", None)
            scope = getattr(request, "plugin_name", None)
        except RuntimeError:
            username = scope = None
        if not isinstance(username, str) or not username.strip():
            return error_response("请从 AstrBot 管理页登录", status_code=401)
        if scope and scope != PLUGIN:
            return error_response("工作台权限不足", status_code=403)
        try:
            result = await foreground(handler) if foreground is not None else await handler()
            return result if result is not None else error_response("插件正在重载", status_code=503)
        except TimeoutError:
            return error_response("操作超时，请刷新查看结果", status_code=504)
        except Exception:
            # Library errors may include paths, credentials or entire remote URLs.
            return error_response("服务暂不可用，请刷新后检查状态", status_code=503)
    return handle


_MISSING = object()
_PRIVATE = re.compile(r"cookie|token|sessionid|sid_tt|authorization|bearer|api[_ -]?key|"
                      r"secret|password|sessdata|bduss|bili_jct|(?:^|[?&/#])(?:key|auth|sig|signature|pwd|ticket)="
                      r"|(?:^|[^\w])sk-[\w-]{12,}", re.I)
_CREDENTIAL_KEY = re.compile(
    r"(?:^|[._ -])(?:(?:access|refresh|id|s|p)?token|cookie|session(?:[_-]?id)?|sid_tt|auth(?:orization)?|"
    r"bearer|(?:api|access|private)?key|(?:client)?secret|password|passwd|pwd|sessdata|bduss|bili_jct|"
    r"sign|sig|signature|ticket|credential)$", re.I)
_CREDENTIAL_VALUE = re.compile(
    r"(?:^|[^a-z0-9_])(?:sk-[a-z0-9_-]{12,}|eyJ[\w-]+\.[\w-]+\.[\w-]+|bearer[ +]+(?!token\b)[\w.~+/-]+)",
    re.I | re.ASCII)
_SITES = {"bilibili": "B 站", "douyin": "抖音", "tieba": "贴吧", "brief": "热榜简报"}


def _text(value, private=(), limit=240):
    if not isinstance(value, str):
        return ""
    if _PRIVATE.search(value) or re.search(r"(?i)https?://|[a-z]:[\\/]|\\\\", value):
        return "***"
    return safe_text(value, private)[:limit]


def _public_url(value, private=()):
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"""[\s\\<>"'^\x00-\x1f\x7f]""", value):
        return ""
    try:
        target = public_target(value)
        host = target.raw_host.rstrip(".").lower()
        if (target.port != (443 if target.scheme == "https" else 80) or "." not in host
                or host.endswith((".local", ".localhost", ".internal"))):
            return ""
        plain = unquote(unquote(value))
        if _CREDENTIAL_VALUE.search(plain) or any(secret and (secret in value or secret in plain) for secret in private):
            return ""
        for part, fragment in ((target.raw_query_string, False), (target.raw_fragment, True)):
            for field in re.split(r"[?&#;/]" if fragment else r"[?&#;]", unquote(unquote(part))):
                name, separator, _ = field.partition("=")
                if (separator or not fragment) and _CREDENTIAL_KEY.search(name.replace("+", " ").strip()):
                    return ""
        return str(target)
    except (ValueError, TypeError, UnicodeError):
        return ""


def _count(value, default=0, maximum=99999):
    if type(value) in (int, float) and 0 <= value <= maximum:
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}", value):
        return min(int(value), maximum)
    return default


def _items(data, *keys):
    if isinstance(data, Mapping):
        data = next((data[k] for k in keys if k in data), [])
    return data if isinstance(data, (list, tuple)) else []


def _available(data):
    return isinstance(data, (Mapping, list, tuple)) and not (
        isinstance(data, Mapping) and any(data.get(k) is False for k in ("available", "ok", "success")))


def _article(row, private):
    if not isinstance(row, Mapping):
        return None
    title = _text(row.get("title") or row.get("original_title"), private)
    if not title:
        return None
    return {"title": title, "source": _text(row.get("source"), private, 64),
            "category": _text(row.get("category"), private, 40),
            "summary": _text(row.get("summary") or row.get("snippet") or row.get("note") or row.get("description"), private, 600),
            "url": _public_url(row.get("url") or row.get("link"), private)}


def _source(row, private):
    if isinstance(row, (list, tuple)) and len(row) == 2:
        row = {"name": row[0], "url": row[1]}
    if isinstance(row, str):
        parts = row.rsplit(maxsplit=1)
        if len(parts) == 2:
            row = {"name": parts[0], "url": parts[1]}
    if not isinstance(row, Mapping):
        return None
    name = row.get("name") or row.get("label") or row.get("source") or row.get("title")
    name = name.strip() if isinstance(name, str) else ""
    url = _public_url(row.get("url"), private)
    if not url or not name or name != _text(name, private, 64) or "\n" in name or name == "***":
        return None
    return {"name": name, "url": url}


def _health(rows, private):
    if isinstance(rows, Mapping):
        rows = [dict(v, name=k) for k, v in rows.items() if isinstance(v, Mapping)]
    result = []
    for row in _items(rows)[:64]:
        if not isinstance(row, Mapping):
            continue
        name = _text(row.get("name") or row.get("source"), private, 64).removeprefix("rss:")
        status = str(row.get("status") or "").lower()
        code = _count(row.get("status_code") or row.get("http_status") or row.get("http_code") or status)
        cached = code == 304 and status != "error" or row.get("not_modified") is True or status == "not_modified"
        count = _count(row.get("count", row.get("item_count")))
        if cached:
            state = "ok"
        elif row.get("ok") is False or code >= 400 or status in {"error", "failed", "fail", "red", "down"}:
            state = "error"
        elif status in {"warn", "warning", "yellow", "slow", "stale"} or not count:
            state = "warn"
        else:
            state = "ok"
        result.append({"http_status": code if 100 <= code <= 599 else 0,
                       "error": daily_brief_web.health_error(row.get("error"), code) if state == "error" else "",
                       "name": {"douyin": "抖音热榜", "zhihu": "知乎热榜", "weibo": "微博热搜"}.get(name, name),
                       "status": state, "count": count, "not_modified": cached,
                       "latency_ms": _count(row.get("latency_ms", row.get("ms", row.get("elapsed_ms"))), None)})
    return result


class WebUI:
    def __init__(self, plugin: MediaSurfPlugin, *, foreground=None) -> None:
        self.plugin = plugin
        self._id_salt = secrets.token_bytes(32)
        self._save_lock = asyncio.Lock()
        self._save_tasks: set[asyncio.Task] = set()
        self._qr_lock = asyncio.Lock()
        self._qr_key = ""
        self._qr_phase = "waiting"
        self._qr_expires = 0.0
        self._closing = False
        self._active = True
        self.tieba_dive = getattr(plugin, 'tieba_dive', None)
        self.routes = (
            ("overview", "GET", self.overview),
            ("runtime/pulse", "GET", self.runtime_pulse),
            ("douyin/overview", "GET", self.douyin_overview),
            ("douyin/unpause", "POST", self.douyin_unpause),
            ("douyin/qr/start", "POST", self.douyin_qr_start),
            ("douyin/qr/poll", "GET", self.douyin_qr_poll),
            ("douyin/qr/cancel", "POST", self.douyin_qr_cancel),
            ("xhs/qr/start", "POST", self.xhs_qr_start),
            ("xhs/qr/poll", "GET", self.xhs_qr_poll),
            ("xhs/qr/cancel", "POST", self.xhs_qr_cancel),
            ("xhs/login/status", "GET", self.xhs_login_status),
            ("brief/overview", "GET", self.brief_overview),
            ("brief/day", "GET", self.brief_day),
            ("brief/rss/test", "POST", self.brief_rss_test),
            ("brief/rss/save", "POST", self.brief_rss_save),
            ("brief/rss/preset", "POST", self.brief_rss_preset),
            ("share-gate/status", "GET", self.share_gate_status),
            ("favorites", "GET", self.favorites),
            ("favorites/toggle", "POST", self.favorites_toggle),
            ("media/doctor", "GET", self.media_doctor),
            ("media/storage", "GET", self.media_storage),
            ("media/storage/clean", "POST", self.media_storage_clean),
            ("settings", "GET", self.get_config),
            ("config", "GET", self.get_config),
            ("config", "POST", self.save_config),
            ("feeds", "GET", self.feeds),
            ("cache/clear", "POST", self.cache_clear),
            ("cache/delete", "POST", self.cache_delete),
            ("media/diagnostics", "GET", self.media_diagnostics),
            ("bili/qr_start", "POST", self.qr_start),
            ("bili/qr_poll", "GET", self.qr_poll),
            ("bili/refresh_check", "POST", self.refresh_check),
            ("surf/watches", "GET", self.surf_watches),
            ("surf/dynamics", "GET", self.surf_dynamics),
            ("surf/watchlist", "GET", self.surf_watchlist),
            ("surf/watchlist", "POST", self.surf_watchlist_add),
            ("surf/watchlist/delete", "POST", self.surf_watchlist_delete),
            ("surf/verify_pm", "GET", self.surf_verify_pm),
            ("surf/run_round", "POST", self.surf_run_round),
            ("surf/reset_breaker", "POST", self.surf_reset_breaker),
            ("novel/shelf", "GET", self.novel_shelf),
            ("novel/book", "GET", self.novel_book),
            ("novel/upload", "POST", self.novel_upload),
            ("novel/search", "POST", self.novel_search),
            ("novel/add_online", "POST", self.novel_add_online),
            ("novel/update", "POST", self.novel_update),
            ("novel/step", "POST", self.novel_step),
            ("novel/delete", "POST", self.novel_delete),
            ("novel/sources/status", "GET", self.novel_sources_status),
        )
        if self.tieba_dive is not None:
            thread_routes = {"threads", "actions", "feeds", "action/create_thread",
                             "peers", "roam", "bar_rules", "bar_rules/refresh"}
            self.routes += tuple(
                (f"tieba/{endpoint}", method, self._thread_response(handler) if endpoint in thread_routes else handler)
                for endpoint, method, handler in self.tieba_dive.webui.routes)

        managed = []
        for endpoint, method, handler in self.routes:
            secured = _managed(self, handler, foreground)
            # Direct calls on this panel must use the same gate as the host registry.
            if getattr(handler, "__self__", None) is self:
                setattr(self, handler.__name__, secured)
            managed.append((endpoint, method, secured))
        self.routes = tuple(managed)

    @property
    def services(self):
        return self.plugin._services

    @property
    def surf(self):
        return self.plugin.surf

    def register(self) -> None:
        self._closing = False
        self._active = True
        # The optional document ingress is lazy, including after a restart.
        if data_dir := getattr(getattr(self.plugin, "_services", None), "data_dir", None):
            from .media.tools.owner_attachment import INBOX, cleanup_inbox

            cleanup_inbox(Path(data_dir).parent / INBOX, startup=True)
        register = getattr(self.plugin.context, "register_web_api", None)
        if register:
            for endpoint, method, handler in self.routes:
                register(f"/{PLUGIN}/{endpoint}", handler, [method], endpoint)

    def unregister(self) -> None:
        self._closing = True
        self._active = False
        self._qr_key, self._qr_phase = "", "expired"
        apis = getattr(self.plugin.context, "registered_web_apis", None)
        if apis is not None:
            handlers = {handler for _, _, handler in self.routes}
            apis[:] = [entry for entry in apis if entry[1] not in handlers]

    async def close(self) -> None:
        """Stop accepting new config saves and wait for in-flight save tasks to finish."""
        self.unregister()
        while pending := [task for task in tuple(self._save_tasks) if not task.done()]:
            await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)

    aclose = close

    # ───────────────────── security & redaction helpers ─────────────────────

    def _alias(self, namespace: str, raw_value: str) -> str:
        digest = hmac.new(
            self._id_salt,
            f"{namespace}:{raw_value}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:12]
        return f"••••-{digest}"

    def _alias_map(self, namespace: str, items: tuple[str, ...] | list[str]) -> dict[str, str]:
        return {self._alias(namespace, str(item)): str(item) for item in items if str(item).strip()}

    def _mask_thread_ids(self, obj):
        if isinstance(obj, list):
            for row in obj:
                self._mask_thread_ids(row)
        elif isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, (list, dict)):
                    self._mask_thread_ids(value)
                elif key in {"tid", "thread_key", "last_tid", "source_tid", "pid", "spid", "uid", "row_id"}:
                    if key in {"tid", "thread_key", "last_tid", "source_tid"} and re.fullmatch(r"[1-9][0-9]*", str(value)):
                        obj[key] = str(value)
                        continue
                    if re.search(r"\d{6,}", str(value)):
                        group = "tieba_tid" if key.endswith("tid") or key == "thread_key" else key
                        obj[key] = self._alias(group, str(value))

    def _thread_response(self, handler):
        # The same thread appears in the clock, feeds and nested replies.
        @wraps(handler)
        async def masked():
            response = await handler()
            if response.status_code != 200:
                return response
            payload = json.loads(response.body)
            self._mask_thread_ids(payload)
            return json_response(payload, headers={"Cache-Control": "no-store"})
        return masked

    def _mask_scalar(self, namespace: str, raw_value: str) -> str:
        clean = str(raw_value or "").strip()
        if not clean:
            return ""
        prefix = ""
        if ":" in clean:
            parts = clean.split(":")
            if len(parts) >= 2 and parts[0]:
                prefix = f"{parts[0]}:{parts[1]}:"
        return f"{prefix}{self._alias(namespace, clean)}"

    def _secret_values(self) -> tuple[str, ...]:
        values: list[str] = []
        session = getattr(getattr(self.services, "douyin_surf", None), "session", None)
        if isinstance(session, tuple) and session and isinstance(session[0], Mapping):
            values.extend(s for s in session[0].values() if isinstance(s, str) and len(s) >= 4)
        try:
            cookies = self.services.cookies.get() or {}
            for key in ("SESSDATA", "bili_jct", "refresh_token", "DedeUserID", "DedeUserID__ckMd5"):
                val = str(cookies.get(key) or "").strip()
                if len(val) >= 4:
                    values.append(val)
        except Exception:
            pass
        raw = getattr(self.plugin, "_raw_config", {}) or {}
        for section, keys in (("access", ("owner_qq_umo", "owner_wechat_umo", "OWNER_QQ_UMO", "OWNER_WECHAT_UMO")),
                              ("tieba_dive", ("BDUSS", "STOKEN", "OWNER_QQ_UMO", "OWNER_WECHAT_UMO")),
                              ("hot_topics", ("fallback_proxy",)), ("bili_surf", ("owner_umo", "owner_user_id")),
                              ("novel_read", ("novel_read_reader_access_token",))):
            group = raw.get(section) or {}
            for key in keys:
                value = group.get(key)
                if isinstance(value, str) and len(value) >= 4:
                    values.append(value)
        return tuple(dict.fromkeys(values))

    def _scrub_text(self, value: Any) -> str:
        text = str(value or "")
        for secret in self._secret_values():
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text

    def _history_text(self, value):
        owner = (getattr(self.surf, "owner_umo", "") or "",)
        return safe_text(self._scrub_text(value), owner)

    # ───────────────────── provider & config helpers ─────────────────────

    def _list_providers(self) -> dict[str, list[dict[str, str]]]:
        ctx = getattr(self.plugin, "context", None)

        def _extract_item(prov: Any) -> dict[str, str] | None:
            getter = getattr(prov, "get_id", None)
            cfg = getattr(prov, "provider_config", None) or {}
            pid = str((getter() if callable(getter) else cfg.get("id")) or "").strip()
            if not pid:
                meta_fn = getattr(prov, "meta", None)
                meta = meta_fn() if callable(meta_fn) else None
                pid = str(getattr(meta, "id", "") or "").strip()
            if not pid:
                return None
            model_fn = getattr(prov, "get_model", None)
            model = str((model_fn() if callable(model_fn) else cfg.get("model")) or "").strip()
            ptype = str(cfg.get("type") or "").strip()
            label = f"{pid} ({model})" if model and model != pid else pid
            return {"id": pid, "model": model, "type": ptype, "label": label}

        def providers(name):
            get_all = getattr(ctx, name, None)
            items = {}
            if callable(get_all):
                for provider in get_all() or ():
                    if item := _extract_item(provider):
                        items.setdefault(item["id"], item)
            return list(items.values())

        return {"chat": providers("get_all_providers"), "stt": providers("get_all_stt_providers")}

    async def _gateway_status(self, *, openclaw=False):
        context = getattr(self.plugin, "context", None)
        providers = getattr(context, "get_all_providers", None)
        match = is_openclaw_gateway if openclaw else is_codex_gateway
        if not callable(providers) or not any(match(p) for p in (providers() or ())):
            return None
        return await _probe(OPENCLAW_PORT if openclaw else CODEX_PORT)

    def _raw_flat(self) -> dict[str, Any]:
        raw = getattr(self.plugin, "_raw_config", None)
        return _flatten_groups(raw) if isinstance(raw, Mapping) else {}

    def _media_values(self) -> dict[str, Any]:
        cfg = self.services.config
        flat = self._raw_flat()
        values: dict[str, Any] = {}
        for key, default in MEDIA_BOOL_DEFAULTS.items():
            raw_val = getattr(cfg, key, flat.get(key, default))
            values[key] = bool(raw_val)
        for key, (lo, hi, default) in MEDIA_INT_LIMITS.items():
            raw_val = getattr(cfg, key, flat.get(key, default))
            values[key] = _coerce_int(raw_val, default, lo, hi)
        for key, default in MEDIA_STR_DEFAULTS.items():
            raw_val = getattr(cfg, key, flat.get(key, default))
            values[key] = str(raw_val or "").strip()
        raw_groups = getattr(cfg, "allowed_groups", None)
        if raw_groups is None:
            raw_groups = flat.get("allowed_groups") or ()
        if isinstance(raw_groups, str):
            raw_groups = tuple(p.strip() for p in re.split(r"[,，\n]+", raw_groups) if p.strip())
        values["allowed_groups"] = tuple(str(x).strip() for x in (raw_groups or ()) if str(x).strip())
        values["group_list"] = tuple(getattr(cfg, "group_list", ()))
        values["access_mode"] = getattr(cfg, "access_mode", "blacklist")
        values["disabled_platforms"] = list(dict.fromkeys([
            *getattr(cfg, "disabled_platforms", ()),
            *(site for site, switch in LEGACY_SWITCHES.items() if not values[switch]),
        ]))
        return values

    def _surf_values(self) -> dict[str, Any]:
        return self.surf.settings

    def _owner_umo_presets(self) -> tuple[list[dict[str, str]], dict[str, str]]:
        cfg = self.services.config
        flat = self._raw_flat()
        presets: list[dict[str, str]] = []
        lookup: dict[str, str] = {}
        for attr, label in (("owner_qq_umo", "QQ 私聊（已配置）"), ("owner_wechat_umo", "微信私聊（已配置）")):
            raw_val = str(getattr(cfg, attr, flat.get(attr, "")) or "").strip()
            if raw_val:
                token = self._mask_scalar("owner_umo", raw_val)
                presets.append({"label": label, "token": token})
                lookup[token] = raw_val
        return presets, lookup

    def _persona_ids(self):
        try:
            ids = (p.get("persona_id") if isinstance(p, Mapping) else p.persona_id
                   for p in self.plugin.context.persona_manager.personas)
            return [pid for pid in ids if isinstance(pid, str) and pid and pid != "default"]
        except Exception:
            return []

    def _redacted_config_payload(self) -> dict[str, Any]:
        media = self._media_values()
        surf = self._surf_values()
        media_out = dict(media)
        media_out["allowed_groups"] = list(self._alias_map("allowed_groups", media["allowed_groups"]))

        media_out["group_list"] = list(self._alias_map("group_list", media["group_list"]))
        surf_out = dict(surf)
        surf_out["chat_groups"] = list(self._alias_map("chat_groups", surf["chat_groups"]))
        for key in ("special_follow_uids", "blocked_uids"):
            surf_out[key] = list(self._alias_map(key, surf[key]))
        surf_out["favorite_folder_id"] = self._mask_scalar("favorite_folder_id", surf["favorite_folder_id"])
        surf_out["owner_umo"] = self._mask_scalar("owner_umo", surf["owner_umo"])
        surf_out["owner_user_id"] = self._mask_scalar("owner_user_id", surf["owner_user_id"])
        surf_out["owner_umo_configured"] = bool(surf["owner_umo"])
        surf_out["owner_user_id_configured"] = bool(surf["owner_user_id"])
        presets, _ = self._owner_umo_presets()

        workbench = _workbench_values(getattr(self.plugin, "_raw_config", {}) or {})
        if isinstance(workbench.get("novel_read"), dict) and workbench["novel_read"].get("novel_read_reader_access_token"):
            workbench["novel_read"] = {
                **workbench["novel_read"],
                "novel_read_reader_access_token": "",
            }
        return {
            **workbench,
            "media": media_out,
            "surf": surf_out,
            "providers": self._list_providers(),
            "personas": self._persona_ids(),
            "owner_umo_presets": presets,
        }

    # ───────────────────── AstrBot PluginPageService helper ─────────────────────

    # ───────────────────── Bilibili profile & surf readers ─────────────────────

    async def _bili_profile(self, *, force=False) -> dict[str, Any]:
        has_refresh = bool(self.services.cookies.get().get("refresh_token"))
        try:
            async with asyncio.timeout(0.6):
                profile = await self.surf.profile(force=force)
        except TimeoutError:
            profile = {"logged_in": self.services.is_logged_in(), "name": ""}
        logged_in = bool(profile.get("logged_in"))
        return {"logged_in": logged_in,
                "uname_masked": (_mask_name(profile.get("name") or "") or "已登录") if logged_in else "",
                "has_refresh_token": has_refresh}

    def _build_schedule_summary(self, surf_cfg: dict[str, Any], companion=None) -> dict[str, Any]:
        now = datetime.now().astimezone()
        jobs = self.surf.db.jobs("round", limit=30, since=_day_start_ts(now))
        rounds = [{
            "key": job["key"], "time": _format_clock(job["due_at"]), "due_at": job["due_at"],
            "status": job["status"], "result": self._scrub_text(job["result"]),
        } for job in sorted(jobs, key=lambda item: item["due_at"])]
        linked = surf_cfg["schedule_mode"] == "companion" and (companion or {}).get("available")
        if not rounds and surf_cfg["enabled"] and not linked:
            for idx, dt in enumerate(schedule_times(now, surf_cfg)):
                status = "pending" if dt >= now else "elapsed"
                rounds.append({
                    "key": f"preview:{idx}",
                    "time": dt.strftime("%H:%M"),
                    "due_at": dt.timestamp(),
                    "status": status,
                    "result": "",
                })
        next_round = next((r["time"] for r in rounds if r["status"] == "pending"), "")
        return {
            "mode": surf_cfg["schedule_mode"],
            "rounds": rounds,
            "next_round_time": next_round,
            "sleep_start": surf_cfg["sleep_start"],
            "sleep_end": surf_cfg["sleep_end"],
            "companion_quiet": surf_cfg["companion_quiet"],
            "rounds_per_day": surf_cfg["rounds_per_day"],
            "min_gap_minutes": surf_cfg["min_gap_minutes"],
        }

    def _build_funnel_summary(self, surf_cfg: dict[str, Any], counters: Mapping[str, Any] | None = None) -> dict[str, Any]:
        counts = self.surf.db.evidence_counts(_day_start_ts())
        l1 = counts.get("audio_only", 0)
        l2_va = counts.get("visual+audio", 0)
        l2_vo = counts.get("visual_only", 0)
        metadata = counts.get("metadata_only", 0)
        if counters and (l1 + l2_va + l2_vo) == 0:
            l1 = int(counters.get("l1") or 0)
            l2_va = int(counters.get("l2") or 0)
        return {
            "strategy": surf_cfg["strategy"],
            "frame_limit": surf_cfg["frame_limit"],
            "l1_subtitle_only": l1,
            "l2_visual_audio": l2_va,
            "l2_visual_only": l2_vo,
            "metadata_only": metadata,
            "total_today": l1 + l2_va + l2_vo + metadata,
        }

    async def _surf_overview(self, surf_cfg: dict[str, Any]) -> dict[str, Any]:
        dash = await self.surf.dashboard()
        return await finish_thread(self._format_surf_overview, surf_cfg, dash)

    def _format_surf_overview(self, surf_cfg, dash):
        cooldown = float(dash["cooldown_until"])
        companion = dash["companion_state"]
        counters = dash["counters"]
        now_ts, day_start = time.time(), _day_start_ts()
        store = self.surf.db
        return {
            "available": True,
            "enabled": bool(surf_cfg["enabled"]),
            "running": dash["running"],
            "queued": dash["queued"],
            "today_watched": counters["watched"],
            "daily_watch_limit": counters["watch_limit"],
            **{f"today_{kind}s": store.action_count(kind, day_start) for kind in ("like", "comment", "share")},
            "breaker": {"active": cooldown > now_ts, "until": cooldown,
                        "until_str": _format_clock(cooldown) if cooldown > now_ts else "",
                        "reason": "触发 B 站风控冷却保护，可点击手动解除" if cooldown > now_ts else ""},
            "companion_state": companion,
            "schedule": self._build_schedule_summary(surf_cfg, companion),
            "funnel": self._build_funnel_summary(surf_cfg, counters),
        }

    # ─────────────────────────── Route Handlers ───────────────────────────

    async def overview(self):
        media_cfg = self._media_values()
        surf_cfg = self._surf_values()
        dive = self.tieba_dive.dive if self.tieba_dive is not None else None
        gateway, bili, surf_data, tieba, douyin = await asyncio.gather(
            self._gateway_status(), self._bili_profile(), self._surf_overview(surf_cfg), self._tieba_summary(dive),
            finish_thread(self._douyin_snapshot, False),
        )
        providers = self._list_providers()
        media = self._media_summary(media_cfg, providers, gateway and gateway["up"])
        clock = await finish_thread(build_clock, self.surf, surf_cfg, surf_data, dive, tieba, douyin=douyin)
        self._mask_thread_ids(clock.get("tieba_nodes"))
        douyin.pop("watched_at", None)
        douyin.pop("due_at", None)
        name = persona_name(getattr(self.plugin, "context", None))
        return _ok({"persona_name": name, "account": bili, "surf": surf_data, "tieba": tieba, "clock": clock,
                    "media": media, "providers": providers, "douyin": douyin})

    def _codex_provider(self):
        context = getattr(self.plugin, "context", None)
        get_all = getattr(context, "get_all_providers", None)
        if not callable(get_all):
            return None
        matches = [p for p in (get_all() or ()) if is_codex_gateway(p)]
        if not matches:
            return None
        for provider in matches:
            cfg = getattr(provider, "provider_config", None) or {}
            pid = str(cfg.get("id") or "").strip()
            if pid == "codex-astra-63" and getattr(getattr(provider, "client", None), "api_key", None):
                return provider
        for provider in matches:
            if getattr(getattr(provider, "client", None), "api_key", None):
                return provider
        return matches[0]

    async def _probe_codex_runtime(self) -> dict[str, Any]:
        offline_lanes = {name: {"status": "offline", "busy": None} for name in CODEX_LANE_ORDER}
        empty_quota = {"available": False, "stale": True, "fetched_at": None, "fetched_str": "", "windows": {}}
        provider = self._codex_provider()
        if provider is None or CODEX_PORT is None:
            return {
                "available": False, "configured": False, "online": False, "state": "unconfigured",
                "port": CODEX_PORT, "latency_ms": None, "lanes": offline_lanes, "quota": empty_quota,
            }
        api_key = getattr(getattr(provider, "client", None), "api_key", None)
        if not isinstance(api_key, str) or not api_key.strip():
            probe = await _probe(CODEX_PORT)
            lanes = {name: {"status": "unreported" if probe["up"] else "offline", "busy": None}
                     for name in CODEX_LANE_ORDER}
            return {
                "available": bool(probe["up"]), "configured": True, "online": bool(probe["up"]),
                "state": "no_auth" if probe["up"] else "offline",
                "port": CODEX_PORT, "latency_ms": probe["latency_ms"], "lanes": lanes, "quota": empty_quota,
            }
        started = time.monotonic()
        url = f"http://127.0.0.1:{CODEX_PORT}/v1/codex/rate_limits"
        try:
            async with asyncio.timeout(1.4):
                async with aiohttp.ClientSession(
                    headers={"Authorization": f"Bearer {api_key.strip()}"},
                    trust_env=False,
                ) as client:
                    async with client.get(
                        url,
                        allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=1.2),
                    ) as resp:
                        if resp.status != 200:
                            return {
                                "available": False, "configured": True, "online": False, "state": "offline",
                                "port": CODEX_PORT, "latency_ms": None, "lanes": offline_lanes, "quota": empty_quota,
                            }
                        payload = await resp.json()
        except TimeoutError:
            return {
                "available": False, "configured": True, "online": False, "state": "timeout",
                "port": CODEX_PORT, "latency_ms": None, "lanes": offline_lanes, "quota": empty_quota,
            }
        except Exception:
            return {
                "available": False, "configured": True, "online": False, "state": "offline",
                "port": CODEX_PORT, "latency_ms": None, "lanes": offline_lanes, "quota": empty_quota,
            }
        latency_ms = round((time.monotonic() - started) * 1000)
        if not isinstance(payload, Mapping) or payload.get("ok") is not True:
            return {
                "available": False, "configured": True, "online": False, "state": "offline",
                "port": CODEX_PORT, "latency_ms": None, "lanes": offline_lanes, "quota": empty_quota,
            }
        raw_lanes = payload.get("lanes") if isinstance(payload.get("lanes"), Mapping) else {}
        lanes: dict[str, dict[str, Any]] = {}
        for name in CODEX_LANE_ORDER:
            entry = raw_lanes.get(name)
            if isinstance(entry, Mapping) and type(entry.get("busy")) is bool:
                is_busy = entry["busy"]
                lanes[name] = {"status": "busy" if is_busy else "idle", "busy": is_busy}
            else:
                lanes[name] = {"status": "unreported", "busy": None}
        windows_out: dict[str, dict[str, Any]] = {}
        raw_windows = payload.get("windows")
        if isinstance(raw_windows, list):
            for item in raw_windows:
                if not isinstance(item, Mapping):
                    continue
                wname = item.get("name")
                if wname not in ("5h", "7d"):
                    continue
                used = item.get("used_percent")
                resets_at = item.get("resets_at")
                window_mins = item.get("window_mins")
                if (type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used <= 100):
                    continue
                reset_val = float(resets_at) if type(resets_at) in (int, float) and math.isfinite(resets_at) and resets_at > 0 else 0.0
                mins_val = int(window_mins) if type(window_mins) is int and window_mins > 0 else (300 if wname == "5h" else 10080)
                windows_out[wname] = {
                    "used_percent": round(float(used), 1),
                    "resets_at": reset_val,
                    "resets_str": _format_ts(reset_val, "%m-%d %H:%M") if reset_val > 0 else "",
                    "window_mins": mins_val,
                }
        fetched_raw = payload.get("fetched_at")
        fetched_at = float(fetched_raw) if type(fetched_raw) in (int, float) and math.isfinite(fetched_raw) and fetched_raw > 0 else None
        available = bool(payload.get("available") is True and windows_out)
        stale = bool(payload.get("stale") is True or not available)
        return {
            "available": True,
            "configured": True,
            "online": True,
            "state": "ok",
            "port": CODEX_PORT,
            "latency_ms": latency_ms,
            "lanes": lanes,
            "quota": {
                "available": available,
                "stale": stale,
                "fetched_at": fetched_at,
                "fetched_str": _format_ts(fetched_at, "%m-%d %H:%M") if fetched_at else "",
                "windows": windows_out,
            },
        }

    def _read_route_d_pulse(self) -> dict[str, Any]:
        from .media import continuous_watch

        raw = getattr(self.plugin, "_raw_config", {}) or {}
        cw_raw = raw.get("continuous_watch") if isinstance(raw.get("continuous_watch"), Mapping) else {}
        enabled = cw_raw.get("bili_continuous_watch_enabled") is True
        opts = continuous_watch.options(cw_raw)
        daily_limit = max(1, int(opts["daily_limit"]))
        failsafe_limit = int(opts["failsafe_daily_limit"])
        bookmark_max = int(opts["bookmark_max_count"])

        now = time.time()
        day_start = now - (now + 28800) % 86400
        hour = int((now + 28800) % 86400 // 3600)
        morning_cap = max(1, daily_limit * 1 // 3)
        afternoon_cap = max(1, daily_limit * 2 // 3)
        evening_cap = daily_limit
        phase = 1 if hour < 12 else 2 if hour < 18 else 3
        phase_label = {1: "早段", 2: "午段", 3: "晚段"}[phase]
        released_limit = {1: morning_cap, 2: afternoon_cap, 3: evening_cap}[phase]

        today_used = 0
        today_tokens = 0
        budget_available = False
        data_dir = getattr(self.services, "data_dir", None)
        if data_dir:
            budget_path = Path(data_dir) / "continuous_budget.sqlite3"
            if budget_path.is_file():
                try:
                    with closing(sqlite3.connect(budget_path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
                        row = db.execute(
                            "SELECT COUNT(*), COALESCE(SUM(tokens), 0) FROM surf WHERE ts >= ?",
                            (day_start,),
                        ).fetchone()
                        if row:
                            today_used = int(row[0] or 0)
                            today_tokens = int(row[1] or 0)
                            budget_available = True
                except (OSError, sqlite3.Error):
                    budget_available = False

        bookmarks_count = 0
        store = getattr(self.surf, "db", None)
        conn = getattr(store, "conn", None)
        lock = getattr(store, "_lock", None)
        if conn is not None and lock is not None:
            try:
                with lock:
                    has_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_bookmarks'"
                    ).fetchone()
                    if has_table:
                        row = conn.execute(
                            "SELECT COUNT(*) FROM watch_bookmarks WHERE schema_ver=1 AND expires_at>?",
                            (now,),
                        ).fetchone()
                        bookmarks_count = int(row[0] or 0) if row else 0
            except (OSError, sqlite3.Error):
                bookmarks_count = 0

        return {
            "enabled": enabled,
            "budget_available": budget_available,
            "today_used": today_used,
            "today_tokens": today_tokens,
            "daily_limit": daily_limit,
            "failsafe_daily_limit": failsafe_limit,
            "phase": phase,
            "phase_label": phase_label,
            "released_limit": released_limit,
            "remaining_released": max(0, released_limit - today_used),
            "remaining_daily": max(0, daily_limit - today_used),
            "phases": [
                {"phase": 1, "label": "早段", "range": "00–12", "limit": morning_cap},
                {"phase": 2, "label": "午段", "range": "12–18", "limit": afternoon_cap},
                {"phase": 3, "label": "晚段", "range": "18–24", "limit": evening_cap},
            ],
            "bookmarks_count": bookmarks_count,
            "bookmark_max_count": bookmark_max,
            "weekly_share_pct": float(opts["weekly_share_pct"]),
        }

    def _read_xhs_and_novel_pulse(self) -> tuple[dict[str, Any], dict[str, Any]]:
        xhs_out: dict[str, Any] = {"available": False}
        xhs = getattr(self.services, "xhs_surf", None)
        if xhs is not None and callable(getattr(xhs, "snapshot", None)):
            try:
                snap = xhs.snapshot() or {}
                xhs_out = {
                    "available": True,
                    "enabled": bool(snap.get("enabled")),
                    "active": bool(snap.get("active")),
                    "today": _count(snap.get("today")),
                    "daily_rounds": _count(snap.get("daily_rounds"), 3),
                    "paused": bool(snap.get("paused")),
                    "verified": bool(snap.get("verified")),
                    "reason": self._scrub_text(snap.get("reason") or "")[:100],
                }
            except Exception:
                xhs_out = {"available": False}

        novel_out: dict[str, Any] = {"available": False}
        svc = self.novel_read
        if svc is not None and callable(getattr(svc, "shelf_snapshot", None)):
            try:
                snap = svc.shelf_snapshot() or {}
                books = snap.get("books") if isinstance(snap.get("books"), list) else []
                reading = sum(1 for b in books if isinstance(b, Mapping) and b.get("status") == "reading")
                finished = sum(1 for b in books if isinstance(b, Mapping) and b.get("status") == "finished")
                novel_out = {
                    "available": True,
                    "enabled": bool(snap.get("enabled", True)),
                    "auto_enabled": bool(snap.get("auto_enabled")),
                    "total_books": len(books),
                    "reading_books": reading,
                    "finished_books": finished,
                    "daily_chapters_used": _count(snap.get("daily_chapters_used")),
                    "daily_chapter_limit": _count(snap.get("daily_chapter_limit"), 6),
                    "weekly_shorts_used": _count(snap.get("weekly_shorts_used")),
                    "weekly_short_limit": _count(snap.get("weekly_short_limit"), 2),
                }
            except Exception:
                novel_out = {"available": False}
        return xhs_out, novel_out

    async def runtime_pulse(self):
        route_d, (xhs, novel), codex = await asyncio.gather(
            finish_thread(self._read_route_d_pulse),
            finish_thread(self._read_xhs_and_novel_pulse),
            self._probe_codex_runtime(),
        )
        return _ok(
            {
                "route_d": route_d,
                "xhs": xhs,
                "novel": novel,
                "codex": codex,
                "codex_available": bool(codex.get("online")),
            },
            no_store=True,
        )

    async def _browser_action(self, site, action, *, start=False):
        body = await request.json() if await request.body() else {}
        allowed = {"attempt", "mode"} if start else {"attempt"}
        if (not isinstance(body, dict) or body.keys() - allowed
                or not isinstance(body.get("attempt", ""), str)
                or not re.fullmatch(r"[0-9-]{0,48}", body.get("attempt", ""))):
            return error_response("扫码请求无效", status_code=400)
        attempt = body.get("attempt", "")
        if not start:
            return _ok(await action(site, attempt), no_store=True)
        mode = body.get("mode", _query_param("mode", "qr"))
        if mode not in ("qr", "window"):
            return error_response("登录方式无效", status_code=400)
        if mode == "window" and not _local_dashboard():
            return error_response("请在 AstrBot 本机通过回环地址打开独立登录窗口", status_code=403)
        return _ok(await action(site, attempt, mode=mode), no_store=True)

    async def douyin_qr_start(self):
        return await self._browser_action("douyin", self.plugin.browser_qr.start, start=True)

    async def douyin_qr_poll(self):
        return _ok(self.plugin.browser_qr.poll("douyin", _query_param("attempt")), no_store=True)

    async def douyin_qr_cancel(self):
        return await self._browser_action("douyin", self.plugin.browser_qr.cancel)

    async def xhs_qr_start(self):
        return await self._browser_action("xhs", self.plugin.browser_qr.start, start=True)

    async def xhs_qr_poll(self):
        return _ok(self.plugin.browser_qr.poll("xhs", _query_param("attempt")), no_store=True)

    async def xhs_qr_cancel(self):
        return await self._browser_action("xhs", self.plugin.browser_qr.cancel)

    async def xhs_login_status(self):
        return _ok(await self._xhs_status(), no_store=True)

    async def _xhs_status(self):
        status = self.plugin.browser_qr.status()
        if surf := getattr(self.services, "xhs_surf", None):
            status["surf"] = await finish_thread(surf.snapshot)
        return status

    async def douyin_overview(self):
        data = await finish_thread(self._douyin_snapshot, True, hot_only=_query_param("hot_only") == "1")
        data["desktop_available"] = _local_dashboard() and desktop_available()
        return _ok(data, no_store=True)

    async def douyin_unpause(self):
        if await request.json() != {}:
            return error_response("无需提交登录信息", status_code=400)
        dy = getattr(self.services, "douyin_surf", None)
        if not callable(getattr(dy, "unpause", None)) or getattr(dy, "closed", False):
            return error_response("抖音冲浪暂不可用", status_code=503)
        async with asyncio.timeout(8):
            status = await dy.unpause()
        return _ok({"paused": status["paused"], "enabled": bool(dy.enabled)}, no_store=True)

    def _douyin_snapshot(self, detail, *, hot_only=False):
        dy = getattr(self.services, "douyin_surf", None)
        if dy is None:
            return {"available": False}
        now = datetime.now().astimezone()

        def stamp(value):
            return float(value) if _format_ts(value) else 0

        def clean(value):
            if not isinstance(value, str):
                return ""
            if re.search(r"(?i)cookie|token|sessionid|sid_tt|authorization|bearer|api[_ -]?key|"
                         r"secret|password|sessdata|bduss|bili_jct|https?://|[a-z]:[\\/]|\\\\|[/\\][\w.-]+[/\\]", value):
                return "***"
            return safe_text(value, secrets)[:240]

        def score(row):
            n = row.get("score")
            return n if type(n) in (int, float) and 1 <= n <= 10 else None

        sent, hot = None, []
        gate = self.plugin.share_gate
        try:
            with closing(sqlite3.connect(gate.path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
                if not hot_only:
                    sent = {key.removeprefix("share:douyin:") for key, in db.execute(
                        "SELECT operation_key FROM surf_shares WHERE operation_key GLOB 'share:douyin:*' "
                        "AND sent_at IS NOT NULL")}
                if detail:
                    hot = db.execute(
                        "SELECT original_title, collected_at FROM daily_briefs WHERE source='抖音热榜' "
                        "AND collected_at=(SELECT MAX(collected_at) FROM daily_briefs WHERE source='抖音热榜') "
                        "ORDER BY item_id LIMIT 15").fetchall()
        except sqlite3.Error:
            # No receipts on a fresh installation. An unreadable existing DB is unknown.
            if not gate.path.exists():
                sent = set()

        session = dy.session
        if detail:
            secrets = (*self._secret_values(), getattr(self.surf, "owner_umo", ""))
            fetched, cached = dy.hot_display()
            if cached and (not hot or fetched >= hot[0][1]):
                hot = [(item.get("title"), fetched) for item in cached[:15]]
            hot = [dict(title=clean(title), at=_format_ts(at)) for title, at in hot]
            if hot_only:
                profile = dy.diagnostics()
                return {"hot": hot, "profile_status": profile["profile_status"],
                        "login_saved": profile["login_saved"] or bool(session)}

        try:
            state = json.loads(dy.file.read_text("utf8"))
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        rows = state.get("history")
        history = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        diagnostic = getattr(dy, "diagnostics", None)
        profile = diagnostic() if callable(diagnostic) else {}
        paused = profile.get("paused", dy.pause.exists() or dy.failed)
        expired = bool(session and session[2] <= now.timestamp())
        login = "已过期" if expired else "需复核" if paused else "已登录" if session else "待验证"
        if not session and not paused and dy.fresh.exists():
            login = "已扫码待验证"
        reason = ""
        if paused or expired:
            reason = profile.get("pause_reason") or "登录已过期或访问受限，请重新登录抖音后再查看。"
        elif not dy.enabled:
            reason = "抖音冲浪已关闭。"
        elif dy.closed or not dy.task or dy.task.done():
            reason = "定时任务未运行。"
        rounds = state.get("round") if state.get("day") == now.date().isoformat() else 0
        rounds = rounds if type(rounds) is int and 0 <= rounds <= dy.rounds else 0
        next_at, due = "", 0
        if not reason:
            cfg = dy.schedule_settings()
            slots = schedule_times(now, cfg)[rounds:] or schedule_times(now + timedelta(days=1), cfg)
            if slots:
                earliest = stamp(state.get("started")) + cfg["min_gap_minutes"] * 60
                due = max(slots[0].timestamp(), earliest)
                next_at = "待调度" if due <= now.timestamp() else _format_ts(due)
        scores = [value for r in history if (value := score(r)) is not None]
        start = _day_start_ts(now)
        result = dict(available=True, enabled=dy.enabled, share_enabled=dy.sharing,
                      paused=paused, pause_reason=reason if paused else "",
                      profile_status=profile.get("profile_status", "unknown"),
                      login_saved=bool(profile.get("login_saved")),
                      qq_video_card=bool(gate.qq_video_card), login=login, reason=reason,
                      status="已关闭" if not dy.enabled else "已暂停" if reason else "读取中" if dy.lock.locked() else "运行中",
                      today_watched=sum(start <= stamp(r.get("at")) <= now.timestamp() for r in history),
                      rounds=rounds, rounds_per_day=dy.rounds, next_at=next_at, total_watched=len(history),
                      average_score=round(sum(scores) / len(scores), 2) if scores else None, shared=len(sent) if sent is not None else None)
        if not detail:
            result.update(watched_at=[stamp(row.get("at")) for row in history], due_at=due)
        if detail:
            result["hot"] = hot
            result["history"] = []
            for row in sorted(history, key=lambda r: stamp(r.get("at")), reverse=True):
                key = str(row.get("id", ""))
                known = bool(re.fullmatch(r"[0-9]{5,24}", key))
                url = _public_url("https://www.douyin.com/video/" + key, secrets) if known else ""
                result["history"].append(dict(
                    url=url, title=clean(row.get("title")) or clean(row.get("fact")),
                    summary=clean(row.get("summary")) or clean(row.get("fact")),
                    evidence=[clean(p) for p in _items(row, "evidence")[:3] if isinstance(p, str)],
                    evidence_level=row["evidence_level"] if row.get("evidence_level") in EVIDENCE_CN else "",
                    author=clean(row.get("author")), topic=clean(row.get("topic")), score=score(row),
                    reaction=clean(row.get("reaction")) or clean(row.get("fact")), at=_format_ts(row.get("at")),
                    model_recommended=row.get("share") is True, actually_shared=bool(known and key in sent) if sent is not None else None))
        return result

    async def _capability(self, name, **params):
        """Adapt optional bound and module exports before calling. Never replay a write."""
        hot = getattr(self.plugin, "hot_topics", None)
        gate = getattr(self.plugin, "share_gate", None)
        ledger = getattr(self.services, "media_activity", None)
        if name == "get_status_snapshot":
            targets = (gate, share_gate)
        elif name in {"list_favorites", "toggle_favorite", "scan_temp_storage", "clean_temp_storage"}:
            targets = (ledger, activity)
        else:
            targets = (hot, getattr(self.plugin, "daily_brief_web", None), daily_brief_web)
        fn = next((f for obj in targets if callable(f := getattr(obj, name, None))), None)
        if fn is None:
            return _MISSING
        signature = inspect.signature(fn)
        context = {"data_dir": getattr(self.services, "data_dir", None), "db_path": getattr(gate, "path", None),
                   "hot_topics": hot, "gate": gate, "share_gate": gate, "activity": ledger}
        if "date_str" in params:
            context.update(day=params["date_str"], date=params["date_str"])
        values = {k: v for k, v in context.items() if k in signature.parameters}
        values.update(params)
        args = [values.pop(p.name, p.default) for p in signature.parameters.values()
                if p.kind == p.POSITIONAL_ONLY and (p.name in values or p.default is not p.empty)]
        if not any(p.kind == p.VAR_KEYWORD for p in signature.parameters.values()):
            values = {k: v for k, v in values.items() if k in signature.parameters}
        signature.bind(*args, **values)
        result = fn(*args, **values) if inspect.iscoroutinefunction(fn) else await finish_thread(fn, *args, **values)
        return await result if inspect.isawaitable(result) else result

    def _configured_sources(self, private):
        section = (getattr(self.plugin, "_raw_config", {}) or {}).get("hot_topics") or {}
        rows = section.get("rss_feeds")
        if not isinstance(rows, (list, tuple)):
            rss = getattr(getattr(self.plugin, "hot_topics", None), "rss", None)
            rows = ([f"{k} {v}" for k, v in rss.items()] if isinstance(rss, Mapping)
                    else getattr(daily_brief_web, "DEFAULT_RSS_FEEDS", ()))
        visible, hidden = [], []
        for entry in rows:
            item = _source(entry, private)
            if item:
                visible.append(item)
            else:
                hidden.append(entry)
        return visible, hidden

    async def _brief_part(self, name, **params):
        # A broken archive or preview must not take the independent RSS editor down.
        try:
            return await self._capability(name, **params)
        except Exception:
            return _MISSING

    async def _rss_presets(self, private):
        packs = await self._brief_part("get_rss_presets")
        if packs is _MISSING:
            defaults = getattr(daily_brief_web, "DEFAULT_RSS_FEEDS", ())
            by_name = {s["name"]: s for row in defaults if (s := _source(row, private))}
            packs = {name: [by_name[k] for k in group if k in by_name] for name, group in (
                ("AI 速读", ("橘鸦AI早报", "量子位")), ("中文科技", ("IT之家", "少数派", "极客公园")),
                ("开发者社区", ("Solidot", "Hacker News")))}
        if isinstance(packs, Mapping):
            packs = packs.get("presets", packs)
        if isinstance(packs, Mapping):
            packs = [dict(v, id=k) if isinstance(v, Mapping) else {"id": k, "feeds": v}
                     for k, v in packs.items()]
        result = []
        for index, pack in enumerate(_items(packs)[:12]):
            if not isinstance(pack, Mapping):
                continue
            key = _text(pack.get("id") or pack.get("key"), private, 48) or f"pack-{index}"
            name = _text(pack.get("name") or pack.get("label") or pack.get("title") or key, private, 64)
            rows = next((pack[k] for k in ("feeds", "sources", "items", "rss_feeds") if k in pack), [])
            rows = list(rows.items()) if isinstance(rows, Mapping) else _items(rows)
            sources = [source for row in rows[:48] if (source := _source(row, private))]
            if sources:
                result.append({"id": key, "name": name, "count": len(sources), "sources": sources})
        return result

    async def brief_overview(self):
        private = self._secret_values()
        today = date.today()
        overview = await self._brief_part("get_brief_overview", days=30)
        available = isinstance(overview, Mapping) and _available(overview)
        info = overview if available else {}
        archive = next((info[k] for k in ("archive_days", "days", "dates", "archive")
                        if isinstance(info.get(k), (Mapping, list, tuple)) and info[k]), [])
        if isinstance(archive, Mapping):
            archive = [{"date": k, "count": v.get("count") if isinstance(v, Mapping) else v}
                       for k, v in archive.items()]
        counts = {}
        for row in _items(archive):
            if isinstance(row, Mapping):
                count = _count(row.get("count", row.get("item_count")), None)
                if count is not None:
                    counts[str(row.get("date") or row.get("day"))] = count
        days = [{"date": (today - timedelta(days=i)).isoformat()} for i in range(30)]
        for day in days:
            day["count"] = counts.get(day["date"], 0)
        current = info.get("today")
        preview = _items(info, "today_items", "items", "preview") or _items(current, "items", "preview")
        today_count = current.get("count") if isinstance(current, Mapping) else None
        count = _count(info.get("today_count", today_count), counts.get(today.isoformat()))
        if available and not preview and count != 0:
            day = await self._brief_part("get_brief_day", date_str=today.isoformat())
            preview = _items(day, "items", "rows", "articles") if _available(day) else []
        days[0]["count"] = max(count or 0, len(preview))
        sources, hidden = self._configured_sources(private)
        presets = await self._rss_presets(private)
        health = info.get("health") or info.get("source_health") or info.get("sources") or []
        return _ok({"available": available, "today": today.isoformat(), "days": days,
                    "enabled": bool(getattr(getattr(self.plugin, "hot_topics", None), "enabled", False)),
                    "health": _health(health, private), "sources": sources, "hidden_sources": len(hidden),
                    "presets": [{k: p[k] for k in ("id", "name", "count")} for p in presets],
                    "items": [item for row in preview[:3] if (item := _article(row, private))]}, no_store=True)

    async def brief_day(self):
        today = date.today()
        day = _query_param("date", _query_param("day", today.isoformat()))
        if day not in {(today - timedelta(days=i)).isoformat() for i in range(30)}:
            return error_response("请选择近 30 天内的日期", status_code=400)
        data = await self._capability("get_brief_day", date_str=day)
        private = self._secret_values()
        rows = _items(data, "items", "rows", "articles")
        health = _health(data.get("health"), private) if isinstance(data, Mapping) else []
        return _ok({"available": data is None or _available(data), "date": day, "health": health,
                    "items": [item for row in rows[:200] if (item := _article(row, private))]}, no_store=True)

    async def brief_rss_test(self):
        body = await request.json()
        private = self._secret_values()
        url = _public_url(body.get("url"), private) if isinstance(body, dict) and set(body) == {"url"} else ""
        if not url:
            return error_response("请填写公开、无需凭据的 HTTP 或 HTTPS 订阅地址", status_code=400)
        proxy = ((self.plugin._raw_config or {}).get("hot_topics") or {}).get("fallback_proxy", "")
        # A local or authenticated fallback belongs to scheduled fetches only. Trials pin public IPs.
        try:
            if not proxy or public_target(proxy).raw_path_qs != "/":
                proxy = ""
        except (TypeError, ValueError, UnicodeError, AttributeError):
            proxy = ""
        async with asyncio.timeout(18):
            result = await self._capability("test_rss_source", url=url, limit=3, proxy=proxy)
        if result is _MISSING:
            return error_response("试抓功能暂不可用", status_code=503)
        if not _available(result):
            return error_response("未能读取订阅，请检查地址或稍后重试", status_code=502)
        rows = _items(result, "items", "entries", "rows", "preview")
        return _ok({"items": [item for row in rows[:3] if (item := _article(row, private))]}, no_store=True)

    async def brief_rss_preset(self):
        body = await request.json()
        packs = await self._rss_presets(self._secret_values())
        if not packs:
            return error_response("预设包暂不可用", status_code=503)
        if isinstance(body, dict) and set(body) == {"id"}:
            for pack in packs:
                if pack["id"] == body["id"]:
                    return _ok(pack, no_store=True)
        return error_response("请选择已有的订阅预设包", status_code=400)

    async def brief_rss_save(self):
        body = await request.json()
        rows = body.get("sources") if isinstance(body, dict) and set(body) == {"sources"} else None
        if not isinstance(rows, list) or len(rows) > 48:
            return error_response("请提交最多 48 个订阅源", status_code=400)
        private = self._secret_values()
        feeds = {}
        for row in rows:
            item = _source(row, private)
            if not item or item["name"] in feeds or item["url"] in feeds.values():
                return error_response("请检查订阅名称与公开地址，名称和地址均不能重复", status_code=400)
            feeds[item["name"]] = item["url"]
        async with self._save_lock:
            if not self._active:
                return error_response("插件正在重载", status_code=503)
            raw = self.plugin._raw_config
            hot = getattr(self.plugin, "hot_topics", None)
            old = raw.get("hot_topics") or {}
            _, hidden = self._configured_sources(private)
            # Never round-trip a private or unsupported legacy source through the browser.
            entries = [f"{k} {v}" for k, v in feeds.items()] + hidden
            for entry in hidden:
                if isinstance(entry, str) and len(parts := entry.rsplit(maxsplit=1)) == 2:
                    if parts[0] in feeds:
                        return error_response("名称与隐藏订阅冲突", status_code=400)
                    feeds[parts[0]] = parts[1]
            updated = {"hot_topics": {**old, "rss_feeds": entries}}
            previous = copy.deepcopy(dict(raw))
            try:
                save = getattr(raw, "save_config", None)
                if callable(save) and "replace_config" in inspect.signature(save).parameters:
                    save(replace_config=updated)
                else:
                    raw.update(updated)
                    if callable(save):
                        save()
            except Exception:
                raw.clear()
                raw.update(previous)
                return error_response("订阅保存失败，原配置已保留", status_code=503)
            if hot is not None:
                hot.rss = feeds
        return _ok({"saved": True, "sources": self._configured_sources(private)[0]}, no_store=True)

    async def share_gate_status(self):
        snapshot = await self._capability("get_status_snapshot")
        if not isinstance(snapshot, Mapping) or not _available(snapshot):
            return _ok({"available": False}, no_store=True)
        result = {name: _count(snapshot.get(name), None) for name in
                  ("daily_total_used", "daily_total_limit", "video_used", "video_limit",
                   "cooldown_sec", "cooldown_remaining_sec")}
        configured = _count(getattr(self.surf, "settings", {}).get("share_daily_limit"), None)
        if configured is not None and result["video_limit"] is not None:
            result["video_limit"] = min(result["video_limit"], configured)
        quiet = snapshot.get("quiet_range")
        if isinstance(quiet, (tuple, list)):
            quiet = "–".join(map(str, quiet))
        if isinstance(quiet, Mapping):
            quiet = f"{quiet.get('start')}–{quiet.get('end')}"
        clocks = re.findall(r"(?:[01]\d|2[0-3]):[0-5]\d", str(quiet))
        decisions = []
        for row in _items(snapshot, "recent_decisions")[:20]:
            if isinstance(row, Mapping):
                if (row.get("allowed") is True or row.get("sent") is True or row.get("ok") is True
                        or row.get("decision") == "sent"):
                    continue
                code = row.get("reason_code")
                if code == "score_below_threshold":
                    match = re.fullmatch(r"评分 \d{1,2}\.\d 未达 (\d{1,2}\.\d) 分享门槛", str(row.get("reason_text")))
                    decisions.append(f"未达 {match[1]} 分" if match else "未达评分门槛")
                    continue
                labels = {"silent": "会话静默", "no_channel": "暂无可用会话", "busy": "正在分享",
                          "conversation_busy": "正在对话", "not_idle": "会话未空闲", "same_topic": "重复话题",
                          "model_skip": "模型未推荐", "revoked": "条件已变更", "invalid_score": "评分无效",
                          "not_confirmed": "发送未确认", "cancelled": "分享已取消", "check_error": "状态检查失败",
                          "delivery_error": "发送中断"}
                if isinstance(code, str) and code in labels:
                    decisions.append(labels[code])
                    continue
                row = (row.get("reason") or row.get("reason_code") or row.get("skip_reason")
                       or row.get("code") or row.get("label"))
            if not isinstance(row, str):
                continue
            for pattern, label in (
                (r"quota|limit|配额|上限", "配额已满"), (r"cooldown|冷却", "冷却中"),
                (r"score|threshold|8\.5|分数", "未达评分门槛"), (r"quiet|sleep|静默|免打扰", "免打扰"),
                (r"duplicate|dedup|重复", "重复内容"), (r"metadata|evidence|证据", "证据不足"),
                (r"disabled|关闭", "分享已关闭"), (r"route|target|会话", "暂无可用会话"),
            ):
                if re.search(pattern, row, re.I):
                    decisions.append(label)
                    break
        result.update(available=True, quiet_hours_active=snapshot.get("quiet_hours_active") is True,
                      quiet_range="–".join(clocks) if len(clocks) == 2 else "", recent_decisions=decisions[:6])
        return _ok(result, no_store=True)

    @staticmethod
    def _favorite(row, private):
        item = _article(row, private)
        if not item:
            return None
        platform = row.get("platform") or row.get("site")
        if platform == "bili":
            platform = "bilibili"
        elif platform == "hot":
            platform = "brief"
        if not isinstance(platform, str) or platform not in _SITES:
            return None
        item.pop("category")
        item["platform"] = platform
        item["source"] = item["source"] or _SITES[platform]
        identity = platform + "\n" + (item["url"] or (item["source"] + "\n" + item["title"]))
        item["key"] = hashlib.sha256(identity.encode()).hexdigest()[:24].translate(
            str.maketrans("0123456789abcdef", "abcdefghijklmnop"))
        return item

    async def favorites(self):
        limit, _ = _page(100)
        data = await self._capability("list_favorites", limit=limit)
        private = self._secret_values()
        rows = _items(data, "items", "favorites")
        return _ok({"available": _available(data),
                    "items": [item for row in rows[:limit] if (item := self._favorite(row, private))]}, no_store=True)

    async def favorites_toggle(self):
        body = await request.json()
        row = body.get("item") if isinstance(body, dict) and set(body) == {"item"} else None
        item = self._favorite(row, self._secret_values())
        if not item:
            return error_response("请选择带标题的有效收藏条目", status_code=400)
        value = await self._capability("toggle_favorite", item=item)
        if value is _MISSING or value is None:
            return error_response("收藏功能暂不可用", status_code=503)
        if isinstance(value, Mapping):
            if not _available(value):
                return error_response("未能更新收藏", status_code=503)
            value = next((value[k] for k in ("favorited", "is_favorite", "added", "active", "favorite")
                          if type(value.get(k)) is bool), None)
        return _ok({"favorited": value if type(value) is bool else None}, no_store=True)

    async def media_storage(self):
        data = await self._capability("scan_temp_storage")
        if not isinstance(data, Mapping) or not _available(data):
            return _ok({"available": False, "buckets": []}, no_store=True)
        rows = data.get("buckets", [])
        if isinstance(rows, Mapping):
            rows = [dict(v, name=k) if isinstance(v, Mapping) else {"name": k, "bytes": v}
                    for k, v in rows.items()]
        buckets = []
        private = self._secret_values()
        for row in _items(rows)[:32]:
            if not isinstance(row, Mapping):
                continue
            name = _text(row.get("label") or row.get("name") or row.get("bucket"), private, 40)
            if not name or "/" in name or "\\" in name or name == "***":
                name = "其他临时文件"
            size = row.get("cleanable_bytes", row.get("bytes", row.get("size_bytes")))
            buckets.append({"name": name, "bytes": _count(size, maximum=2**53 - 1),
                            "count": _count(row.get("count", row.get("files")), None)})
        total = data.get("cleanable_bytes", data.get("total_bytes"))
        return _ok({"available": True, "can_clean": activity.can_clean_media(), "buckets": buckets,
                    "total_bytes": _count(total, sum(b["bytes"] for b in buckets), 2**53 - 1)}, no_store=True)

    async def media_storage_clean(self):
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"confirm"} or body["confirm"] is not True:
            return error_response("请先确认清理临时文件", status_code=400)
        if not activity.can_clean_media():
            return error_response("当前宿主仅支持统计临时文件", status_code=503)
        data = await self._capability("clean_temp_storage")
        if data is _MISSING or data is None or data is False or isinstance(data, Mapping) and not _available(data):
            return error_response("暂时无法清理临时文件", status_code=503)
        freed = data.get("freed_bytes", data.get("cleaned_bytes")) if isinstance(data, Mapping) else data
        return _ok({"freed_bytes": _count(freed, None, 2**53 - 1)}, no_store=True)

    async def media_doctor(self):
        # No login refresh, profile opening, remote probes or test inference.
        from .media.native_video import credentials, media_tool

        cfg = self.services.config
        enabled = getattr(cfg, "enable_native_video_api", False) is True

        def tools():
            try:
                ready = bool(credentials(cfg)[0])
            except (OSError, ValueError, LookupError, TypeError, AttributeError):
                ready = False
            return (bool(find_ffmpeg()), bool(media_tool("ffprobe")), bool(media_tool("ffmpeg")),
                    bool(shutil.which("yt-dlp") or find_spec("yt_dlp")), ready)

        ffmpeg, ffprobe, native_ffmpeg, ytdlp, ready = await finish_thread(tools)
        checks = []

        def check(key, name, state, detail):
            checks.append({"key": key, "name": name, "status": state, "detail": detail})

        check("ffmpeg", "ffmpeg", "ok" if ffmpeg else "warn", "已找到" if ffmpeg else "未找到，请检查安装")
        if ffprobe:
            check("ffprobe", "ffprobe", "ok", "已找到")
        elif native_ffmpeg:
            check("ffprobe", "ffprobe", "info", "未找到，已由 ffmpeg 兜底探测")
        else:
            check("ffprobe", "ffprobe", "warn", "未找到，请检查安装")
        check("yt_dlp", "yt-dlp", "ok" if ytdlp else "warn", "已找到" if ytdlp else "未找到，请检查安装")
        proxy = getattr(cfg, "fallback_proxy", "")
        resolve = getattr(daily_brief_web, "fallback_proxy", None)
        active = await finish_thread(resolve, proxy) if callable(resolve) else proxy
        if active:
            try:
                target = urlsplit(active)
                if not target.hostname or target.scheme not in {"http", "https", "socks5", "socks5h"}:
                    raise ValueError
                if target.hostname == "127.0.0.1" and target.port:
                    up = await _gateway_up(target.port)
                    check("proxy", "代理", "ok" if up else "warn", "本机端口可达" if up else "本机端口未响应")
                else:
                    check("proxy", "代理", "info", "已配置，未探测远端")
            except ValueError:
                check("proxy", "代理", "warn", "请检查代理配置")
        else:
            check("proxy", "代理", "warn" if proxy else "info", "配置不可用" if proxy else "未配置，使用直连")
        from .media.video_routes import storyboard_provider
        provider = storyboard_provider(self.plugin.context, cfg, getattr(self.surf, "owner_umo", ""), surf=True)
        audio = bool(cfg.discussion_allow_audio_asr and cfg.enable_video_visual_understanding and ffmpeg
                     and is_codex_gateway(provider) and getattr(provider, "client", None) is not None)
        check("native_audio", "原生听音", "ok" if audio else "info",
              "已配置兼容网关，未试调" if audio else "未启用或当前路由不支持")
        model = _text(getattr(cfg, "native_video_model", ""), limit=80)
        detail = ["已启用" if enabled else "未启用", model or "未设置模型",
                  "凭据已就绪，未联网验证" if ready else "凭据未就绪"]
        probe_ready = ffprobe or native_ffmpeg
        if enabled and not native_ffmpeg:
            detail.append("缺少转码用 ffmpeg")
        if enabled and not probe_ready:
            detail.append("缺少 ffprobe")
        state = "ok" if ready and model and native_ffmpeg and probe_ready else "warn"
        check("native_video", "原生视频", state if enabled else "info", " · ".join(detail))
        bili = getattr(self.services, "is_logged_in", lambda: False)()
        check("bilibili", "B 站登录", "ok" if bili else "warn", "本地已登录" if bili else "待扫码")
        auth = getattr(getattr(self.tieba_dive, "dive", None), "auth_status", None)
        check("tieba", "贴吧登录", "ok" if auth == "ok" else "warn" if auth else "info",
              "本地已登录" if auth == "ok" else "待验证" if auth else "暂无状态")
        dy = getattr(self.services, "douyin_surf", None)
        status = await finish_thread(dy.diagnostics) if callable(getattr(dy, "diagnostics", None)) else {}
        if status.get("paused"):
            check("douyin", "抖音登录", "warn", "已暂停，请到抖音页复核")
        elif status.get("profile_status") == "ready":
            check("douyin", "抖音登录", "info", "本地资料已就绪，未联网验证")
        else:
            check("douyin", "抖音登录", "warn" if status else "info", "待扫码" if status else "暂无状态")
        xhs = await self._xhs_status()
        xhs["desktop_available"] = xhs["desktop_available"] and _local_dashboard()
        check("xhs", "小红书登录", "ok" if xhs["logged_in"] else "info",
              "本地登录资料可用，未联网验证" if xhs["logged_in"] else "定时冲浪需登录")
        return _ok({"checks": checks, "xhs": xhs}, no_store=True)

    async def _tieba_summary(self, dive):
        if dive is None:
            return {"available": False}
        summary = await self.tieba_dive.webui.summary(dive)
        return {"available": True, **summary}

    def _platforms(self, cfg):
        def active(name):
            tool = llm_tools.get_func(name)
            return tool is not None and bool(getattr(tool, "active", True))

        auto = cfg["auto_read_video_links"]
        dy = getattr(self.services, "douyin_surf", None)
        brief = getattr(self.plugin, "hot_topics", None)
        surf = {"bilibili": self._surf_values()["enabled"],
                "douyin": bool(getattr(dy, "active", False)),
                "xiaohongshu": bool(getattr(getattr(self.services, "xhs_surf", None), "active", False)),
                "tieba": bool(getattr(self.tieba_dive, "config", {}).get("enabled"))}
        native_ready = cfg["enable_native_video_read"] and (
            cfg["enable_video_visual_understanding"] or cfg["discussion_allow_audio_asr"])
        rows = []
        for site in ("bilibili", "douyin", "xiaohongshu", "channels", "wechat_article",
                     "zhihu", "tieba", "weibo", "kuaishou", "native_video"):
            key = f"enable_{site}_read"
            native = site == "native_video"
            enabled = cfg.get(key, True) and platform_enabled(self.services.config, site)
            automatic = native_ready if native else enabled and auto
            tool = enabled and active("bilibili_search_download") if site == "bilibili" else (
                enabled and site in {"xiaohongshu", "wechat_article", "zhihu"} and active(site + "_read"))
            tags = ["本地视频" if native else "自动解析" if automatic else "自动关"]
            if tool:
                tags.append("工具")
            if site in surf:
                tags.append("冲浪开" if surf[site] else "冲浪停")
            rows.append(dict(key=key if key in cfg else site, label=PLATFORMS["native" if native else site],
                             enabled=bool(automatic or tool or surf.get(site)), detail=" · ".join(tags)))
        overseas = active("overseas_read")
        for site in ("youtube", "x", "tiktok", "reddit"):
            available = overseas and platform_enabled(self.services.config, site)
            rows.append(dict(key=site, label=PLATFORMS[site], enabled=available,
                             detail="未启用或已避让" if not available else (
                                 "海外工具 · 支持故事板" if cfg["enable_video_visual_understanding"] else "海外工具 · 视觉关")))
        for key, label, capability in (
            ("enable_card_unpacker", "通用卡片", "链接解包"),
            ("enable_forward_video", "合并转发", "视频"),
            ("enable_read_image_url", "网页长图", "图片"),
        ):
            rows.append(dict(key=key, label=label, enabled=bool(cfg[key] and (key != "enable_forward_video" or native_ready)), detail=capability))
        if cfg.get("enable_owner_documents") is True:
            rows.append(dict(key="enable_owner_documents", label="主人文档", enabled=True, detail="私聊附件"))
        rows.append(dict(key="web", label=PLATFORMS["web"], enabled=bool(getattr(brief, "enabled", False)),
                         detail="早报采集" if getattr(brief, "rss", None) else "早报 · RSS 空"))
        return rows

    def _media_summary(self, media_cfg, providers, gateway):
        chat_ids = {p["id"] for p in providers["chat"]}
        stt_ids = {p["id"] for p in providers["stt"]}
        visual_id = resolve_visual_provider(self.services.config, getattr(self.plugin, "context", None))
        visual_ready = bool(visual_id and visual_id in chat_ids)
        stt_id = media_cfg["video_stt_provider_id"]
        stt_ready = bool((stt_id and stt_id in stt_ids) or (not stt_id and stt_ids))

        cache = self.services.video_cache
        activity = self.services.media_activity
        platforms = self._platforms(media_cfg)

        return {
                "codex_gateway_up": gateway,
                "visual_provider_id": visual_id,
                "visual_provider_ready": visual_ready,
                "stt_provider_id": stt_id,
                "stt_ready": stt_ready,
                "enable_bcut": media_cfg["enable_bcut"],
                "short_video_threshold_sec": media_cfg["short_video_threshold_sec"],
                "storyboard_timeout_sec": media_cfg["storyboard_timeout_sec"],
                "rewatch_cached_count": len(cache.references()),
                "rewatch_capacity": cache.capacity,
                "rewatch_ttl_minutes": media_cfg["rewatch_ttl_minutes"],
                "today_counts": activity.today(),
                "platforms": platforms,
        }

    async def media_diagnostics(self):
        gateway, openclaw = await asyncio.gather(self._gateway_status(), self._gateway_status(openclaw=True))
        config = self._media_values()
        media = self._media_summary(config, self._list_providers(), gateway and gateway["up"])
        cache = self.services.video_cache
        activity = self.services.media_activity
        entries = await cache.snapshot()
        items = await finish_thread(self._cache_items, entries, activity.cache_platforms())
        return _ok({
            "gateway": gateway, "openclaw": openclaw,
            "visual": {"provider_id": media["visual_provider_id"], "ready": media["visual_provider_ready"],
                       "enabled": config["enable_video_visual_understanding"],
                       "timeout_sec": media["storyboard_timeout_sec"]},
            "asr": {"stt_provider_id": media["stt_provider_id"], "stt_ready": media["stt_ready"],
                    "enable_bcut": media["enable_bcut"], "threshold_sec": media["short_video_threshold_sec"],
                    "allow_asr": config["discussion_allow_audio_asr"]},
            "platforms": media["platforms"], "today_counts": media["today_counts"],
            "rewatch": {"enabled": config["enable_video_rewatch"], "cached_count": len(items),
                        "capacity": cache.capacity, "ttl_minutes": config["rewatch_ttl_minutes"],
                        "total_mb": round(sum(item["size_mb"] for item in items), 2), "items": items},
        })

    @staticmethod
    def _cache_items(entries, platforms):
        items = []
        for entry, ttl in entries:
            try:
                size = entry.path.stat().st_size
            except OSError:
                continue
            platform = platforms.get(entry.ref, "视频")
            items.append({"ref": entry.ref, "platform": platform, "label": f"{platform} · 视频重看缓存",
                          "size_mb": round(size / 1024**2, 2), "ttl_left_sec": ttl,
                          "created_str": _format_clock(entry.created_at)})
        return items

    async def get_config(self):
        return _ok(self._redacted_config_payload(), no_store=True)

    def _group_ids(self, key, current, items, error):
        aliases = self._alias_map(key, current)
        resolved = []
        for item in items:
            if item in aliases:
                resolved.append(aliases[item])
            elif GROUP_ID_RE.fullmatch(item):
                resolved.append(item)
            else:
                raise ValueError(error)
        return list(dict.fromkeys(resolved))

    def _validate_media_patch(self, raw_media: Mapping[str, Any]) -> dict[str, Any]:
        if set(raw_media) - MEDIA_FIELDS:
            raise ValueError("未知媒体配置项")
        changes: dict[str, Any] = {}
        for key, value in raw_media.items():
            if key in MEDIA_BOOL_DEFAULTS:
                if type(value) is not bool:
                    raise ValueError(f"{key} 必须为布尔值")
                changes[key] = value
            elif key in MEDIA_INT_LIMITS:
                lo, hi, _ = MEDIA_INT_LIMITS[key]
                if type(value) is not int or not lo <= value <= hi:
                    raise ValueError(f"{key} 超出允许范围 [{lo}, {hi}]")
                changes[key] = value
            elif key in MEDIA_STR_DEFAULTS:
                if not isinstance(value, str) or not PROVIDER_ID_RE.fullmatch(value.strip()):
                    raise ValueError(f"{key} 格式不正确")
                changes[key] = value.strip()
            elif key == "disabled_platforms":
                if (not isinstance(value, list) or len(value) > len(PLATFORM_LABELS) or
                        any(not isinstance(v, str) or platform_key(v) not in PLATFORM_LABELS.values() for v in value)):
                    raise ValueError("请从已支持的平台中选择")
                labels = {site: label for label, site in PLATFORM_LABELS.items()}
                changes[key] = list(dict.fromkeys(labels[platform_key(item)] for item in value))
            elif key == "access_mode":
                if value not in ("whitelist", "blacklist"):
                    raise ValueError("请选择群聊名单的使用方式")
                changes[key] = value
            elif key in {"allowed_groups", "group_list"}:
                if not isinstance(value, list) or len(value) > 200:
                    raise ValueError("群聊列表格式不正确")
                if any(not isinstance(item, str) for item in value):
                    raise ValueError("群聊会话必须为字符串")
                changes[key] = self._group_ids(key, self._media_values()[key],
                                               (item.strip() for item in value if item.strip()), "群号格式不正确")
        return changes

    def _validate_surf_patch(self, raw_surf: Mapping[str, Any]) -> dict[str, Any]:
        allowed_keys = set(DEFAULTS) | {"owner_umo_configured", "owner_user_id_configured"}
        if set(raw_surf) - allowed_keys:
            raise ValueError("未知冲浪配置项")

        current = self._surf_values()
        merged = dict(current)
        owner_umo_mask = self._mask_scalar("owner_umo", current["owner_umo"])
        owner_uid_mask = self._mask_scalar("owner_user_id", current["owner_user_id"])
        _, umo_preset_lookup = self._owner_umo_presets()

        for key, value in raw_surf.items():
            if key in {"owner_umo_configured", "owner_user_id_configured"}:
                continue
            default = DEFAULTS[key]
            if isinstance(default, bool):
                if type(value) is not bool:
                    raise ValueError(f"{key} 必须为布尔值")
                merged[key] = value
            elif isinstance(default, float):
                if type(value) not in (int, float) or not 0.0 <= value <= 10.0:
                    raise ValueError(f"{key} 分数必须在 0.0~10.0 之间")
                merged[key] = round(float(value), 2)
            elif isinstance(default, int):
                lo, hi = LIMITS.get(
                    key,
                    (1, 1440) if key.endswith("_interval_minutes") else (0, 200),
                )
                if type(value) is not int or not lo <= value <= hi:
                    raise ValueError(f"{key} 超出范围 [{lo}, {hi}]")
                merged[key] = value
            elif isinstance(default, list):
                if not isinstance(value, list) or len(value) > 100 or any(not isinstance(item, str) for item in value):
                    raise ValueError(f"{key} 必须为字符串列表")
                cleaned = [item.strip() for item in value if item.strip()]
                if key == "chat_groups":
                    merged[key] = self._group_ids(key, current[key], cleaned, "授权群 ID 格式不正确")
                elif key in {"special_follow_uids", "blocked_uids"}:
                    aliases = self._alias_map(key, current[key])
                    cleaned = list(dict.fromkeys(aliases.get(item, item) for item in cleaned))
                    if any(not (item.isascii() and item.isdecimal()) for item in cleaned):
                        raise ValueError(f"{key} 仅允许纯数字 UID")
                    merged[key] = list(dict.fromkeys(cleaned))
                else:
                    merged[key] = list(dict.fromkeys(item[:80] for item in cleaned))
            elif key == "manual_times":
                if not isinstance(value, (str, list)):
                    raise ValueError("manual_times 格式不正确")
                raw_items = re.split(r"[,，\s]+", value.strip()) if isinstance(value, str) else [str(v).strip() for v in value]
                raw_items = [item for item in raw_items if item]
                if any(not CLOCK_RE.fullmatch(item) for item in raw_items):
                    raise ValueError("手动时间点必须为 HH:MM 格式，如 09:30, 14:00")
                merged[key] = ", ".join(sorted(dict.fromkeys(raw_items)))
            elif key in CLOCKS:
                if not isinstance(value, str) or not CLOCK_RE.fullmatch(value.strip()):
                    raise ValueError(f"{key} 必须为 HH:MM 格式")
                merged[key] = value.strip()
            elif key in CHOICES:
                if not isinstance(value, str) or value.strip() not in CHOICES[key]:
                    raise ValueError(f"{key} 选项无效")
                merged[key] = value.strip()
            elif key == "favorite_folder_id":
                if not isinstance(value, str):
                    raise ValueError("favorite_folder_id 格式不正确")
                clean_fid = value.strip()
                if clean_fid == self._mask_scalar(key, current[key]):
                    clean_fid = current[key]
                if clean_fid and not (clean_fid.isascii() and clean_fid.isdecimal()):
                    raise ValueError("收藏夹 ID 必须为纯数字")
                merged[key] = clean_fid
            elif key == "owner_umo":
                if not isinstance(value, str):
                    raise ValueError("owner_umo 格式不正确")
                clean_umo = value.strip()
                if owner_umo_mask and clean_umo == owner_umo_mask:
                    merged[key] = current["owner_umo"]
                elif clean_umo in umo_preset_lookup:
                    merged[key] = umo_preset_lookup[clean_umo]
                else:
                    merged[key] = clean_umo[:160]
            elif key == "owner_user_id":
                if not isinstance(value, str):
                    raise ValueError("owner_user_id 格式不正确")
                clean_uid = value.strip()
                if owner_uid_mask and clean_uid == owner_uid_mask:
                    merged[key] = current["owner_user_id"]
                else:
                    merged[key] = clean_uid[:160]
            elif key in {"provider_id", "decision_provider_id", "watch_provider_id", "comment_provider_id", "search_provider_id"}:
                if not isinstance(value, str) or not PROVIDER_ID_RE.fullmatch(value.strip()):
                    raise ValueError(f"{key} 格式不正确")
                merged[key] = value.strip()
            else:
                if not isinstance(value, str):
                    raise ValueError(f"{key} 必须为字符串")
                limit = 2000 if key == "extra_prompt" else 160
                merged[key] = value.strip()[:limit]

        if merged["schedule_mode"] == "manual" and not manual_times(merged["manual_times"]):
            raise ValueError("手动排期模式下请至少填写一个 HH:MM 时间点")
        return normalize_settings(merged)

    async def save_config(self):
        body = await request.json()
        return await self._save_config(body)

    async def _save_config(self, body):
        if self._closing or not self._active:
            return error_response("插件正在重载", status_code=503)
        await self._save_lock.acquire()
        transferred = False
        try:
            if not isinstance(body, dict):
                return error_response("配置必须为 JSON 对象", status_code=400)
            if self._closing or not self._active:
                return error_response("插件正在重载", status_code=503)

            # Support structured {"media": {...}, "surf": {...}} as well as legacy flat media keys.
            sections = {"media", "surf", *WORKBENCH_SECTIONS}
            if sections.intersection(body):
                if set(body) - sections:
                    return error_response("未知的工作台配置分组", status_code=400)
                raw_media = body.get("media") if body.get("media") is not None else {}
                raw_surf = body.get("surf") if body.get("surf") is not None else {}
                if not isinstance(raw_media, dict) or not isinstance(raw_surf, dict):
                    return error_response("media 与 surf 必须为 JSON 对象", status_code=400)
            else:
                raw_media = body
                raw_surf = {}

            try:
                section_changes = _workbench_patch(body)
                media_changes = self._validate_media_patch(raw_media) if raw_media else {}
                surf_next = self._validate_surf_patch(raw_surf) if raw_surf else None
            except (TypeError, ValueError) as exc:
                return error_response(str(exc) or "配置字段或参数范围不正确", status_code=400)

            raw = self.plugin._raw_config
            if "novel_read" in section_changes and section_changes["novel_read"].get("novel_read_reader_access_token") == "":
                # Empty string in WebUI means keep existing redacted reader access token.
                section_changes["novel_read"] = {
                    k: v for k, v in section_changes["novel_read"].items() if k != "novel_read_reader_access_token"
                }
                if not section_changes["novel_read"]:
                    section_changes.pop("novel_read", None)
            updated = {section: {**(raw.get(section) or {}), **patch} for section, patch in section_changes.items()}
            if ("access_mode" in media_changes and "group_list" not in media_changes
                    and self.services.config.allowed_groups and media_changes["access_mode"] != self.services.config.access_mode):
                media_changes["group_list"] = list(self.services.config.group_list)
            if ("group_list" in media_changes and self.services.config.allowed_groups
                    and tuple(media_changes["group_list"]) == self.services.config.group_list
                    and media_changes.get("access_mode", "whitelist") == "whitelist"):
                # Older clients submit every field, including unchanged masked aliases.
                media_changes.pop("group_list")
            if "group_list" in media_changes:
                media_changes["group_list"] = ",".join(media_changes["group_list"])
                # Keep distinct historic scopes until the user edits the unified list.
                media_changes["allowed_groups"] = []
            if "disabled_platforms" in media_changes:
                # The workbench replaces the full exclusion list. Retire old false flags
                # so removing an exclusion can actually restore a platform on reload.
                for switch in LEGACY_SWITCHES.values():
                    if switch in raw or switch in (raw.get("discussion") or {}):
                        media_changes[switch] = True
            for key, value in media_changes.items():
                group = MEDIA_GROUPS.get(key, "discussion")
                bucket = updated.setdefault(group, dict(raw.get(group) or {}))
                bucket[key] = value
                if key in raw and not isinstance(raw.get(key), Mapping):
                    # A later reset in AstrBot must not resurrect a hidden flat override.
                    default = getattr(_DEFAULTS, key)
                    updated[key] = "" if key == "group_list" else list(default) if isinstance(default, tuple) else default
            if surf_next is not None:
                updated["bili_surf"] = {**(raw.get("bili_surf") or {}),
                                        **{key: surf_next[key] for key in raw_surf if key in surf_next}}

            if not updated:
                final_surf = self._surf_values()
                return _ok({
                    "saved": True,
                    "config": self._redacted_config_payload(),
                    "schedule": self._build_schedule_summary(final_surf),
                }, no_store=True)

            original = copy.deepcopy(dict(raw))
            merged_raw = {**original, **updated}
            next_plugin_config = PluginConfig.from_mapping(merged_raw)

            async def commit_and_release():
                try:
                    try:
                        save_fn = getattr(raw, "save_config", None)
                        if callable(save_fn):
                            sig = inspect.signature(save_fn)
                            if "replace_config" in sig.parameters:
                                save_fn(replace_config=updated)
                            else:
                                raw.update(updated)
                                save_fn()
                        else:
                            raw.update(updated)
                    except Exception:
                        raw.clear()
                        raw.update(original)
                        return error_response("配置保存失败", status_code=503)

                    async def apply_sections(settings):
                        if "share_gate" in section_changes:
                            for key, value in settings["share_gate"].items():
                                setattr(self.plugin.share_gate, key, value)
                        if "xhs_surf" in section_changes:
                            await self.services.xhs_surf.apply_settings(settings["xhs_surf"])
                        if "novel_read" in section_changes and getattr(self.plugin, "novel_read", None) is not None:
                            await self.plugin.novel_read.apply_settings(settings["novel_read"])
                        if "douyin_surf" in section_changes:
                            await self.services.douyin_surf.apply_settings(settings["douyin_surf"])
                        if "hot_topics" in section_changes:
                            hot = self.plugin.hot_topics
                            hot.enabled = settings["hot_topics"]["enabled"]
                            hot.share_enabled = settings["hot_topics"]["share_enabled"]
                            if hot.enabled:
                                hot.start()
                            else:
                                await hot.stop()

                    committed = False
                    try:
                        if section_changes:
                            await apply_sections({**_workbench_values(merged_raw), "douyin_surf": merged_raw.get("douyin_surf")})
                        if surf_next is not None:
                            await self.surf.apply_settings(surf_next)
                        committed = True
                    except Exception:
                        committed = False
                        raw.clear()
                        raw.update(original)
                        try:
                            if callable(save_fn):
                                save_fn()
                            if section_changes:
                                await apply_sections({**_workbench_values(original), "douyin_surf": original.get("douyin_surf") or {}})
                        except Exception:
                            return error_response("排期刷新失败，请检查保存状态并重新加载插件", status_code=503)
                        return error_response("刷新后台排期失败，配置已恢复", status_code=503)
                    finally:
                        if committed:
                            self.services.config = next_plugin_config
                            self.services.video_cache.set_ttl(next_plugin_config.rewatch_ttl_minutes * 60)

                    if not next_plugin_config.enable_video_rewatch:
                        try:
                            await self.plugin.clear_rewatch()
                        except OSError:
                            return error_response("配置已保存，暂时无法清除重看缓存", status_code=503)

                    final_surf = self._surf_values()
                    return _ok({
                        "saved": True,
                        "config": self._redacted_config_payload(),
                        "schedule": self._build_schedule_summary(final_surf),
                    }, no_store=True)
                finally:
                    self._save_lock.release()

            # Shield persist + hot-apply/rollback under _save_lock so HTTP cancellation cannot split runtime and disk state.
            task = asyncio.create_task(commit_and_release())
            transferred = True
            self._save_tasks.add(task)

            def _on_save_done(done_task: asyncio.Task) -> None:
                self._save_tasks.discard(done_task)
                if not done_task.cancelled():
                    done_task.exception()

            task.add_done_callback(_on_save_done)
        finally:
            if not transferred:
                self._save_lock.release()
        return await asyncio.shield(task)

    async def feeds(self):
        refs = self.services.video_cache.references()
        return _ok({"items": await self.services.media_activity.feeds(refs)}, no_store=True)

    async def cache_clear(self):
        try:
            await self.plugin.clear_rewatch()
        except OSError:
            return error_response("暂时无法清除缓存，请稍后重试", status_code=503)
        return _ok({"cleared": True})

    async def cache_delete(self):
        body = await request.json()
        ref = body.get("ref") if isinstance(body, dict) else None
        if not isinstance(ref, str) or not re.fullmatch(r"video-[0-9a-f]{12}", ref):
            return error_response("缓存编号格式不正确")
        try:
            removed = await self.services.video_cache.delete(ref)
        except OSError:
            return error_response("暂时无法清除缓存，请稍后重试", status_code=503)
        return _ok({"removed": removed, "ref": ref})

    async def qr_start(self):
        async with self._qr_lock:
            try:
                qr = await self.services.qrlogin.generate() if self._active else None
                if qr is None or not self._active:
                    return error_response("二维码获取失败", status_code=503)
                import segno

                image = BytesIO()
                segno.make(qr.url).save(image, kind="png", scale=6, border=4)
                png = base64.b64encode(image.getvalue()).decode("ascii")
            except Exception:
                return error_response("二维码获取失败", status_code=503)
            self._qr_key, self._qr_phase = qr.key, "waiting"
            self._qr_expires = time.monotonic() + 180
            return _ok({"qr_data_url": "data:image/png;base64," + png}, no_store=True)

    async def qr_poll(self):
        async with self._qr_lock:
            if self._qr_key:
                if time.monotonic() >= self._qr_expires:
                    self._qr_key, self._qr_phase = "", "expired"
                else:
                    try:
                        result = await self.services.qrlogin.poll(self._qr_key)
                        if not self._active:
                            return _ok({"phase": "expired", "message": QR_MESSAGES["expired"]}, no_store=True)
                        self._qr_phase = result.status.value
                        if result.status == LoginStatus.SUCCESS:
                            if not result.cookies or not self.services.update_cookies(result.cookies):
                                self._qr_phase = "error"
                            else:
                                self.surf.on_cookies_updated()
                    except Exception:
                        self._qr_phase = "error"
                    if self._qr_phase not in {"waiting", "scanned"}:
                        self._qr_key = ""
            phase = self._qr_phase if self._qr_phase in QR_MESSAGES else "error"
            return _ok({"phase": phase, "message": QR_MESSAGES[phase]}, no_store=True)

    async def refresh_check(self):
        try:
            code = await self.surf.refresh_credentials()
        except Exception:
            return error_response("Cookie 续期检测执行失败", status_code=502)
        return _ok({"status": code, "message": REFRESH_MESSAGES.get("login_required" if code == "login_expired" else code, code)}, no_store=True)

    # ─────────────────────────── Surf Workbench APIs ───────────────────────────

    async def surf_watches(self):
        query = _query_param("q", "").strip()[:120]
        evidence = _query_param("evidence", "").strip()
        if evidence not in EVIDENCE_CN:
            evidence = ""
        limit, offset = _page(40)
        try:
            min_score = float(_query_param("min_score"))
            if not math.isfinite(min_score):
                min_score = None
        except ValueError:
            min_score = None
        action = _query_param("action")
        if action not in {"like", "favorite", "follow", "comment", "share"}:
            action = ""
        rows, total, actions, jobs = await finish_thread(
            self.surf.db.watch_page, query, evidence, min_score, action, limit, offset
        )
        verifies = {}
        lookup = self._verification_texts(actions)
        titles = {row["bvid"]: row["title"] for row in rows}
        account = self.surf._account_hash()
        if account:
            for item in self._verification_items(jobs, account, lookup, titles):
                verifies.setdefault(item["bvid"], []).append(item)

        formatted: list[dict[str, Any]] = []
        for row in rows:
            lvl = str(row.get("evidence_level") or "metadata_only")
            bvid = str(row.get("bvid") or "")
            entries = actions.get(bvid, [])
            labels = list(dict.fromkeys(item["kind"] for item in entries if item["status"] == "done"))
            history_comment = row.get("comment") or ""
            formatted.append({
                "bvid": bvid,
                "page": int(row.get("page") or 1),
                "watched_at": float(row.get("watched_at") or 0),
                "time_str": _format_ts(row.get("watched_at")),
                "evidence_level": lvl,
                "evidence_cn": EVIDENCE_CN.get(lvl, "仅简介"),
                "title": self._history_text(row.get("title") or bvid),
                "author": self._history_text(row.get("author") or row.get("up_name") or ""),
                "score": float(row.get("score") or 0),
                "tags": [self._history_text(t) for t in (row.get("tags") or [])[:8]],
                "objective_fact": self._history_text(row.get("objective_fact") or row.get("content_summary") or ""),
                "comment_vibe": self._history_text(row.get("comment_vibe") or ""),
                "my_reaction": self._history_text(row.get("my_reaction") or row.get("review") or ""),
                "comment": self._history_text(history_comment) if history_comment != "评价失败" else "",
                "pic": row["pic"], "tname": self._history_text(row["tname"]),
                "actions": labels,
                "bvid_actions": [{
                    "kind": item["kind"], "status": item["status"], "time_str": _format_ts(item["at"]),
                    "text": self._history_text(item["payload"].get("text") or ""),
                    "reply_to_text": self._history_text(item["payload"].get("reply_to_text") or ""),
                    "peer_name": self._history_text(item["payload"].get("peer_name") or ""),
                } for item in entries],
                "verifies": verifies.get(bvid, []),
            })
        return _ok({"items": formatted, "has_more": offset + len(rows) < total, "total": total})

    async def surf_dynamics(self):
        limit, offset = _page(40)
        rows, today = await finish_thread(self.surf.db.dynamics, _day_start_ts(), limit, offset)
        labels = {"done": "已发布", "skipped": "已跳过", "attempted": "结果待确认", "failed": "发布失败"}
        items = [{"id": f"dyn-{row['id']}", "ts": row["ts"], "time_str": _format_ts(row["ts"]),
                  "status": row["status"], "status_cn": labels.get(row["status"], ""),
                  "content": self._history_text(row["payload"].get("content")),
                  "linked_bvids": [bvid for bvid in row["payload"].get("linked_bvids", [])
                                   if isinstance(bvid, str) and re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid)]}
                 for row in rows]
        return _ok({"items": items, "summary": {"today": today, "limit": self._surf_values()["dynamic_daily_limit"]}})

    async def surf_watchlist(self):
        items: list[dict[str, Any]] = []
        for item in self.surf.list_watchlist():
            items.append({
                "key": str(item.get("key") or item.get("bvid") or ""),
                "bvid": str(item.get("bvid") or ""),
                "video_ref": str(item.get("video_ref") or item.get("bvid") or ""),
                "title": self._scrub_text(item.get("title") or ""),
                "owner_note": self._scrub_text(item.get("owner_note") or ""),
                "status": str(item.get("status") or "pending"),
                "created_at": float(item.get("created_at") or 0),
                "created_str": _format_ts(item.get("created_at") or item.get("due_at")),
                "expires_at": float(item.get("expires_at") or 0),
                "result": self._scrub_text(item.get("result") or ""),
            })
        return _ok({"items": items})

    async def surf_watchlist_add(self):
        body = await request.json()
        if not isinstance(body, dict):
            return error_response("请求体必须为 JSON 对象", status_code=400)
        raw_ref = str(body.get("video_ref") or "").strip()
        owner_note = str(body.get("owner_note") or "").strip()[:300]
        ref, _ = _extract_video_ref(raw_ref)
        if not ref:
            return error_response("请输入有效的 B 站 BV 号、bilibili.com/video 链接或 b23.tv 短链", status_code=400)

        try:
            added = await self.surf.add_watchlist(ref, owner_note=owner_note)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        except Exception:
            return error_response("加入 72h 待看队列失败", status_code=503)
        return _ok({"added": True, "item": added})

    async def surf_watchlist_delete(self):
        body = await request.json()
        if not isinstance(body, dict):
            return error_response("请求体必须为 JSON 对象", status_code=400)
        key = str(body.get("key") or "").strip()
        if not key:
            return error_response("缺少队列条目 key", status_code=400)

        return _ok({"removed": bool(self.surf.remove_watchlist(key))})

    async def surf_verify_pm(self):
        return _ok(await finish_thread(self._read_verify_pm))

    def _read_verify_pm(self):
        surf = self.surf
        store = surf.db
        verifications: list[dict[str, Any]] = []
        pms: list[dict[str, Any]] = []
        counts = {"verify_public": 0, "verify_pending": 0, "verify_hidden": 0, "pm_today": 0, "pm_blocked": 0}
        day_start = _day_start_ts()

        account = surf._account_hash()
        if account:
            jobs = store.verification_jobs(account)
            bvids = tuple({job["payload"]["bvid"] for job in jobs if job["payload"].get("bvid")})
            lookup = self._verification_texts(store.actions_for_videos(bvids))
            titles = store.titles_for_videos(bvids)
            verifications = self._verification_items(jobs, account, lookup, titles)
            for item in verifications:
                counts[f"verify_{item['status']}"] += 1

        private = (*self._secret_values(), getattr(surf, "owner_umo", ""))
        for idx, row in enumerate(surf.inbox()):
            at = float(row.get("time") or 0)
            status = str(row.get("status") or "received")
            if at >= day_start:
                if status == "blocked":
                    counts["pm_blocked"] += 1
                elif status in {"replied", "done"}:
                    counts["pm_today"] += 1
            # Old inbox snapshots may predate redaction at ingestion.
            reply = _safe_incoming(row.get("reply_text"), False, private)
            pms.append({
                "id": idx + 1,
                "peer_masked": "B 站网友",
                "incoming": _safe_incoming(row.get("preview"), False, private),
                "reply": reply,
                "reply_text": reply,
                "status": status,
                "blocked_reason": "疑似外链或隐私内容已拦截" if status == "blocked" else "",
                "time_str": _format_ts(at),
            })

        surf_cfg = self._surf_values()
        counts["pm_limit"] = int(surf_cfg["pm_daily_limit"])
        return {"verifications": verifications, "pms": pms, "summary": counts}

    @staticmethod
    def _verification_texts(actions):
        return {(video, str(payload["aid"]), str(payload["rpid"])): payload.get("text", "")
                for video, group in actions.items() for action in group
                if action["kind"] in {"comment", "reply"} and action["status"] == "done"
                and (payload := action["payload"]).get("aid") and payload.get("rpid")}

    def _verification_items(self, jobs, account, lookup, titles):
        grouped = {}
        for job in jobs:
            payload = job.get("payload") or {}
            if payload.get("account") != account:
                continue
            bvid = str(payload.get("bvid") or "")
            aid, rpid = str(payload.get("aid") or ""), str(payload.get("rpid") or "")
            group_key = f"{aid}:{rpid}" if aid and rpid else str(job["key"])
            due = float(job["due_at"])
            item = grouped.setdefault(group_key, {
                "key": self._alias("verify", group_key), "bvid": bvid,
                "title": self._history_text(payload.get("title") or titles.get(bvid) or bvid),
                "comment_text": self._history_text(payload.get("comment_text") or payload.get("text")
                                  or lookup.get((bvid, aid, rpid))),
                "status": "pending", "check_90s": "等待中", "check_10m": "待终检",
                "due_at": due, "time_str": _format_ts(due),
            })
            if due > item["due_at"]:
                item.update(due_at=due, time_str=_format_ts(due))
            final = str(payload.get("phase") or "early") in {"final", "2"}
            status, result = str(job["status"]), str(job["result"])
            item["check_10m" if final else "check_90s"] = self._history_text(self._verify_result_label(status, result))
            verdict = self._verify_verdict(status, result)
            if final:
                item["final_status"] = verdict
            else:
                item["early_status"] = verdict
        for item in grouped.values():
            final = item.pop("final_status", "pending")
            early = item.pop("early_status", "pending")
            item["status"] = final if final != "pending" else early
            item["status_cn"] = {"public": "公开可见", "hidden": "疑似仅己可见/被吞", "pending": "待验楼"}[item["status"]]
        return sorted(grouped.values(), key=lambda row: row["due_at"], reverse=True)

    @staticmethod
    def _verify_result_label(status: str, result: str) -> str:
        low = str(result or "").lower()
        if low in {"visible", "public", "ok"}:
            return "匿名可见"
        if low == "account_only":
            return "仅自己可见"
        if low in {"not_found", "deleted", "missing"}:
            return "疑似被吞"
        if low == "unverified":
            return "未拿到结果"
        if status == "pending":
            return "等待中"
        if status == "running":
            return "核验中"
        return result or status

    @staticmethod
    def _verify_verdict(status: str, result: str) -> str:
        res = str(result or "").strip().lower()
        st = str(status or "").strip().lower()
        if res in {"account_only", "not_found", "shadow", "shadowbanned", "hidden", "deleted", "missing", "invisible"}:
            return "hidden"
        if res in {"visible", "public", "ok"}:
            return "public"
        if any(tok in st for tok in ("shadow", "hidden", "deleted", "invisible")):
            return "hidden"
        return "pending"

    async def surf_run_round(self):
        try:
            result = await self.surf.run_now()
        except Exception:
            return error_response("触发刷片轮次失败", status_code=503)
        status = result["status"]
        messages = {
            "disabled": "自主冲浪总开关当前已关闭，请先在全部设置中开启",
            "already_queued": "当前已有刷片轮次在执行或排队中",
            "queued": "已加入立即刷片队列，马上开刷",
        }
        return _ok({"started": status == "queued", "message": messages[status]})

    async def surf_reset_breaker(self):
        self.surf.clear_cooldown()
        return _ok({"cleared": True, "message": "已解除风控冷却熔断"})

    # ─────────────────────────── Novel Shelf APIs ───────────────────────────

    @property
    def novel_read(self):
        return getattr(self.plugin, "novel_read", None)

    @staticmethod
    async def _read_json_dict() -> tuple[dict[str, Any] | None, Any]:
        try:
            body = await request.json()
        except Exception:
            return None, error_response("请求体 JSON 格式无效", status_code=400)
        if not isinstance(body, dict):
            return None, error_response("请求体必须为 JSON 对象", status_code=400)
        return body, None

    async def novel_shelf(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        status = _query_param("status", "").strip()
        kind = _query_param("kind", "").strip()
        mode = _query_param("mode", "").strip()
        snap = await finish_thread(svc.shelf_snapshot, status=status, kind=kind, mode=mode)
        return _ok(snap, no_store=True)

    async def novel_book(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        book_id = _query_param("book_id", "").strip()
        if not book_id:
            return error_response("缺少 book_id", status_code=400)

        def _load_detail():
            book = svc.store.get_book(book_id)
            if not book:
                return None
            chapters = svc.store.list_chapters(book_id, include_content=False)
            # Re-read latest book state after listing chapters so concurrent buddy updates cannot leak future titles.
            latest = svc.store.get_book(book_id) or book
            safe_book = dict(svc.build_safe_webui_book(latest, notes_limit=50))
            chat_view = svc.build_chat_view(book_id)
            is_buddy = (
                latest.get("mode") == "buddy"
                or safe_book.get("mode") == "buddy"
                or (isinstance(chat_view, Mapping) and chat_view.get("mode") == "buddy")
            )
            if is_buddy:
                if safe_book.get("mode") != "buddy":
                    latest = svc.store.get_book(book_id) or latest
                    if latest.get("mode") == "buddy":
                        safe_book = dict(svc.build_safe_webui_book(latest, notes_limit=50))
                    else:
                        safe_book["mode"] = "buddy"
                        if isinstance(chat_view, Mapping) and "user_chapter_idx" in chat_view:
                            safe_book["user_chapter_idx"] = int(chat_view.get("user_chapter_idx") or 0)
                opts = getattr(svc, "opts", None)
                strict_guard = not isinstance(opts, Mapping) or bool(opts.get("novel_read_strict_spoiler_guard", True))
                caps = [int(safe_book.get("visible_chapter_idx") or 0)]
                if strict_guard:
                    caps.append(int(safe_book.get("user_chapter_idx") or 0))
                    if latest.get("mode") == "buddy":
                        caps.append(int(latest.get("user_chapter_idx") or 0))
                if isinstance(chat_view, Mapping) and chat_view.get("mode") == "buddy":
                    if "visible_chapter_idx" in chat_view:
                        caps.append(int(chat_view.get("visible_chapter_idx") or 0))
                    if strict_guard and "user_chapter_idx" in chat_view:
                        caps.append(int(chat_view.get("user_chapter_idx") or 0))
                safe_idx = max(0, min(caps))
                chapters = [ch for ch in chapters if int(ch.get("chapter_idx") or 0) <= safe_idx]
                safe_notes = [
                    n for n in (safe_book.get("recent_notes") or ())
                    if isinstance(n, Mapping) and int(n.get("chapter_idx") or 0) <= safe_idx
                ]
                safe_book["visible_chapter_idx"] = safe_idx
                safe_book["recent_notes"] = safe_notes
                imp_idx = int(safe_book.get("impression_chapter_idx") or latest.get("impression_chapter_idx") or 0)
                impression_ok = imp_idx > 0 and imp_idx <= safe_idx
                if not impression_ok:
                    if "impression_text" in safe_book or safe_book.get("impression_text"):
                        safe_book["impression_text"] = ""
                    if "impression_chapter_idx" in safe_book or safe_book.get("impression_chapter_idx"):
                        safe_book["impression_chapter_idx"] = 0
                if isinstance(chat_view, Mapping):
                    chat_view = dict(chat_view)
                    chat_view["mode"] = "buddy"
                    chat_view["visible_chapter_idx"] = safe_idx
                    if isinstance(chat_view.get("notes"), list):
                        chat_view["notes"] = [
                            n for n in chat_view["notes"]
                            if isinstance(n, Mapping) and int(n.get("chapter_idx") or 0) <= safe_idx
                        ]
                    if not impression_ok and ("impression_text" in chat_view or chat_view.get("impression_text")):
                        chat_view["impression_text"] = ""
            return {
                "book": safe_book,
                "notes": list(safe_book.get("recent_notes") or []),
                "chapters": chapters[:200],
                "chat_view": chat_view,
            }

        get_lock = getattr(svc, "_get_buddy_state_lock", None)
        buddy_lock = get_lock() if callable(get_lock) else getattr(svc, "_buddy_state_lock", None)
        if buddy_lock is not None and hasattr(buddy_lock, "__aenter__"):
            async with buddy_lock:
                detail = await finish_thread(_load_detail)
        else:
            detail = await finish_thread(_load_detail)
        if detail is None:
            return error_response("书籍不存在", status_code=404)
        return _ok(detail, no_store=True)

    async def novel_upload(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        body, err = await self._read_json_dict()
        if err is not None:
            return err
        filename = str(body.get("filename") or "").strip()
        raw_b64 = body.get("content_b64")
        if not isinstance(raw_b64, str):
            return error_response("请提供文件名与 Base64 文件内容", status_code=400)
        b64 = raw_b64.strip()
        if not filename or not b64:
            return error_response("请提供文件名与 Base64 文件内容", status_code=400)
        if len(b64) > 35_000_000:
            return error_response("上传文件体积超过上限（25 MiB）", status_code=400)
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:
            return error_response("文件内容编码无效", status_code=400)
        try:
            book = await svc.import_bytes(
                filename,
                raw,
                title=str(body.get("title") or "").strip(),
                author=str(body.get("author") or "").strip(),
                kind=str(body.get("kind") or "").strip(),
                mode="buddy" if body.get("mode") == "buddy" else "solo",
                famous=body.get("famous") if isinstance(body.get("famous"), bool) else None,
            )
        except zipfile.BadZipFile:
            return error_response("EPUB 文件损坏或格式无效", status_code=400)
        except ET.ParseError:
            return error_response("EPUB 内部 XML 格式异常", status_code=400)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        return _ok({"book": svc.build_safe_webui_book(book, notes_limit=5)}, no_store=True)

    async def novel_search(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        body, err = await self._read_json_dict()
        if err is not None:
            return err
        keyword = str(body.get("keyword") or "").strip()[:80]
        if not keyword:
            return error_response("请输入搜索关键词", status_code=400)
        limit = _coerce_int(body.get("limit"), 10, 1, 20)
        res = await svc.search_online(keyword, limit=limit)
        return _ok(res, no_store=True)

    async def novel_add_online(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        body, err = await self._read_json_dict()
        if err is not None:
            return err
        title = str(body.get("title") or "").strip()
        book_url = str(body.get("book_url") or "").strip()
        if not title or not book_url:
            return error_response("缺少书名或 book_url", status_code=400)
        try:
            book = await svc.import_online_book(
                title=title,
                author=str(body.get("author") or "").strip(),
                book_url=book_url,
                source_url=str(body.get("source_url") or "").strip(),
                source_name=str(body.get("source_name") or "").strip(),
                engine=str(body.get("engine") or "static").strip(),
                mode="buddy" if body.get("mode") == "buddy" else "solo",
                famous=body.get("famous") if isinstance(body.get("famous"), bool) else None,
            )
        except (ValueError, NetworkSourceError) as exc:
            status = 502 if isinstance(exc, NetworkSourceError) else 400
            msg = self._scrub_text(str(exc)).strip() or ("在线书源暂不可达，请稍后重试" if status == 502 else "参数无效")
            return error_response(msg, status_code=status)
        return _ok({"book": svc.build_safe_webui_book(book, notes_limit=5)}, no_store=True)

    async def novel_update(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        body, err = await self._read_json_dict()
        if err is not None:
            return err
        book_id = str(body.get("book_id") or "").strip()
        if not book_id:
            return error_response("缺少 book_id", status_code=400)
        existing = await finish_thread(svc.store.get_book, book_id)
        if not existing:
            return error_response("书籍不存在", status_code=404)
        patch: dict[str, Any] = {}
        if "mode" in body:
            if body["mode"] not in {"solo", "buddy"}:
                return error_response("阅读模式仅支持 solo 或 buddy", status_code=400)
            patch["mode"] = body["mode"]
        if "status" in body:
            if body["status"] not in {"reading", "shelved", "finished"}:
                return error_response("状态仅支持 reading / shelved / finished", status_code=400)
            patch["status"] = body["status"]
        if "famous" in body:
            patch["famous"] = bool(body["famous"])
        if "user_chapter_idx" in body:
            try:
                raw_idx = int(body["user_chapter_idx"])
            except (TypeError, ValueError):
                return error_response("章节号必须为非负整数", status_code=400)
            patch["user_chapter_idx"] = novel_read_svc.clamp_user_chapter_idx(
                raw_idx, int(existing.get("total_chapters") or 0)
            )
        updated = await svc.update_book_state(book_id, **patch)
        safe_book = await finish_thread(svc.build_safe_webui_book, updated or existing, notes_limit=5)
        chat_view = await finish_thread(svc.build_chat_view, book_id)
        return _ok({"book": safe_book, "chat_view": chat_view}, no_store=True)

    @staticmethod
    def _novel_step_reason_message(reason: str) -> str:
        clean = str(reason or "").strip()
        if not clean:
            return "本次未能完成阅读，请稍后再试"
        mapping = {
            "all_seeds_read": "内置公版短篇已全部读完",
            "llm_unavailable": "阅读模型暂不可用，请稍后再试",
            "focus_lease_lost": "当前专注租约已释放，本次阅读未写入，请稍后重试",
            "empty_short": "短篇正文为空，未能完成阅读",
            "status_changed": "书籍状态已变更，本次未继续阅读",
            "buddy_sneak_cap": "共读防剧透已达上限（最多比主人多看 1 章），请先同步主人进度再续读",
            "no_more_chapters": "已经读到最新章节啦",
            "status=finished": "本书已经读完啦",
            "status=shelved": "本书当前已搁置，请先续读后再推进",
        }
        if clean in mapping:
            return mapping[clean]
        if clean.startswith("source_broken"):
            return "书源抓取或正文质量异常，未能完成阅读"
        return f"本次未能完成阅读（{clean}）"

    async def novel_step(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        disabled_msg = "小说阅读总开关当前已关闭，请先在 AstrBot 插件配置中开启"
        if not svc.enabled:
            return error_response(disabled_msg, status_code=403)
        body, err = await self._read_json_dict()
        if err is not None:
            return err
        if body.get("seed") is True:
            res = await svc.read_next_short_seed()
            if not res:
                return _ok({"done": False, "reason": "all_seeds_read", "message": "内置公版短篇已全部读完"}, no_store=True)
            if res.get("disabled"):
                return error_response(disabled_msg, status_code=403)
            if res.get("focus_busy"):
                label = res.get("focus_label") or "别的事"
                return error_response(f"当前正专心在{label}，请等这轮收尾后再读。", status_code=409)
            done = int(res.get("read_chapters") or 0) > 0
            reason = str(res.get("reason") or "").strip()
            payload: dict[str, Any] = {"done": done, "reason": reason, "result": res}
            if not done:
                payload["message"] = self._novel_step_reason_message(reason)
            return _ok(payload, no_store=True)
        book_id = str(body.get("book_id") or "").strip()
        if not book_id:
            return error_response("缺少 book_id", status_code=400)
        max_chapters = _coerce_int(body.get("max_chapters"), 1, 1, 3)
        try:
            res = await svc.read_novel_step(book_id, max_chapters=max_chapters)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        if res.get("disabled"):
            return error_response(disabled_msg, status_code=403)
        if res.get("focus_busy"):
            label = res.get("focus_label") or "别的事"
            return error_response(f"当前正专心在{label}，请等这轮收尾后再读。", status_code=409)
        return _ok({"result": res}, no_store=True)

    async def novel_delete(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        body, err = await self._read_json_dict()
        if err is not None:
            return err
        book_id = str(body.get("book_id") or "").strip()
        if not book_id:
            return error_response("缺少 book_id", status_code=400)
        removed = await finish_thread(svc.store.delete_book, book_id)
        return _ok({"removed": removed, "book_id": book_id}, no_store=True)

    async def novel_sources_status(self):
        svc = self.novel_read
        if svc is None:
            return error_response("小说阅读模块未挂载", status_code=503)
        status = await svc.sources_status()
        return _ok(status, no_store=True)
