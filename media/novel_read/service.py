"""Novel & short-essay reading loop, buddy spoiler guard, and tool/WebUI service."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any

import aiohttp
import httpx

from ..bili_surf.settings import in_window
from ..core import focus_lease
from ..core.config import persona_name, provider_id, with_persona, with_private_persona
from ..core.host_bridge import (
    archive_highlights,
    archive_novel_highlights_ahead,
    companion_state,
    record_highlight,
    share_target,
)
from ..core.llm_client import chat_with_fallback, configured_providers, is_codex_gateway, resolve_providers
from ..core.logging import get_logger
from ..core.surf_journal import format_highlight
from ..core.tasks import cancel_tasks, finish_thread
from ..tools.owner_attachment import INBOX, INBOX_NAME, read_original_name
from .companion_sync import sync_book_to_companion, sync_progress_to_together
from .ingest import (
    SHORT_MAX_CHARS,
    ParsedBook,
    assess_chapter_quality,
    assess_toc_and_first_chapter,
    clean_online_chapter_text,
    is_famous_title,
    parse_book_bytes,
    parse_book_file,
    split_plain_text,
)
from .prompts import (
    NOVEL_SYSTEM,
    chapter_note_prompt,
    drop_book_prompt,
    impression_compress_prompt,
    parse_chapter_note_response,
    parse_short_essay_response,
    share_bubble_prompt,
    short_essay_prompt,
)
from .short_seeds import CLASSIC_DISCOVERY_CATALOG, SHORT_SEEDS
from .sources import (
    READER_TOC_TIMEOUT,
    WIKISOURCE_BASE_URL,
    NetworkSourceError,
    ReaderClient,
    StaticSourceEngine,
    UnsafeSourceUrlError,
    WikisourceClient,
    clean_author_name,
    clean_book_sources_file,
    is_non_novel_source,
    validate_loopback_proxy_url,
    validate_reader_base_url,
)
from .store import NovelStore, _norm_title_key

logger = get_logger("MediaSurf/NovelRead")

MAX_CHARS_PER_TICK = 12_000
PREFETCH_CHAPTER_TIMEOUT = 12.0
TOC_FETCH_TIMEOUT = READER_TOC_TIMEOUT
DISCOVERY_EVERY_N_TICKS = 4
_REFETCHABLE_SOURCE_TYPES = frozenset({"reader", "static"})
_AUTHOR_PREFIX_RE = re.compile(r"^(?:作者|著|编著|译)[:：\s]*")
_CHAPTER_PREFIX_RE = re.compile(
    r"^\s*(?:第\s*([零一二两三四五六七八九十百千万〇\d]+)\s*([章节回卷集部篇])|"
    r"(?:chapter|ch\.?)\s*(\d+)|(\d+)\s*[.、:：\-\s]+)\s*(.*)$",
    re.I,
)
_TOGETHER_CHAPTER_HEADING_RE = re.compile(
    r"^(?:\s{0,4})(第[零〇一二两三四五六七八九十百千万0-9]+[章节卷回部篇集]|"
    r"chapter\s+[0-9ivxlcdm]+|序章|楔子|引子|前言|后记|尾声|番外(?:篇)?)"
    r"(?:[\s:：._-].*)?$",
    re.IGNORECASE,
)
_CN_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def _norm_author_key(author: str) -> str:
    cleaned = _AUTHOR_PREFIX_RE.sub("", (author or "").strip())
    return _norm_title_key(cleaned)


def _chinese_num_to_int(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if all(ch in _CN_DIGITS for ch in s):
        value = 0
        for ch in s:
            value = value * 10 + _CN_DIGITS[ch]
        return value
    total = 0
    section = 0
    num = 0
    has_num = False
    last_unit = 0
    saw_zero = False
    for ch in s:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
            if digit == 0:
                saw_zero = True
                num = 0
                has_num = False
            else:
                if has_num:
                    return None
                num = digit
                has_num = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                part = section + (num if has_num else 0)
                if part == 0 and total == 0:
                    part = 1
                total += part * unit
                section = 0
            else:
                if not has_num:
                    if unit == 10:
                        num = 1
                    else:
                        return None
                section += num * unit
            num = 0
            has_num = False
            last_unit = unit
            saw_zero = False
        else:
            return None
    tail = num if has_num else 0
    if tail and last_unit >= 100 and not saw_zero:
        tail *= last_unit // 10
    return total + section + tail


def _split_chapter_heading(title: str) -> tuple[str, str]:
    raw = (title or "").strip()
    if not raw:
        return "", ""
    m = _CHAPTER_PREFIX_RE.match(raw)
    if m:
        num_tok = m.group(1) or m.group(3) or m.group(4) or ""
        rest = (m.group(5) or "").strip()
        num_val = _chinese_num_to_int(num_tok)
        sub_norm = _norm_title_key(rest)
        if num_val is not None:
            return f"ch{num_val}:{sub_norm}", sub_norm
    norm = _norm_title_key(raw)
    return norm, norm


def _chapter_titles_match(t1: str, t2: str) -> bool:
    n1, sub1 = _split_chapter_heading(t1)
    n2, sub2 = _split_chapter_heading(t2)
    if not n1 or not n2:
        return False
    if n1 == n2:
        return True
    if len(sub1) >= 2 and len(sub2) >= 2 and sub1 == sub2:
        return True
    return False


def _align_toc_offset(
    existing_chapters: dict[int, str],
    target_idx: int,
    new_chapters: list[dict[str, Any]],
) -> tuple[dict[str, Any], int] | None:
    """Align target_idx against candidate TOC by normalized chapter title + neighbor offset verification."""
    if not new_chapters:
        return None
    new_by_idx: dict[int, dict[str, Any]] = {int(c["chapter_idx"]): c for c in new_chapters}
    target_title = str(existing_chapters.get(target_idx) or "").strip()
    neighbor_deltas = (-2, -1, 1, 2)

    def _score_offset(offset: int) -> tuple[int, int]:
        matched = 0
        checked = 0
        for delta in neighbor_deltas:
            orig_i = target_idx + delta
            cand_i = orig_i + offset
            if orig_i in existing_chapters and cand_i in new_by_idx:
                checked += 1
                if _chapter_titles_match(existing_chapters[orig_i], str(new_by_idx[cand_i].get("title") or "")):
                    matched += 1
        return matched, checked

    scored: list[tuple[int, int, int, dict[str, Any]]] = []
    if target_title:
        for cand in new_chapters:
            cand_idx = int(cand["chapter_idx"])
            if not _chapter_titles_match(target_title, str(cand.get("title") or "")):
                continue
            offset = cand_idx - target_idx
            matched, checked = _score_offset(offset)
            if checked > 0 and matched == 0:
                continue
            if checked == 0 and offset != 0 and len(existing_chapters) > 1:
                continue
            scored.append((matched, -abs(offset), offset, cand))

    if scored:
        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        if len(scored) >= 2 and scored[0][0] == scored[1][0] and scored[0][1] == scored[1][1]:
            return None
        best = scored[0]
        return best[3], best[2]

    # Fallback: if target chapter title itself was renamed/corrupted, allow unique dual-neighbor bracket match.
    prev_i, next_i = target_idx - 1, target_idx + 1
    if prev_i in existing_chapters and next_i in existing_chapters:
        bracket_matches: list[tuple[dict[str, Any], int]] = []
        for cand in new_chapters:
            cand_idx = int(cand["chapter_idx"])
            offset = cand_idx - target_idx
            if (prev_i + offset) in new_by_idx and (next_i + offset) in new_by_idx:
                if _chapter_titles_match(existing_chapters[prev_i], str(new_by_idx[prev_i + offset].get("title") or "")) and _chapter_titles_match(
                    existing_chapters[next_i], str(new_by_idx[next_i + offset].get("title") or "")
                ):
                    bracket_matches.append((cand, offset))
        if len(bracket_matches) == 1:
            return bracket_matches[0]

    return None

_BROAD_DISCOVERY_RE = re.compile(
    r"^(?:近代散文|现代散文|散文|随笔|名家散文|经典散文|经典老书|经典|老书|名家|公版|公版书|短篇|经典短篇|"
    r"随便找本|随便|推荐|淘书|挑一本|自己选|自己淘|散文推荐|好书推荐|找本散文|找本老书|"
    r"雨天|美食|怀旧|深夜|治愈)$",
    re.I,
)
_MOOD_QUERY_MAP: tuple[tuple[str, str], ...] = (
    ("雨", "rainy"),
    ("秋", "rainy"),
    ("吃", "food"),
    ("美食", "food"),
    ("鸭蛋", "food"),
    ("吃食", "food"),
    ("暖", "cozy"),
    ("治愈", "cozy"),
    ("日常", "cozy"),
    ("怀旧", "nostalgic"),
    ("童年", "nostalgic"),
    ("老", "nostalgic"),
    ("夜", "night"),
    ("深夜", "night"),
    ("月", "night"),
)
_SHORT_CHAPTER_TITLE_RE = re.compile(r"(?:序言|序章|楔子|前言|引子|后记|跋|自序)")
_QUALITY_REASON_CN: dict[str, str] = {
    "too_short": "正文过短或空章",
    "garbled": "正文乱码比例过高",
    "hijacked_ad": "疑似广告或域名劫持页",
    "review_page": "疑似书评页",
    "truncated_toc": "目录缺失前面章节",
    "empty": "未拉取到正文",
    "timeout": "抓取超时",
}
_SEARCH_SEO_TITLE_NOISE_RE = re.compile(
    r"(?:免费阅读|全文阅读|大概内容|什么时候更新|最新章节|在线阅读|第\s*\d+\s*章|全文检索)",
    re.I,
)
_REAL_CHAPTER_HINT_RE = re.compile(r"(?:第\s*[零一二两三四五六七八九十百千万〇\d]+\s*[章节回话]|番外|完结|尾声|终章|卷|章)")
DEFAULTS: dict[str, Any] = {
    "novel_read_enabled": False,
    "novel_read_auto_enabled": False,
    "novel_read_share_enabled": False,
    "novel_read_companion_sync": False,
    "novel_read_strict_spoiler_guard": True,
    "novel_read_daily_chapter_limit": 6,
    "novel_read_chapters_per_tick": 2,
    "novel_read_min_gap_minutes": 90,
    "novel_read_weekly_short_limit": 2,
    "novel_read_reader_base_url": "",
    "novel_read_reader_access_token": "",
    "novel_read_provider_id": "",
}
INT_BOUNDS: dict[str, tuple[int, int]] = {
    "novel_read_daily_chapter_limit": (1, 30),
    "novel_read_chapters_per_tick": (1, 3),
    "novel_read_min_gap_minutes": (5, 720),
    "novel_read_weekly_short_limit": (0, 7),
}


def clamp_user_chapter_idx(user_chapter_idx: int, total_chapters: int) -> int:
    """Clamp owner's 1-based chapter progress to [0, total_chapters] when total_chapters > 0."""
    u = int(user_chapter_idx)
    total = int(total_chapters or 0)
    return max(0, min(total, u)) if total > 0 else max(0, u)


_NON_CHAT_TYPE_RE = re.compile(
    r"(?:^|_)(?:embedding|rerank|stt|tts|whisper|speech_to_text|text_to_speech|decision)(?:$|_)",
    re.I,
)


def _is_non_chat_provider(provider: Any) -> bool:
    cfg = getattr(provider, "provider_config", None) or {}
    if isinstance(cfg, dict):
        ptype = cfg.get("provider_type")
        if ptype is not None:
            pval = str(getattr(ptype, "value", ptype) or "").strip().lower()
            if pval and pval != "chat_completion":
                return True
        raw_type = str(cfg.get("type") or "").strip().lower()
        if raw_type and _NON_CHAT_TYPE_RE.search(raw_type):
            return True
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
        except Exception:
            meta = None
        ptype = getattr(meta, "provider_type", None)
        if ptype is not None:
            pval = str(getattr(ptype, "value", ptype) or "").strip().lower()
            if pval and pval != "chat_completion":
                return True
    return False


def _is_allowed_background_provider(provider: Any) -> bool:
    """Allow enabled Codex surf slots or standard AstrBot chat providers (never codex-astra-chat or non-chat models)."""
    if provider is None:
        return False
    pid = str(provider_id(provider) or "").strip()
    if pid == "codex-astra-chat":
        return False
    cfg = getattr(provider, "provider_config", None) or {}
    if isinstance(cfg, dict) and cfg.get("enable", True) is False:
        return False
    if _is_non_chat_provider(provider):
        return False
    if is_codex_gateway(provider):
        return getattr(provider, "client", None) is not None
    if callable(getattr(provider, "text_chat", None)):
        return True
    return (
        getattr(provider, "client", None) is not None
        and isinstance(cfg, dict)
        and cfg.get("type") == "openai_chat_completion"
    )


def valid_setting(key: str, value: Any) -> bool:
    if key not in DEFAULTS:
        return False
    default = DEFAULTS[key]
    if isinstance(default, bool):
        return type(value) is bool
    if key in INT_BOUNDS:
        lo, hi = INT_BOUNDS[key]
        return type(value) is int and lo <= value <= hi
    if key == "novel_read_reader_base_url":
        if not isinstance(value, str):
            return False
        if not value.strip():
            return True
        try:
            validate_reader_base_url(value)
            return True
        except ValueError:
            return False
    if isinstance(default, str):
        return isinstance(value, str) and len(value) <= 256 and not re.search(r"[\x00-\x1f\x7f]", value)
    return False


class NovelReadService:
    """Manages local/online bookshelf, paced background reading, buddy spoiler guard, and sharing."""

    def __init__(self, plugin: Any, *, clock=time.time) -> None:
        self.plugin = plugin
        self.services = plugin._services
        self.context = getattr(plugin, "context", None)
        self.data_dir = Path(self.services.data_dir)
        self.store = NovelStore(self.data_dir)
        self.clock = clock
        self.lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._buddy_state_lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.sources_dir = self.data_dir / "novel_sources"
        self.static_sources_path = self.sources_dir / "clean_legado_static.json"
        self.all_sources_path = self.sources_dir / "clean_legado_all.json"
        self._reader: ReaderClient | None = None
        self._static_engine: StaticSourceEngine | None = None
        self._wikisource: WikisourceClient | None = None
        self.opts: dict[str, Any] = dict(DEFAULTS)
        self.configure((getattr(plugin, "_raw_config", None) or {}).get("novel_read"))

    def _default_reader_auth_file(self) -> Path | None:
        if env_auth := os.getenv("MEDIA_SURF_READER_AUTH_FILE", "").strip():
            return Path(env_auth)
        if env_dir := os.getenv("MEDIA_SURF_READER_DIR", "").strip():
            runtime_dir = Path(env_dir)
            for cand in (runtime_dir / "secrets" / "reader-auth.json", runtime_dir / "reader-auth.json"):
                if cand.is_file():
                    return cand
            return runtime_dir / "secrets" / "reader-auth.json"
        if len(self.data_dir.parents) >= 4:
            sibling_root = self.data_dir.parents[3]
            if sibling_root.is_dir():
                for cand in (
                    *sorted(sibling_root.glob("*/secrets/reader-auth.json")),
                    *sorted(sibling_root.glob("*/reader-auth.json")),
                ):
                    if cand.is_file():
                        return cand
        return None

    def configure(self, raw: Any) -> None:
        data = raw if isinstance(raw, dict) else {}
        merged = dict(DEFAULTS)
        for k, v in data.items():
            if valid_setting(k, v):
                merged[k] = v
        self.opts = merged
        tok = merged["novel_read_reader_access_token"]
        auth_file = None if tok else self._default_reader_auth_file()
        configured_url = merged["novel_read_reader_base_url"].strip()
        try:
            self._reader = ReaderClient(
                base_url=configured_url if configured_url else None,
                access_token=tok,
                auth_file=auth_file,
            )
        except ValueError:
            self._reader = ReaderClient("", auth_file=auth_file)
        self._static_engine = StaticSourceEngine.from_file(self.static_sources_path)

    @property
    def enabled(self) -> bool:
        return bool(self.opts.get("novel_read_enabled", False)) and not getattr(self.plugin, "_terminating", False)

    @property
    def auto_enabled(self) -> bool:
        return self.enabled and bool(self.opts.get("novel_read_auto_enabled", False))

    @property
    def reader(self) -> ReaderClient:
        if self._reader is None:
            tok = self.opts.get("novel_read_reader_access_token", "")
            auth_file = None if tok else self._default_reader_auth_file()
            configured_url = str(self.opts.get("novel_read_reader_base_url") or "").strip()
            try:
                self._reader = ReaderClient(
                    configured_url if configured_url else None,
                    access_token=tok,
                    auth_file=auth_file,
                )
            except ValueError:
                self._reader = ReaderClient("", auth_file=auth_file)
        return self._reader

    @property
    def static_engine(self) -> StaticSourceEngine:
        if self._static_engine is None:
            self._static_engine = StaticSourceEngine.from_file(self.static_sources_path)
        return self._static_engine

    def _configured_wikisource_proxy(self) -> str:
        raw = str(getattr(getattr(self.services, "config", None), "fallback_proxy", "") or "").strip()
        if not raw:
            hot_cfg = (getattr(self.plugin, "_raw_config", None) or {}).get("hot_topics")
            if isinstance(hot_cfg, dict):
                raw = str(hot_cfg.get("fallback_proxy") or "").strip()
        if not raw:
            return ""
        try:
            return validate_loopback_proxy_url(raw)
        except UnsafeSourceUrlError:
            logger.debug("Ignored non-loopback fallback_proxy for WikisourceClient")
            return ""

    @property
    def wikisource(self) -> WikisourceClient:
        if self._wikisource is None:
            self._wikisource = WikisourceClient(proxy=self._configured_wikisource_proxy())
        return self._wikisource

    def _clear_task(self, task: asyncio.Task) -> None:
        if self.task is task:
            self.task = None

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is None:
            lock = self._lifecycle_lock = asyncio.Lock()
        return lock

    def _get_buddy_state_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_buddy_state_lock", None)
        if lock is None:
            lock = self._buddy_state_lock = asyncio.Lock()
        return lock

    async def _ensure_task(self) -> None:
        task = self.task
        if task is not None and not task.done() and task.cancelling():
            await cancel_tasks(task)
            if self.task is task and task.done():
                self.task = None
        if self.auto_enabled and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self._loop(), name="media-surf-novel-read")
            self.task.add_done_callback(self._clear_task)

    async def _stop_task(self) -> None:
        task = self.task
        try:
            await cancel_tasks(task)
        finally:
            if self.task is task and (task is None or task.done()):
                self.task = None

    async def initialize(self) -> None:
        async with self._get_lifecycle_lock():
            await self._ensure_task()

    async def terminate(self) -> None:
        async with self._get_lifecycle_lock():
            await self._stop_task()

    async def apply_settings(self, settings: dict[str, Any]) -> None:
        self.configure(settings)
        async with self._get_lifecycle_lock():
            if self.auto_enabled:
                await self._ensure_task()
            else:
                await self._stop_task()
                if self.auto_enabled:
                    await self._ensure_task()

    def _owner_umo(self) -> str:
        gate = getattr(self.plugin, "share_gate", None)
        if gate is None:
            return ""
        qq, wechat = gate.owners()
        return share_target(qq, wechat, getattr(gate, "route_mode", "active_recent"), context=self.context) or qq or wechat or ""

    # ───────────────────── LLM calls (Codex surf lane preferred, standard AstrBot fallback) ─────────────────────

    def _persona_label(self) -> str:
        name = persona_name(self.context, self._owner_umo())
        return name if name and name != "机器人" else "我"

    def _background_providers(self) -> list[Any]:
        explicit_novel = str(self.opts.get("novel_read_provider_id") or "").strip()
        if explicit_novel:
            return [
                p for p in configured_providers(self.context, explicit_novel)
                if _is_allowed_background_provider(p)
            ]

        surf_cfg = getattr(getattr(self.plugin, "surf", None), "settings", None) or {}
        surf_explicit = configured_providers(
            self.context,
            surf_cfg.get("watch_provider_id") or "",
            surf_cfg.get("provider_id") or "",
        )
        fallback = resolve_providers(self.context, umo=self._owner_umo())
        all_providers: list[Any] = []
        get_all = getattr(self.context, "get_all_providers", None)
        if callable(get_all):
            try:
                all_providers = list(get_all() or ())
            except Exception:
                all_providers = []

        # If local Codex gateway is configured in this host, strictly stay inside Codex surf slots
        # and NEVER spill novel text/persona to host default (e.g. paid) providers on timeout/error.
        codex_env = False
        codex_surf: list[Any] = []
        for p in (*surf_explicit, *fallback, *all_providers):
            if p is None or not is_codex_gateway(p):
                continue
            cfg = getattr(p, "provider_config", None) or {}
            if isinstance(cfg, dict) and cfg.get("enable", True) is False:
                continue
            codex_env = True
            if _is_allowed_background_provider(p) and all(p is not item for item in codex_surf):
                codex_surf.append(p)
        if codex_env:
            return codex_surf

        candidates: list[Any] = []
        for p in (*surf_explicit, *fallback):
            if _is_allowed_background_provider(p) and all(p is not item for item in candidates):
                candidates.append(p)
        return candidates

    async def _ask_llm(
        self,
        prompt: str,
        *,
        purpose: str,
        reasoning_effort: str = "low",
        parse=None,
        private_persona: bool = False,
        max_tokens: int = 400,
    ) -> Any:
        if not self.enabled:
            return None
        providers = self._background_providers()
        if not providers:
            return None
        if private_persona:
            system = await with_private_persona(self.context, NOVEL_SYSTEM, self._owner_umo())
        else:
            system = with_persona(self.context, NOVEL_SYSTEM, self._owner_umo())
        return await chat_with_fallback(
            providers,
            prompt,
            system,
            purpose=purpose,
            max_tokens=max_tokens,
            timeout=90,
            service_tier="default",
            reasoning_effort=reasoning_effort,
            codex_lane="surf",
            raw_codex=True,
            parse=parse,
            usage_dir=str(self.data_dir),
            fallback_on_error=True,
        )

    # ───────────────────── Companion idle & schedule check ─────────────────────

    async def can_background_read(self, now: datetime) -> bool:
        if not self.auto_enabled:
            return False
        gate = getattr(self.plugin, "share_gate", None)
        target = self._owner_umo()
        if not target:
            return not in_window(now, getattr(gate, "sleep_start", "23:30"), getattr(gate, "sleep_end", "06:30"))
        state = await companion_state(self.context, target)
        if state.get("silent") or state.get("busy"):
            return False
        if (state.get("available") or state.get("installed")) and not state.get("idle_ready"):
            return False
        if not state.get("available"):
            return not in_window(now, getattr(gate, "sleep_start", "23:30"), getattr(gate, "sleep_end", "06:30"))
        return True

    # ───────────────────── Book source search & online import ─────────────────────

    async def sources_status(self) -> dict[str, Any]:
        reader_status = await self.reader.health()
        all_count = 0
        if self.all_sources_path.is_file():
            try:
                all_count = len(json.loads(self.all_sources_path.read_text(encoding="utf-8-sig")))
            except (OSError, ValueError):
                all_count = 0
        return {
            "reader": reader_status,
            "static_source_count": len(self.static_engine.sources),
            "all_clean_source_count": all_count,
            "health": self.store.source_health_summary(now=self.clock()),
        }

    def _is_source_blocked(self, source_url: str, book_title: str = "") -> bool:
        if not source_url:
            return False
        now = self.clock()
        return self.store.is_source_cooled_down(source_url, now=now) or self.store.is_bad_source(
            source_url, book_title, now=now
        )

    def _is_broad_discovery_query(self, keyword: str) -> bool:
        kw = (keyword or "").strip()
        if not kw:
            return True
        if _BROAD_DISCOVERY_RE.fullmatch(kw):
            return True
        if any(tok in kw for tok in ("近代散文", "现代散文", "经典老书", "随便找", "自己淘", "淘本", "淘篇", "名家散文")):
            return True
        return False

    @staticmethod
    def _resolve_book_kind(requested_kind: str, chapter_count: int, total_chars: int = 0) -> str:
        """多章散文集（章数>1）或字数超短篇阈值一律按 novel 逐章节奏，仅单章短篇走 short。"""
        if int(chapter_count or 0) > 1 or int(total_chars or 0) > SHORT_MAX_CHARS:
            return "novel"
        if requested_kind in {"novel", "short"}:
            return requested_kind
        return "short" if (int(chapter_count or 0) == 1 and int(total_chars or 0) <= SHORT_MAX_CHARS) else "novel"

    def _is_true_short_book(self, book: dict[str, Any]) -> bool:
        if not book or book.get("kind") != "short":
            return False
        total = max(1, int(book.get("total_chapters") or 1))
        if total > 1:
            return False
        ch1 = self.store.get_chapter(book["book_id"], 1)
        if ch1:
            chars = int(ch1.get("char_count") or len(str(ch1.get("content") or "")))
            if chars > SHORT_MAX_CHARS:
                return False
        return True

    def _catalog_entry_read(
        self,
        entry: dict[str, Any],
        *,
        seen_catalog_keys: set[str] | None = None,
        seen_title_keys: set[str] | None = None,
    ) -> bool:
        key = str(entry.get("key") or "").strip()
        title = str(entry.get("title") or "")
        if seen_catalog_keys is not None and seen_title_keys is not None:
            if key and key in seen_catalog_keys:
                return True
            target = _norm_title_key(title)
            if target:
                if target in seen_title_keys:
                    return True
                for bt in seen_title_keys:
                    if bt.startswith(target + "节选") or target.startswith(bt + "节选"):
                        return True
            return False
        if key and self.store.find_by_catalog_key(key):
            return True
        if title and self.store.has_book_title(title):
            return True
        return False

    def _rank_discovery_catalog(
        self,
        *,
        query: str = "",
        now: datetime | None = None,
        unread_only: bool = False,
        short_only: bool = False,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        q_norm = _norm_title_key(q)
        wanted_moods = {mood for cue, mood in _MOOD_QUERY_MAP if cue in q}
        if not wanted_moods and now is not None:
            hour = now.hour
            if hour >= 20 or hour < 5:
                wanted_moods = {"night", "nostalgic"}
            elif 11 <= hour <= 14:
                wanted_moods = {"food", "cozy"}
            else:
                wanted_moods = {"cozy", "nostalgic"}
        want_essay = any(tok in q for tok in ("散文", "随笔", "短篇"))
        want_classic = any(tok in q for tok in ("老书", "经典", "小说")) and not want_essay

        existing_books = self.store.list_books(limit=500)
        seen_catalog_keys: set[str] = set()
        seen_title_keys: set[str] = set()
        for book in existing_books:
            ck = str((book.get("source_meta") or {}).get("catalog_key") or "").strip()
            if ck:
                seen_catalog_keys.add(ck)
            tk = _norm_title_key(str(book.get("title") or ""))
            if tk:
                seen_title_keys.add(tk)

        scored: list[tuple[int, int, dict[str, Any]]] = []
        for idx, entry in enumerate(CLASSIC_DISCOVERY_CATALOG):
            kind = str(entry.get("kind") or "essay")
            if short_only and kind not in {"essay", "short"}:
                continue
            already = self._catalog_entry_read(
                entry,
                seen_catalog_keys=seen_catalog_keys,
                seen_title_keys=seen_title_keys,
            )
            if unread_only and already:
                continue
            title = str(entry.get("title") or "")
            author = str(entry.get("author") or "")
            moods = set(entry.get("moods") or ())
            ws_title = str(entry.get("wikisource_title") or "")

            score = 0
            if not already:
                score += 100
            if q_norm:
                if q_norm in _norm_title_key(title) or q_norm in _norm_title_key(author):
                    score += 80
            if want_essay and kind == "essay":
                score += 30
            elif want_classic and kind == "classic":
                score += 30
            if wanted_moods and (moods & wanted_moods):
                score += 15
            if ws_title:
                score += 10
            scored.append((-score, idx, dict(entry)))
        scored.sort(key=lambda row: (row[0], row[1]))
        return [row[2] for row in scored]

    async def discover_classic_candidates(self, query: str = "", limit: int = 8) -> dict[str, Any]:
        """Return curated modern-essay & classic-book candidates (Wikisource PD + local reader service)."""
        cap = max(1, min(20, int(limit or 8)))
        ranked = self._rank_discovery_catalog(query=query, now=datetime.fromtimestamp(self.clock()).astimezone())
        items: list[dict[str, Any]] = []
        reader_lookups = 0

        for entry in ranked:
            if len(items) >= cap:
                break
            title = str(entry["title"])
            author = str(entry["author"])
            kind = "short" if entry.get("kind") == "essay" else "novel"
            moods = "/".join(str(m) for m in (entry.get("moods") or ()))
            ws_title = str(entry.get("wikisource_title") or "").strip()

            if ws_title:
                items.append(
                    {
                        "title": title,
                        "author": author,
                        "book_url": self.wikisource.page_url(ws_title),
                        "source_url": WIKISOURCE_BASE_URL,
                        "source_name": "中文维基文库（公版）",
                        "intro": f"精选公版{'近代散文' if kind == 'short' else '经典老书'}｜氛围：{moods}",
                        "last_chapter": "公版原文",
                        "engine": "wikisource",
                        "kind": kind,
                        "catalog_key": str(entry["key"]),
                    }
                )
                continue

            if reader_lookups < 3:
                reader_lookups += 1
                try:
                    async with asyncio.timeout(5.0):
                        found = await self.reader.search_book(title, limit=4)
                except Exception:
                    found = []
                matched = self._pick_matching_candidates(found, title=title, author=author)
                if matched:
                    top = dict(matched[0])
                    top["kind"] = kind
                    top["catalog_key"] = str(entry["key"])
                    items.append(top)

        return {
            "items": items[:cap],
            "engine": "discovery",
            "degraded": False,
            "discovery": True,
            "hint": "以上为精选近代散文与经典老书候选，可直接传 book_url、source_url、title、author、engine 调用 novel_import 导入书架。",
        }

    def _pick_matching_candidates(
        self,
        candidates: list[dict[str, Any]],
        *,
        title: str,
        author: str = "",
        exclude_source_url: str = "",
        exclude_book_url: str = "",
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        target_title = _norm_title_key(title)
        target_author = _norm_author_key(author)
        excl_src = (exclude_source_url or "").strip().rstrip("/").casefold()
        excl_book = (exclude_book_url or "").strip().casefold()
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for item in candidates:
            src_url = str(item.get("source_url") or "").strip()
            src_name = str(item.get("source_name") or "").strip()
            b_url = str(item.get("book_url") or "").strip()
            if not b_url:
                continue
            if is_non_novel_source(src_name):
                continue
            if excl_src and src_url.rstrip("/").casefold() == excl_src:
                continue
            if excl_book and b_url.casefold() == excl_book:
                continue
            if src_url and self._is_source_blocked(src_url, title):
                continue
            cand_title = _norm_title_key(str(item.get("title") or ""))
            cand_author = _norm_author_key(str(item.get("author") or ""))
            if not cand_title:
                continue
            if strict:
                if cand_title != target_title:
                    continue
                if target_author and cand_author != target_author:
                    continue
                exact.append(item)
                continue
            if cand_title == target_title:
                if target_author and cand_author and (target_author == cand_author or target_author in cand_author):
                    exact.insert(0, item)
                else:
                    exact.append(item)
            elif target_title and (target_title in cand_title or cand_title in target_title):
                partial.append(item)
        return exact if strict else (exact + partial)

    @staticmethod
    def _score_search_candidate(
        item: dict[str, Any],
        *,
        keyword: str,
        author: str = "",
    ) -> int:
        kw_raw = (keyword or "").strip()
        kw_tokens = [tok for tok in re.split(r"[\s/｜|]+", kw_raw) if tok]
        target_title = _norm_title_key(kw_raw)
        first_tok_title = _norm_title_key(kw_tokens[0]) if len(kw_tokens) >= 2 else ""
        target_author = _norm_author_key(author)
        extra_author_tokens = [_norm_author_key(t) for t in kw_tokens[1:] if _norm_author_key(t)]

        cand_title_raw = str(item.get("title") or "").strip()
        cand_title = _norm_title_key(cand_title_raw)
        raw_author = str(item.get("author") or "")
        cleaned_author = clean_author_name(raw_author)
        cand_author = _norm_author_key(cleaned_author)
        latest = str(item.get("last_chapter") or item.get("latest_chapter") or "").strip()

        score = 0
        # 1) Title match: normalized exact > prefix > contains
        if target_title and cand_title == target_title:
            score += 100
        elif first_tok_title and cand_title == first_tok_title:
            score += 90
        elif target_title and cand_title.startswith(target_title):
            score += 55
        elif first_tok_title and cand_title.startswith(first_tok_title):
            score += 50
        elif target_title and (target_title in cand_title or cand_title in target_title):
            score += 30
        elif first_tok_title and (first_tok_title in cand_title or cand_title in first_tok_title):
            score += 25

        # Penalize obvious SEO/chapter-list pseudo-book entries unless keyword itself asks for them
        if cand_title_raw and _SEARCH_SEO_TITLE_NOISE_RE.search(cand_title_raw) and not _SEARCH_SEO_TITLE_NOISE_RE.search(kw_raw):
            score -= 25

        # 2) Clean non-empty author & author match
        author_is_valid = bool(cand_author) and cand_author != cand_title
        if author_is_valid:
            score += 15 if len(cleaned_author) <= 20 else 5
            if target_author:
                if cand_author == target_author:
                    score += 60
                elif target_author in cand_author or cand_author in target_author:
                    score += 40
            elif extra_author_tokens:
                if any(tok == cand_author for tok in extra_author_tokens):
                    score += 55
                elif any(tok in cand_author or cand_author in tok for tok in extra_author_tokens):
                    score += 35

        # 3) Latest chapter non-empty bonus (prefer active sources with real chapters over empty/paywalled ones)
        if latest:
            score += 25
            if _REAL_CHAPTER_HINT_RE.search(latest):
                score += 10

        return score

    async def search_online(self, keyword: str, limit: int = 10, *, author: str = "") -> dict[str, Any]:
        kw = (keyword or "").strip()
        limit = max(1, min(20, int(limit or 10)))
        if self._is_broad_discovery_query(kw):
            return await self.discover_classic_candidates(query=kw, limit=limit)

        # Try local hectorqin/reader first with wider scan + deterministic local re-ranking.
        fetch_limit = max(28, limit * 4)
        reader_items = await self.reader.search_book(kw, limit=fetch_limit)
        if reader_items:
            ranked_rows: list[tuple[int, int, dict[str, Any]]] = []
            for idx, it in enumerate(reader_items):
                src_url = str(it.get("source_url") or "")
                src_name = str(it.get("source_name") or "")
                if is_non_novel_source(src_name):
                    continue
                if self._is_source_blocked(src_url, str(it.get("title") or kw)):
                    continue
                cleaned_item = dict(it)
                cleaned_item["author"] = clean_author_name(cleaned_item.get("author"))
                score = self._score_search_candidate(cleaned_item, keyword=kw, author=author)
                ranked_rows.append((-score, idx, cleaned_item))
            if ranked_rows:
                ranked_rows.sort(key=lambda row: (row[0], row[1]))
                return {"items": [row[2] for row in ranked_rows[:limit]], "engine": "reader", "degraded": False}

        static_items = await self.static_engine.search(
            kw,
            limit=limit,
            health_check=lambda url: self._is_source_blocked(url, kw),
            record_health=lambda url, ok, err: self.store.record_source_result(url, ok, err, now=self.clock()),
        )
        if static_items:
            return {"items": static_items, "engine": "static", "degraded": True}

        # Fallback: match against curated public-domain Wikisource catalog if author/title hits.
        q_norm = _norm_title_key(kw)
        ws_fallback: list[dict[str, Any]] = []
        for entry in CLASSIC_DISCOVERY_CATALOG:
            ws_title = str(entry.get("wikisource_title") or "").strip()
            if not ws_title:
                continue
            if q_norm and (
                q_norm in _norm_title_key(str(entry["title"]))
                or q_norm in _norm_title_key(str(entry["author"]))
            ):
                ws_fallback.append(
                    {
                        "title": str(entry["title"]),
                        "author": str(entry["author"]),
                        "book_url": self.wikisource.page_url(ws_title),
                        "source_url": WIKISOURCE_BASE_URL,
                        "source_name": "中文维基文库（公版）",
                        "intro": "精选公版原文（中文维基文库）",
                        "last_chapter": "公版原文",
                        "engine": "wikisource",
                        "kind": "short" if entry.get("kind") == "essay" else "novel",
                        "catalog_key": str(entry["key"]),
                    }
                )
        if ws_fallback:
            return {"items": ws_fallback[:limit], "engine": "wikisource", "degraded": True}
        return {"items": [], "engine": "static", "degraded": True}

    @staticmethod
    def _clean_and_check_online_text(raw: str, *, is_short: bool = False) -> tuple[str, bool, str]:
        cleaned = clean_online_chapter_text(raw)
        ok, reason = assess_chapter_quality(cleaned, is_short=is_short)
        if not ok and reason == "too_short" and raw:
            raw_ok, raw_reason = assess_chapter_quality(raw, is_short=is_short)
            if not raw_ok and raw_reason == "hijacked_ad":
                return cleaned, False, "hijacked_ad"
        return cleaned, ok, reason

    @staticmethod
    def _prepare_together_chapters(book_title: str, chapters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        prepared: list[dict[str, Any]] = []
        for pos, ch in enumerate(chapters, 1):
            ch_idx = int(ch.get("chapter_idx") or pos)
            raw_title = str(ch.get("title") or "").strip()
            if raw_title and raw_title != book_title and _TOGETHER_CHAPTER_HEADING_RE.match(raw_title):
                title = raw_title
            elif raw_title:
                title = f"第{ch_idx}章 {raw_title}"
            else:
                title = f"第{ch_idx}章"
            prepared.append({**ch, "title": title})
        return prepared

    async def _sync_book_companion_guarded(
        self,
        book: dict[str, Any],
        chapters: list[dict[str, Any]] | None = None,
        *,
        raw_filename: str = "",
        raw_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Sync book to companion while enforcing strict buddy-mode spoiler gate (<= user_chapter_idx only)."""
        if not self.opts.get("novel_read_companion_sync", True):
            return book
        source_chapters = (
            chapters if chapters is not None else self.store.list_chapters(book["book_id"], include_content=True)
        )
        populated = [ch for ch in source_chapters if (ch.get("content") or "").strip()]

        effective_filename = raw_filename
        effective_bytes = raw_bytes
        if book.get("mode") == "buddy":
            user_idx = int(book.get("user_chapter_idx") or 0)
            effective_filename = ""
            effective_bytes = None
            if user_idx <= 0:
                # 共读模式 0 进度：严禁向 NovelLibrary 写入假 1 章占位书或超前正文，待主人首次同步进度 >= 1 再建书关联
                return book
            populated = [ch for ch in populated if int(ch.get("chapter_idx") or 0) <= user_idx]
            if not populated:
                return book
        elif not populated:
            return book

        sync_chapters = (
            populated
            if self._is_true_short_book(book) or (effective_bytes and effective_filename)
            else self._prepare_together_chapters(str(book.get("title") or ""), populated)
        )

        try:
            sync_ref = await sync_book_to_companion(
                self.context,
                self._owner_umo(),
                book=book,
                chapters=sync_chapters,
                raw_filename=effective_filename,
                raw_bytes=effective_bytes,
            )
            if sync_ref:
                if sync_ref.get("synced") and sync_ref.get("together_book_id"):
                    sync_ref = {
                        **sync_ref,
                        "synced_max_chapter_idx": max(int(ch.get("chapter_idx") or 0) for ch in sync_chapters),
                        "synced_chapter_count": len(sync_chapters),
                    }
                book = self.store.update_book(book["book_id"], companion_ref=sync_ref) or book
        except Exception as exc:
            logger.debug("Book companion sync degraded (%s)", type(exc).__name__)
        return book

    async def _ensure_buddy_companion_synced(self, book: dict[str, Any]) -> dict[str, Any]:
        """Keep Together NovelLibrary aligned with allowed spoiler boundary as buddy progress advances."""
        if not book or not self.opts.get("novel_read_companion_sync", True):
            return book
        if self._is_true_short_book(book):
            return book
        ref = book.get("companion_ref") or {}
        if book.get("mode") == "buddy":
            user_idx = int(book.get("user_chapter_idx") or 0)
            if user_idx <= 0:
                if ref.get("together_book_id"):
                    book = self.store.update_book(book["book_id"], companion_ref={}) or book
                return book
            synced_max = int(ref.get("synced_max_chapter_idx") or 0)
            if not ref.get("together_book_id") or synced_max != user_idx:
                return await self._sync_book_companion_guarded(book)
            return book
        total = int(book.get("total_chapters") or 0)
        synced_max = int(ref.get("synced_max_chapter_idx") or 0)
        if not ref.get("together_book_id") or (synced_max > 0 and synced_max < total):
            return await self._sync_book_companion_guarded(book)
        return book

    async def _sync_online_book_companion_safe(self, book: dict[str, Any]) -> dict[str, Any]:
        return await self._sync_book_companion_guarded(book)

    async def import_online_book(
        self,
        *,
        title: str,
        author: str = "",
        book_url: str,
        source_url: str = "",
        source_name: str = "",
        engine: str = "static",
        mode: str = "solo",
        kind: str = "",
        famous: bool | None = None,
        catalog_key: str = "",
        require_short: bool = False,
    ) -> dict[str, Any]:
        used_engine = (engine or "static").strip().lower()
        if book_url.startswith(f"{WIKISOURCE_BASE_URL}/"):
            used_engine = "wikisource"

        if used_engine == "wikisource":
            try:
                async with asyncio.timeout(PREFETCH_CHAPTER_TIMEOUT):
                    ws_doc = await self.wikisource.fetch_page_text(book_url)
            except TimeoutError as exc:
                raise NetworkSourceError("网络或维基文库暂不可达，已降级（抓取超时）") from exc
            if not ws_doc or not ws_doc.get("content"):
                raise ValueError("未能从中文维基文库拉取到公版原文，请改选其他候选源。")
            cleaned, ok, reason = self._clean_and_check_online_text(ws_doc["content"], is_short=True)
            if not ok:
                desc = _QUALITY_REASON_CN.get(reason, reason)
                raise ValueError(f"维基文库页面校验未通过（{desc}），已放弃导入。")
            final_title = (title or ws_doc.get("title") or "未命名散文").strip()[:160]
            chapters = split_plain_text(cleaned, fallback_title=final_title)
            if not chapters:
                chapters = [{"chapter_idx": 1, "title": final_title, "content": cleaned}]
            total_chars = sum(len(str(c.get("content") or "")) for c in chapters)
            final_kind = self._resolve_book_kind(kind, len(chapters), total_chars)
            if require_short and final_kind != "short":
                raise ValueError("not_a_short_book")
            now_ts = self.clock()
            book = self.store.create_book_with_chapters(
                title=final_title,
                author=author,
                kind=final_kind,
                mode=mode if mode in {"solo", "buddy"} else "solo",
                status="reading",
                famous=is_famous_title(final_title) if famous is None else bool(famous),
                source_type="wikisource",
                source_meta={
                    "book_url": ws_doc["url"],
                    "source_url": source_url or WIKISOURCE_BASE_URL,
                    "source_name": source_name or "中文维基文库（公版）",
                    "wikisource_title": ws_doc["page_title"],
                    **({"catalog_key": catalog_key} if catalog_key else {}),
                },
                chapters=[
                    {
                        "chapter_idx": int(c["chapter_idx"]),
                        "title": str(c["title"]),
                        "content": str(c["content"]),
                        "fetched_at": now_ts,
                    }
                    for c in chapters
                ],
                now=now_ts,
            )
            return await self._sync_book_companion_guarded(book)

        chapters: list[dict[str, Any]] = []
        used_engine = used_engine if used_engine in {"reader", "static"} else "static"
        if used_engine == "reader":
            chapters = await self.reader.get_chapter_list(book_url, source_url)
        if not chapters and source_url:
            src = self.static_engine.get_source(source_url)
            if src is not None:
                try:
                    chapters = await self.static_engine.get_chapters(src, book_url)
                except (aiohttp.ClientError, httpx.HTTPError, TimeoutError, ConnectionError, socket.gaierror) as exc:
                    self.store.record_source_result(source_url, False, type(exc).__name__, now=self.clock())
                    self.store.record_bad_source(source_url, title, type(exc).__name__, now=self.clock())
                    raise NetworkSourceError("网络或维基文库暂不可达，已降级") from exc
                used_engine = "static"
        if not chapters:
            if source_url:
                self.store.record_source_result(source_url, False, "empty_toc", now=self.clock())
                self.store.record_bad_source(source_url, title, "empty_toc", now=self.clock())
            raise ValueError("未能拉取该书目录（书源不可达或已失效），请改选 novel_search 的下一个候选源。")

        # Pre-fetch & hard-validate Chapter 1 strictly in memory BEFORE writing anything to SQLite.
        final_kind = self._resolve_book_kind(kind, len(chapters))
        if require_short and final_kind != "short":
            raise ValueError("not_a_short_book")
        first_meta = chapters[0]
        first_idx = int(first_meta["chapter_idx"])
        first_title = str(first_meta.get("title") or f"第{first_idx}章")
        first_ch_url = str(first_meta.get("url") or "")
        first_reader_idx = int(first_meta.get("reader_index", first_idx - 1))
        raw_first, fetch_err = await self._fetch_raw_online_text(
            source_type=used_engine,
            book_url=book_url,
            source_url=source_url,
            ch_url=first_ch_url,
            reader_idx=first_reader_idx,
            timeout=PREFETCH_CHAPTER_TIMEOUT,
        )
        is_short_first = final_kind == "short" or bool(_SHORT_CHAPTER_TITLE_RE.search(first_title))
        if raw_first:
            first_cleaned, first_ok, fail_reason = self._clean_and_check_online_text(
                raw_first, is_short=is_short_first
            )
            toc_ok, toc_reason = assess_toc_and_first_chapter(
                chapters, first_cleaned or raw_first, is_short=is_short_first
            )
            if not toc_ok:
                if toc_reason in {"review_page", "truncated_toc"} or first_ok:
                    first_ok, fail_reason = False, toc_reason
        else:
            toc_ok, toc_reason = assess_toc_and_first_chapter(chapters, "", is_short=is_short_first)
            if not toc_ok and toc_reason in {"review_page", "truncated_toc"}:
                first_cleaned, first_ok, fail_reason = "", False, toc_reason
            else:
                first_cleaned, first_ok, fail_reason = "", False, fetch_err or "empty"

        if not first_ok:
            if source_url:
                self.store.record_source_result(source_url, False, fail_reason or "prefetch_failed", now=self.clock())
                self.store.record_bad_source(source_url, title, fail_reason or "prefetch_failed", now=self.clock())
            desc = _QUALITY_REASON_CN.get(fail_reason, fail_reason or "抓取失败")
            raise ValueError(
                f"该书源第1章验活失败（{desc}），已自动回滚未入库避免堆放废书；请改选 novel_search 返回的下一个候选书源重试。"
            )

        now_ts = self.clock()
        final_kind = self._resolve_book_kind(final_kind, len(chapters), len(first_cleaned))
        if require_short and final_kind != "short":
            raise ValueError("not_a_short_book")
        chapter_rows = []
        for idx_pos, ch in enumerate(chapters):
            if idx_pos == 0:
                chapter_rows.append(
                    {
                        "chapter_idx": int(ch["chapter_idx"]),
                        "title": first_title,
                        "content": first_cleaned,
                        "fetched_at": now_ts,
                    }
                )
            else:
                chapter_rows.append(
                    {
                        "chapter_idx": int(ch["chapter_idx"]),
                        "title": str(ch.get("title") or f"第{ch['chapter_idx']}章"),
                        "content": "",
                        "fetched_at": 0.0,
                    }
                )

        book = self.store.create_book_with_chapters(
            title=title,
            author=author,
            kind=final_kind,
            mode=mode if mode in {"solo", "buddy"} else "solo",
            status="reading",
            famous=is_famous_title(title) if famous is None else bool(famous),
            source_type=used_engine,
            source_meta={
                "book_url": book_url,
                "source_url": source_url,
                "source_name": source_name,
                "chapter_urls": {str(c["chapter_idx"]): c.get("url", "") for c in chapters},
                "reader_indices": {
                    str(c["chapter_idx"]): int(c.get("reader_index", c["chapter_idx"] - 1)) for c in chapters
                },
                **({"catalog_key": catalog_key} if catalog_key else {}),
            },
            chapters=chapter_rows,
            now=now_ts,
        )

        if source_url:
            self.store.record_source_result(source_url, True, "", now=now_ts)
            self.store.clear_bad_source(source_url, title, now=now_ts)

        return await self._sync_book_companion_guarded(book)

    # ───────────────────── Local & chat-inbox book import ─────────────────────

    async def import_parsed_book(
        self,
        parsed: ParsedBook,
        *,
        mode: str = "solo",
        famous: bool | None = None,
        source_type: str = "local",
        source_meta: dict[str, Any] | None = None,
        raw_filename: str = "",
        raw_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        now_ts = self.clock()
        book = self.store.create_book_with_chapters(
            title=parsed.title,
            author=parsed.author,
            kind=parsed.kind,
            mode=mode if mode in {"solo", "buddy"} else "solo",
            status="reading",
            famous=parsed.famous if famous is None else bool(famous),
            source_type=source_type,
            source_meta=source_meta or {"filename": raw_filename},
            chapters=parsed.chapters,
            now=now_ts,
        )
        return await self._sync_book_companion_guarded(
            book,
            parsed.chapters,
            raw_filename=raw_filename,
            raw_bytes=raw_bytes,
        )

    async def import_bytes(
        self,
        filename: str,
        data: bytes,
        *,
        title: str = "",
        author: str = "",
        kind: str = "",
        mode: str = "solo",
        famous: bool | None = None,
    ) -> dict[str, Any]:
        parsed = await finish_thread(
            parse_book_bytes,
            filename,
            data,
            title_override=title,
            author_override=author,
            kind_override=kind,
        )
        return await self.import_parsed_book(
            parsed,
            mode=mode,
            famous=famous,
            source_type="local",
            raw_filename=filename,
            raw_bytes=data,
        )

    def _inbox_dir(self) -> Path:
        return self.data_dir.parent / INBOX

    def resolve_inbox_attachment(self, token: str = "") -> Path | None:
        inbox = self._inbox_dir()
        if not inbox.is_dir():
            return None
        tok = (token or "").strip()
        if tok and tok.lower() != "latest":
            if not INBOX_NAME.fullmatch(tok):
                return None
            p = inbox / tok
            return p if p.is_file() and p.suffix.lower() in {".txt", ".md", ".epub"} else None
        candidates = [
            p
            for p in inbox.iterdir()
            if p.is_file()
            and INBOX_NAME.fullmatch(p.name)
            and p.suffix.lower() in {".txt", ".md", ".epub"}
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        return candidates[0]

    async def import_from_inbox(
        self,
        token: str = "latest",
        *,
        title: str = "",
        author: str = "",
        mode: str = "solo",
        kind: str = "",
    ) -> dict[str, Any]:
        path = self.resolve_inbox_attachment(token)
        if path is None:
            raise ValueError("未找到最近发送的 .txt / .md / .epub 书稿附件（附件有效期 15 分钟）")
        orig_name = read_original_name(self._inbox_dir(), path.name)
        effective_name = orig_name or path.name
        raw = await finish_thread(path.read_bytes)
        return await self.import_bytes(effective_name, raw, title=title, author=author, kind=kind, mode=mode)

    # ───────────────────── Chapter fetching (local cache -> reader -> static + quality gate) ─────────────────────

    async def _fetch_raw_online_text(
        self,
        *,
        source_type: str,
        book_url: str,
        source_url: str,
        ch_url: str,
        reader_idx: int,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        async def _do_fetch() -> tuple[str, str]:
            text = ""
            if source_type == "reader" and book_url:
                text = await self.reader.get_book_content(book_url, reader_idx, source_url)
            if not text and source_url and ch_url:
                src = self.static_engine.get_source(source_url)
                if src is not None:
                    try:
                        text = await self.static_engine.get_chapter_content(src, ch_url)
                        self.store.record_source_result(source_url, bool(text), "" if text else "empty", now=self.clock())
                    except Exception as exc:
                        self.store.record_source_result(source_url, False, type(exc).__name__, now=self.clock())
                        return "", type(exc).__name__
            return text, "" if text else "empty"

        try:
            if timeout is not None:
                async with asyncio.timeout(timeout):
                    return await _do_fetch()
            return await _do_fetch()
        except TimeoutError:
            return "", "timeout"
        except Exception as exc:
            return "", type(exc).__name__

    async def _fetch_chapter_online_checked(
        self,
        book: dict[str, Any],
        chapter_idx: int,
        *,
        timeout: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        ch = self.store.get_chapter(book["book_id"], chapter_idx)
        meta = book.get("source_meta") or {}
        source_type = str(book.get("source_type") or "")
        book_url = str(meta.get("book_url") or "")
        source_url = str(meta.get("source_url") or "")
        ch_url = str((meta.get("chapter_urls") or {}).get(str(chapter_idx)) or "")
        reader_idx = int((meta.get("reader_indices") or {}).get(str(chapter_idx), chapter_idx - 1))

        raw_text, fetch_err = await self._fetch_raw_online_text(
            source_type=source_type,
            book_url=book_url,
            source_url=source_url,
            ch_url=ch_url,
            reader_idx=reader_idx,
            timeout=timeout,
        )
        if not raw_text:
            return None, fetch_err or "empty"

        title = (ch or {}).get("title") or f"第{chapter_idx}章"
        is_short = book.get("kind") == "short" or bool(_SHORT_CHAPTER_TITLE_RE.search(str(title)))
        cleaned, ok, reason = self._clean_and_check_online_text(raw_text, is_short=is_short)
        if not ok:
            return None, reason or "too_short"

        self.store.upsert_chapters(
            book["book_id"],
            [{"chapter_idx": chapter_idx, "title": title, "content": cleaned, "fetched_at": self.clock()}],
        )
        return self.store.get_chapter(book["book_id"], chapter_idx), ""

    async def _ensure_chapter_content(self, book: dict[str, Any], chapter_idx: int) -> tuple[dict[str, Any] | None, str]:
        ch = self.store.get_chapter(book["book_id"], chapter_idx)
        if ch and (ch.get("content") or "").strip():
            if book.get("source_type") in _REFETCHABLE_SOURCE_TYPES:
                is_short = book.get("kind") == "short" or bool(_SHORT_CHAPTER_TITLE_RE.search(str(ch.get("title") or "")))
                cleaned, ok, reason = self._clean_and_check_online_text(str(ch["content"]), is_short=is_short)
                if not ok:
                    self.store.clear_chapter_content(book["book_id"], chapter_idx)
                    return None, reason
                if cleaned != ch["content"]:
                    self.store.upsert_chapters(
                        book["book_id"],
                        [{"chapter_idx": chapter_idx, "title": ch["title"], "content": cleaned, "fetched_at": self.clock()}],
                    )
                    ch = self.store.get_chapter(book["book_id"], chapter_idx)
            return ch, ""
        if book.get("source_type") not in _REFETCHABLE_SOURCE_TYPES:
            return None, "empty"
        src_url = str((book.get("source_meta") or {}).get("source_url") or "")
        if src_url and self._is_source_blocked(src_url, str(book.get("title") or "")):
            return None, "source_cooled_down"
        return await self._fetch_chapter_online_checked(book, chapter_idx)

    async def _try_switch_book_source(
        self,
        book: dict[str, Any],
        chapter_idx: int,
        *,
        broken_reason: str,
        record_old_failure: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Attempt at most one clean alternative source hot-swap with strict title/author + TOC offset alignment."""
        if book.get("source_type") not in _REFETCHABLE_SOURCE_TYPES:
            return book, None
        meta = dict(book.get("source_meta") or {})
        old_source_url = str(meta.get("source_url") or "")
        old_book_url = str(meta.get("book_url") or "")
        title = str(book.get("title") or "")
        author = str(book.get("author") or "")
        if old_source_url and record_old_failure:
            self.store.record_source_result(old_source_url, False, broken_reason, now=self.clock())
            self.store.record_bad_source(old_source_url, title, broken_reason, now=self.clock())

        candidates: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(10.0):
                candidates = await self.reader.search_book(title, limit=28)
        except Exception:
            candidates = []
        filtered = self._pick_matching_candidates(
            candidates,
            title=title,
            author=author,
            exclude_source_url=old_source_url,
            exclude_book_url=old_book_url,
            strict=True,
        )
        if not filtered:
            try:
                static_cands = await self.static_engine.search(
                    title,
                    limit=6,
                    health_check=lambda url: self._is_source_blocked(url, title),
                    record_health=lambda url, ok, err: self.store.record_source_result(url, ok, err, now=self.clock()),
                )
            except Exception:
                static_cands = []
            filtered = self._pick_matching_candidates(
                static_cands,
                title=title,
                author=author,
                exclude_source_url=old_source_url,
                exclude_book_url=old_book_url,
                strict=True,
            )

        existing_rows = self.store.list_chapters(book["book_id"], include_content=False)
        existing_map: dict[int, str] = {int(r["chapter_idx"]): str(r.get("title") or "") for r in existing_rows}

        for cand in filtered[:3]:
            cand_engine = str(cand.get("engine") or "reader")
            cand_book_url = str(cand.get("book_url") or "")
            cand_src_url = str(cand.get("source_url") or "")
            cand_src_name = str(cand.get("source_name") or "")
            try:
                async with asyncio.timeout(TOC_FETCH_TIMEOUT):
                    if cand_engine == "reader":
                        new_chapters = await self.reader.get_chapter_list(cand_book_url, cand_src_url)
                    else:
                        src_obj = self.static_engine.get_source(cand_src_url)
                        new_chapters = await self.static_engine.get_chapters(src_obj, cand_book_url) if src_obj else []
            except Exception:
                new_chapters = []
            if not new_chapters:
                if cand_src_url:
                    self.store.record_bad_source(cand_src_url, title, "empty_toc", now=self.clock())
                continue

            aligned = _align_toc_offset(existing_map, chapter_idx, new_chapters)
            if aligned is None:
                logger.info("换源目录无法可靠对齐，跳过候选源 %s（《%s》第%d章）", cand_src_name or cand_src_url, title, chapter_idx)
                continue
            chosen_entry, offset = aligned

            cand_reader_idx = int(chosen_entry.get("reader_index", int(chosen_entry["chapter_idx"]) - 1))
            cand_ch_url = str(chosen_entry.get("url") or "")
            raw_text, fetch_err = await self._fetch_raw_online_text(
                source_type=cand_engine,
                book_url=cand_book_url,
                source_url=cand_src_url,
                ch_url=cand_ch_url,
                reader_idx=cand_reader_idx,
                timeout=PREFETCH_CHAPTER_TIMEOUT,
            )
            ch_title = str(chosen_entry.get("title") or existing_map.get(chapter_idx) or f"第{chapter_idx}章")
            is_short = book.get("kind") == "short" or bool(_SHORT_CHAPTER_TITLE_RE.search(ch_title))
            cleaned, ok, reason = self._clean_and_check_online_text(raw_text, is_short=is_short)
            if not ok:
                if cand_src_url:
                    self.store.record_bad_source(cand_src_url, title, reason or fetch_err or "bad_alt", now=self.clock())
                continue

            # Map new TOC indices into canonical chapter_idx coordinates via verified offset (preserving < chapter_idx).
            mapped_urls: dict[str, str] = {}
            mapped_reader_indices: dict[str, int] = {}
            old_urls = meta.get("chapter_urls") or {}
            old_ridx = meta.get("reader_indices") or {}
            for keep_i in range(1, chapter_idx):
                if str(keep_i) in old_urls:
                    mapped_urls[str(keep_i)] = str(old_urls[str(keep_i)])
                if str(keep_i) in old_ridx:
                    mapped_reader_indices[str(keep_i)] = int(old_ridx[str(keep_i)])

            now_ts = self.clock()
            aligned_toc_rows: list[dict[str, Any]] = []
            for c in new_chapters:
                canonical_idx = int(c["chapter_idx"]) - offset
                if canonical_idx < chapter_idx:
                    continue
                mapped_urls[str(canonical_idx)] = str(c.get("url") or "")
                mapped_reader_indices[str(canonical_idx)] = int(c.get("reader_index", int(c["chapter_idx"]) - 1))
                if canonical_idx == chapter_idx:
                    aligned_toc_rows.append(
                        {
                            "chapter_idx": canonical_idx,
                            "title": ch_title,
                            "content": cleaned,
                            "fetched_at": now_ts,
                        }
                    )
                else:
                    aligned_toc_rows.append(
                        {
                            "chapter_idx": canonical_idx,
                            "title": str(c.get("title") or f"第{canonical_idx}章"),
                            "content": "",
                            "fetched_at": 0.0,
                        }
                    )

            new_meta = dict(meta)
            new_meta.update(
                {
                    "book_url": cand_book_url,
                    "source_url": cand_src_url,
                    "source_name": cand_src_name,
                    "chapter_urls": mapped_urls,
                    "reader_indices": mapped_reader_indices,
                    "toc_offset": offset,
                }
            )
            updated_book = self.store.apply_source_switch_atomic(
                book["book_id"],
                source_type=cand_engine if cand_engine in _REFETCHABLE_SOURCE_TYPES else book["source_type"],
                source_meta=new_meta,
                from_chapter_idx=chapter_idx,
                new_chapters=aligned_toc_rows,
                now=now_ts,
            )
            if not updated_book:
                return book, None
            if cand_src_url:
                self.store.record_source_result(cand_src_url, True, "", now=now_ts)
                self.store.clear_bad_source(cand_src_url, title, now=now_ts)
            logger.info("已为《%s》第%d章自动换源（offset=%+d）-> %s", title, chapter_idx, offset, cand_src_name or cand_src_url)
            return updated_book, self.store.get_chapter(book["book_id"], chapter_idx)

        return book, None

    # ───────────────────── Core reading step (novel + buddy cap + short) ─────────────────────

    def _allowed_next_chapters(self, book: dict[str, Any], max_chapters: int) -> list[int]:
        cur = int(book.get("reader_chapter_idx") or 0)
        total = int(book.get("total_chapters") or 0)
        if cur >= total:
            return []
        upper = total
        if book.get("mode") == "buddy":
            # Hard constraint: buddy mode allows sneaking at most +1 chapter ahead of user!
            user_idx = int(book.get("user_chapter_idx") or 0)
            upper = min(upper, user_idx + 1)
        if cur >= upper:
            return []
        end = min(upper, cur + max(1, min(3, int(max_chapters))))
        return list(range(cur + 1, end + 1))

    def _focus_busy_result(self, *, book_id: str | None = None) -> dict[str, Any]:
        info = focus_lease.peek()
        owner = info.get("owner") or ("novel_read" if self.lock.locked() else "")
        label = info.get("label") or ("看小说" if self.lock.locked() else owner or "别的事")
        reason = f"focus_busy:{owner}" if owner else "focus_rest"
        payload: dict[str, Any] = {
            "read_chapters": 0,
            "reason": reason,
            "focus_busy": True,
            "focus_owner": owner,
            "focus_label": label,
        }
        if book_id is not None:
            payload["book_id"] = book_id
        return payload

    async def read_novel_step(
        self,
        book_id: str,
        *,
        max_chapters: int | None = None,
        bypass_rest: bool = True,
        lease_ttl: float = 300.0,
    ) -> dict[str, Any]:
        """Advance a reading book by 1..3 chapters under self.lock and process-wide focus_lease."""
        if not self.enabled:
            return {"book_id": book_id, "read_chapters": 0, "disabled": True, "reason": "disabled"}
        if self.lock.locked():
            return self._focus_busy_result(book_id=book_id)
        async with self.lock:
            book = self.store.get_book(book_id)
            if not book:
                raise ValueError("书籍不存在")
            lease_token = await focus_lease.try_acquire(
                "novel_read", "看小说", ttl=lease_ttl, bypass_rest=bypass_rest,
            )
            if lease_token is None:
                return self._focus_busy_result(book_id=book_id)
            committed_counter = [0]
            read_count = 0
            try:
                step = await self._read_novel_step_locked(
                    book_id,
                    max_chapters=max_chapters,
                    lease_token=lease_token,
                    lease_ttl=lease_ttl,
                    committed_counter=committed_counter,
                )
                read_count = int(step.get("read_chapters") or 0)
                return step
            finally:
                committed = max(read_count, committed_counter[0])
                await focus_lease.release(lease_token, skip_rest=(committed <= 0))

    async def _read_novel_step_locked(
        self,
        book_id: str,
        *,
        max_chapters: int | None = None,
        lease_token: str | None = None,
        lease_ttl: float = 360.0,
        committed_counter: list[int] | None = None,
    ) -> dict[str, Any]:
        book = self.store.get_book(book_id)
        if not book:
            raise ValueError("书籍不存在")
        if book["status"] != "reading":
            return {"book_id": book_id, "read_chapters": 0, "reason": f"status={book['status']}"}

        if self._is_true_short_book(book):
            total = max(1, int(book.get("total_chapters") or 1))
            cur = int(book.get("reader_chapter_idx") or 0)
            if cur >= total:
                return {"book_id": book_id, "read_chapters": 0, "reason": "no_more_chapters"}
            remaining = total - cur
            fits_cap = max_chapters is None or remaining <= max(1, int(max_chapters))
            if book.get("mode") == "buddy":
                user_idx = int(book.get("user_chapter_idx") or 0)
                if cur >= user_idx + 1:
                    return {"book_id": book_id, "read_chapters": 0, "reason": "buddy_sneak_cap"}
                # Multi-chapter short book in buddy mode must NOT bypass +1 sneak cap or max_chapters!
                if cur == 0 and total <= user_idx + 1 and fits_cap:
                    return await self._read_short_book_locked(
                        book,
                        lease_token=lease_token,
                        lease_ttl=lease_ttl,
                        committed_counter=committed_counter,
                    )
            elif cur == 0 and fits_cap:
                return await self._read_short_book_locked(
                    book,
                    lease_token=lease_token,
                    lease_ttl=lease_ttl,
                    committed_counter=committed_counter,
                )

        cap = max_chapters if max_chapters is not None else int(self.opts.get("novel_read_chapters_per_tick", 2))
        targets = self._allowed_next_chapters(book, cap)
        if not targets:
            reason = "buddy_sneak_cap" if book.get("mode") == "buddy" and book["reader_chapter_idx"] < book["total_chapters"] else "no_more_chapters"
            return {"book_id": book_id, "read_chapters": 0, "reason": reason}

        committed_chapters = 0
        chars_sent = 0
        share_event: dict[str, Any] | None = None
        new_notes: list[dict[str, Any]] = []
        switched_this_step = False
        source_switched = False
        stop_reason = ""

        try:
            for ch_idx in targets:
                if lease_token:
                    if not await focus_lease.renew(lease_token, ttl=lease_ttl):
                        logger.info("小说阅读专注租约已失租，提前结束本轮阅读")
                        stop_reason = "focus_lease_lost"
                        break
                ch, ch_err = await self._ensure_chapter_content(book, ch_idx)
                if not ch or not (ch.get("content") or "").strip():
                    if book.get("source_type") in _REFETCHABLE_SOURCE_TYPES and not switched_this_step:
                        switched_this_step = True
                        book, ch = await self._try_switch_book_source(
                            book,
                            ch_idx,
                            broken_reason=ch_err or "chapter_fetch_failed",
                            record_old_failure=(ch_err != "source_cooled_down"),
                        )
                        if ch and (ch.get("content") or "").strip():
                            source_switched = True
                        else:
                            stop_reason = f"source_broken:{ch_err or 'fetch_failed'}"
                            break
                    else:
                        if book.get("source_type") in _REFETCHABLE_SOURCE_TYPES:
                            src_url = str((book.get("source_meta") or {}).get("source_url") or "")
                            if src_url and ch_err != "source_cooled_down":
                                self.store.record_bad_source(src_url, book["title"], ch_err or "fetch_failed", now=self.clock())
                            stop_reason = f"source_broken:{ch_err or 'fetch_failed'}"
                        break

                remaining_budget = MAX_CHARS_PER_TICK - chars_sent
                if remaining_budget <= 200:
                    break

                parsed: dict[str, Any] | None = None
                excerpt_len = 0
                while True:
                    content = str(ch["content"])
                    excerpt = content[:remaining_budget]
                    excerpt_len = len(excerpt)
                    prev_notes = [n["note_text"] for n in reversed(self.store.list_notes(book_id, limit=3))]
                    prompt = chapter_note_prompt(
                        title=book["title"],
                        author=book["author"],
                        chapter_idx=ch_idx,
                        chapter_title=ch["title"],
                        chapter_text=excerpt,
                        prev_impression=book.get("impression_text", ""),
                        prev_notes=prev_notes,
                    )
                    parsed = await self._ask_llm(
                        prompt,
                        purpose="NOVEL_CHAPTER_NOTE",
                        reasoning_effort="low",
                        parse=parse_chapter_note_response,
                        max_tokens=300,
                    )
                    if not parsed:
                        break
                    if parsed.get("source_broken"):
                        if lease_token and not await focus_lease.renew(lease_token, ttl=lease_ttl):
                            logger.info("小说阅读专注租约已失租，停止换源并退出")
                            stop_reason = "focus_lease_lost"
                            parsed = None
                            break
                        broken_reason = str(parsed.get("broken_reason") or "llm_source_broken")
                        if book.get("source_type") in _REFETCHABLE_SOURCE_TYPES:
                            self.store.clear_chapter_content(book_id, ch_idx)
                            if not switched_this_step:
                                switched_this_step = True
                                book, alt_ch = await self._try_switch_book_source(
                                    book, ch_idx, broken_reason=broken_reason
                                )
                                if alt_ch and (alt_ch.get("content") or "").strip():
                                    source_switched = True
                                    ch = alt_ch
                                    continue
                                stop_reason = f"source_broken:{broken_reason}"
                            else:
                                src_url = str((book.get("source_meta") or {}).get("source_url") or "")
                                if src_url:
                                    self.store.record_bad_source(src_url, book["title"], broken_reason, now=self.clock())
                                stop_reason = f"source_broken:{broken_reason}"
                        else:
                            # Local / wikisource / seed text is authoritative and cannot be re-fetched: NEVER clear it!
                            stop_reason = f"source_broken:{broken_reason}"
                        parsed = None
                        break
                    break

                if not parsed:
                    break
                if lease_token:
                    if not await focus_lease.renew(lease_token, ttl=lease_ttl):
                        logger.info("小说阅读专注租约已失租，放弃写入第%d章并退出", ch_idx)
                        stop_reason = "focus_lease_lost"
                        break
                chars_sent += excerpt_len

                # Re-verify latest book state right before committing progress (guards concurrent mode/status edits).
                latest = self.store.get_book(book_id)
                if not latest or latest["status"] != "reading":
                    break
                if latest.get("mode") == "buddy" and ch_idx > int(latest.get("user_chapter_idx") or 0) + 1:
                    book = latest
                    break
                book = latest

                new_favor = int(book.get("favor_score") or 0) + int(parsed["favor_delta"])
                finished_now = ch_idx >= int(book.get("total_chapters") or 0)
                is_true_short = self._is_true_short_book(book)
                updated_book, note = self.store.commit_chapter_progress(
                    book_id=book_id,
                    chapter_idx=ch_idx,
                    chapter_title=ch["title"],
                    note_text=parsed["note"],
                    favor_delta=parsed["favor_delta"],
                    new_favor_score=new_favor,
                    finished=finished_now,
                    daily_day=self._today_key(),
                    daily_delta=1,
                    weekly_week=self._week_key() if (finished_now and is_true_short) else "",
                    weekly_short_delta=1 if (finished_now and is_true_short) else 0,
                    now=self.clock(),
                )
                new_notes.append(note)
                book = updated_book or book
                committed_chapters += 1
                if committed_counter is not None:
                    committed_counter[0] += 1

                if finished_now:
                    share_event = {
                        "kind": "finished",
                        "chapter_idx": ch_idx,
                        "note": parsed["note"],
                        "spike_reason": "读完",
                    }

                if lease_token:
                    if not await focus_lease.renew(lease_token, ttl=lease_ttl):
                        logger.info("小说阅读专注租约已失租，已提交第%d章后提前收尾", ch_idx)
                        stop_reason = "focus_lease_lost"
                        break

                # Every 5 chapters: compress overall impression (<=200 chars) using medium effort
                if ch_idx % 5 == 0:
                    recent_five = list(reversed(self.store.list_notes(book_id, limit=5)))
                    imp = await self._ask_llm(
                        impression_compress_prompt(
                            title=book["title"],
                            author=book["author"],
                            chapter_idx=ch_idx,
                            prev_impression=book.get("impression_text", ""),
                            recent_notes=recent_five,
                        ),
                        purpose="NOVEL_IMPRESSION",
                        reasoning_effort="medium",
                        max_tokens=320,
                    )
                    if isinstance(imp, str) and imp.strip():
                        if lease_token and not await focus_lease.renew(lease_token, ttl=lease_ttl):
                            logger.info("小说阅读专注租约已失租，放弃写入阶段总印象")
                            stop_reason = "focus_lease_lost"
                            break
                        latest_imp = self.store.get_book(book_id)
                        if latest_imp:
                            book = self.store.update_book(
                                book_id,
                                impression_text=imp.strip()[:200],
                                impression_chapter_idx=ch_idx,
                            ) or latest_imp

                await self._record_chapter_findings(book, ch_idx, parsed, finished_now=finished_now)

                if finished_now:
                    break

                # Check spike trigger
                if abs(parsed["favor_delta"]) >= 1 and parsed.get("spike_reason"):
                    share_event = {
                        "kind": "spike",
                        "chapter_idx": ch_idx,
                        "note": parsed["note"],
                        "spike_reason": parsed["spike_reason"],
                    }

                # Check auto-shelve (drop) rule: 3 consecutive -1 OR favor_score <= -3
                recent_deltas = self.store.recent_favor_deltas(book_id, limit=3)
                if new_favor <= -3 or (len(recent_deltas) >= 3 and all(d == -1 for d in recent_deltas[:3])):
                    drop_note_text = await self._ask_llm(
                        drop_book_prompt(
                            title=book["title"],
                            chapter_idx=ch_idx,
                            favor_score=new_favor,
                            recent_notes=[n["note_text"] for n in reversed(self.store.list_notes(book_id, limit=3))],
                        ),
                        purpose="NOVEL_DROP",
                        reasoning_effort="low",
                        max_tokens=150,
                    )
                    final_drop = (drop_note_text or "").strip()[:160] or f"追到第{ch_idx}章实在有点劝退，先搁置了。"
                    if lease_token and not await focus_lease.renew(lease_token, ttl=lease_ttl):
                        logger.info("小说阅读专注租约已失租，放弃写入弃坑状态")
                        stop_reason = "focus_lease_lost"
                        break
                    book = self.store.commit_drop_shelve(
                        book_id=book_id,
                        chapter_idx=ch_idx,
                        note_text=final_drop,
                        now=self.clock(),
                    ) or book
                    share_event = {
                        "kind": "shelved",
                        "chapter_idx": ch_idx,
                        "note": final_drop,
                        "spike_reason": "弃坑",
                    }
                    break
        finally:
            pass

        if committed_chapters > 0 and share_event and stop_reason != "focus_lease_lost":
            # Never overwrite owner's Together bookmark from background robot reading!
            await self._maybe_share(book, share_event)

        result: dict[str, Any] = {
            "book_id": book_id,
            "read_chapters": committed_chapters,
            "reader_chapter_idx": int(book.get("reader_chapter_idx") or 0),
            "status": book["status"],
            "favor_score": int(book.get("favor_score") or 0),
            "chars_sent": chars_sent,
            "notes_added": len(new_notes),
        }
        if source_switched:
            result["source_switched"] = True
        if stop_reason:
            result["reason"] = stop_reason
        return result

    def _surf_journal(self):
        return (
            getattr(self.services, "surf_journal", None)
            or getattr(getattr(self.plugin, "share_gate", None), "surf_journal", None)
        )

    async def _revoke_buddy_journal_spoilers(self, book: dict[str, Any]) -> int:
        if not book or book.get("mode") != "buddy":
            return 0
        cap = int(book.get("user_chapter_idx") or 0)
        bid = str(book.get("book_id") or "")
        revoked = 0
        journal = self._surf_journal()
        if journal is not None and callable(getattr(journal, "revoke_novel_ahead", None)):
            try:
                revoked += int(await finish_thread(journal.revoke_novel_ahead, book["title"], cap, book_id=bid) or 0)
            except Exception as exc:
                logger.debug("Buddy surf journal revoke skipped (%s)", type(exc).__name__)
        try:
            revoked += int(await archive_novel_highlights_ahead(
                self.context,
                book_title=book["title"],
                max_chapter_idx=cap,
                book_id=bid,
            ) or 0)
        except Exception as exc:
            logger.debug("Buddy highlight archive skipped (%s)", type(exc).__name__)
        return revoked

    async def _record_chapter_findings(
        self,
        book: dict[str, Any],
        ch_idx: int,
        parsed: dict[str, Any],
        *,
        finished_now: bool = False,
    ) -> None:
        """Write notable long-novel chapter insights to surf_journal and `media:surf` highlight slot."""
        favor_delta = int(parsed.get("favor_delta") or 0)
        spike_reason = str(parsed.get("spike_reason") or "").strip()
        note_text = str(parsed.get("note") or "").strip()
        if not note_text:
            return
        async with self._get_buddy_state_lock():
            store = getattr(self, "store", None)
            latest = store.get_book(book["book_id"]) if store is not None else book
            if not latest:
                return
            if latest.get("mode") == "buddy" and ch_idx > int(latest.get("user_chapter_idx") or 0):
                return
            if favor_delta >= 1 or finished_now or spike_reason:
                journal = self._surf_journal()
                if journal is not None:
                    try:
                        await finish_thread(
                            journal.record,
                            "novel",
                            latest["title"],
                            f"第{ch_idx}章：{note_text}",
                            score=8.5 if (spike_reason or finished_now) else 7.5,
                            mood_tag="完结" if finished_now else ("追书高光" if spike_reason else "追书"),
                            book_title=latest["title"],
                            chapter_idx=ch_idx,
                            book_id=latest["book_id"],
                        )
                    except Exception as exc:
                        logger.debug("Long novel surf journal skipped (%s)", type(exc).__name__)
            if favor_delta >= 1 and (bool(spike_reason) or finished_now):
                content = format_highlight("[追书高光]", f"{latest['title']} 第{ch_idx}章", note_text, max_chars=90)
                if content:
                    try:
                        await archive_highlights(self.context)
                        await record_highlight(
                            self.context,
                            source="media:surf",
                            memory_id=f"media_surf_novel_{latest['book_id']}_ch{ch_idx}",
                            content=content,
                            importance=0.45,
                            tags=["novel", "reading", "surf", "persona_life"],
                            metadata={
                                "platform": "novel",
                                "book_id": latest["book_id"],
                                "book_title": latest["title"],
                                "title": latest["title"],
                                "chapter_idx": ch_idx,
                                "favor_delta": favor_delta,
                            },
                        )
                    except Exception as exc:
                        logger.debug("Long novel highlight skipped (%s)", type(exc).__name__)

    async def _collect_short_book_text_locked(
        self,
        book: dict[str, Any],
        *,
        allow_switch: bool = True,
    ) -> tuple[dict[str, Any], str, int, str, bool]:
        """Ensure EVERY chapter of a short book is fetched & quality-verified before settling."""
        book_id = book["book_id"]
        switched = False
        is_online = book.get("source_type") in _REFETCHABLE_SOURCE_TYPES

        if not is_online:
            chapters = self.store.list_chapters(book_id, include_content=True)
            total = max(1, int(book.get("total_chapters") or len(chapters) or 1))
            by_idx = {int(c["chapter_idx"]): str(c.get("content") or "").strip() for c in chapters}
            parts = [by_idx.get(i, "") for i in range(1, total + 1)]
            if any(not p for p in parts):
                return book, "", total, "empty_short", False
            return book, "\n\n".join(parts).strip(), total, "", False

        # Online short book: fetch & hard-clean EVERY chapter 1..total; fail-closed if any chapter is missing/broken.
        attempt_switch = allow_switch
        while True:
            total = max(1, int(book.get("total_chapters") or 1))
            parts: list[str] = []
            failed_idx: int | None = None
            failed_err = ""
            for idx in range(1, total + 1):
                ch, ch_err = await self._ensure_chapter_content(book, idx)
                if not ch or not (ch.get("content") or "").strip():
                    failed_idx = idx
                    failed_err = ch_err or "chapter_fetch_failed"
                    break
                parts.append(str(ch["content"]).strip())

            if failed_idx is None and len(parts) == total:
                return book, "\n\n".join(parts).strip(), total, "", switched

            if attempt_switch and failed_idx is not None:
                attempt_switch = False
                book, alt_ch = await self._try_switch_book_source(
                    book,
                    failed_idx,
                    broken_reason=failed_err,
                    record_old_failure=(failed_err != "source_cooled_down"),
                )
                if alt_ch and (alt_ch.get("content") or "").strip():
                    switched = True
                    continue
                return book, "", total, f"source_broken:{failed_err}", switched

            src_url = str((book.get("source_meta") or {}).get("source_url") or "")
            if src_url and failed_err != "source_cooled_down":
                self.store.record_bad_source(src_url, book["title"], failed_err or "incomplete_short", now=self.clock())
            return book, "", total, f"source_broken:{failed_err or 'incomplete_short'}", switched

    async def _read_short_book_locked(
        self,
        book: dict[str, Any],
        *,
        lease_token: str | None = None,
        lease_ttl: float = 360.0,
        committed_counter: list[int] | None = None,
    ) -> dict[str, Any]:
        """Read a short essay/story in one go, save note + quote, write compliant <=65-char highlight (no body!)."""
        book_id = book["book_id"]
        initial_total = max(1, int(book.get("total_chapters") or 1))
        if book.get("mode") == "buddy":
            user_idx = int(book.get("user_chapter_idx") or 0)
            if int(book.get("reader_chapter_idx") or 0) >= user_idx + 1 or initial_total > user_idx + 1:
                return {"book_id": book_id, "read_chapters": 0, "reason": "buddy_sneak_cap"}

        book, full_text, total, load_err, switched_this_step = await self._collect_short_book_text_locked(
            book, allow_switch=True
        )
        if load_err or not full_text:
            return {"book_id": book_id, "read_chapters": 0, "reason": load_err or "empty_short"}
        if book.get("mode") == "buddy":
            user_idx = int(book.get("user_chapter_idx") or 0)
            if int(book.get("reader_chapter_idx") or 0) >= user_idx + 1 or total > user_idx + 1:
                return {"book_id": book_id, "read_chapters": 0, "reason": "buddy_sneak_cap"}

        excerpt = full_text[:MAX_CHARS_PER_TICK]
        if lease_token:
            if not await focus_lease.renew(lease_token, ttl=lease_ttl):
                logger.info("短篇阅读专注租约已失租，提前取消本篇阅读")
                return {"book_id": book_id, "read_chapters": 0, "reason": "focus_lease_lost"}
        parsed = await self._ask_llm(
            short_essay_prompt(title=book["title"], author=book["author"], text=excerpt),
            purpose="NOVEL_SHORT_READ",
            reasoning_effort="low",
            parse=parse_short_essay_response,
            max_tokens=300,
        )
        if not parsed:
            return {"book_id": book_id, "read_chapters": 0, "reason": "llm_unavailable"}
        if parsed.get("source_broken"):
            if lease_token and not await focus_lease.renew(lease_token, ttl=lease_ttl):
                logger.info("短篇阅读专注租约已失租，停止换源并退出")
                return {"book_id": book_id, "read_chapters": 0, "reason": "focus_lease_lost"}
            broken_reason = str(parsed.get("broken_reason") or "llm_source_broken")
            if book.get("source_type") in _REFETCHABLE_SOURCE_TYPES:
                for clear_i in range(1, total + 1):
                    self.store.clear_chapter_content(book_id, clear_i)
                if not switched_this_step:
                    book, alt_ch = await self._try_switch_book_source(book, 1, broken_reason=broken_reason)
                    if alt_ch and (alt_ch.get("content") or "").strip():
                        book, retry_text, total, retry_err, _ = await self._collect_short_book_text_locked(
                            book, allow_switch=False
                        )
                        if not retry_err and retry_text:
                            retry = await self._ask_llm(
                                short_essay_prompt(
                                    title=book["title"],
                                    author=book["author"],
                                    text=retry_text[:MAX_CHARS_PER_TICK],
                                ),
                                purpose="NOVEL_SHORT_READ",
                                reasoning_effort="low",
                                parse=parse_short_essay_response,
                                max_tokens=300,
                            )
                            if retry and not retry.get("source_broken"):
                                parsed = retry
                            else:
                                return {"book_id": book_id, "read_chapters": 0, "reason": f"source_broken:{broken_reason}"}
                        else:
                            return {"book_id": book_id, "read_chapters": 0, "reason": retry_err or f"source_broken:{broken_reason}"}
                    else:
                        return {"book_id": book_id, "read_chapters": 0, "reason": f"source_broken:{broken_reason}"}
                else:
                    src_url = str((book.get("source_meta") or {}).get("source_url") or "")
                    if src_url:
                        self.store.record_bad_source(src_url, book["title"], broken_reason, now=self.clock())
                    return {"book_id": book_id, "read_chapters": 0, "reason": f"source_broken:{broken_reason}"}
            else:
                # Never clear local / wikisource / seed text!
                return {"book_id": book_id, "read_chapters": 0, "reason": f"source_broken:{broken_reason}"}

        # Re-verify lease & latest DB state before committing
        if lease_token:
            if not await focus_lease.renew(lease_token, ttl=lease_ttl):
                logger.info("短篇阅读专注租约已失租，放弃写入并退出")
                return {"book_id": book_id, "read_chapters": 0, "reason": "focus_lease_lost"}
        latest = self.store.get_book(book_id)
        if not latest or latest["status"] != "reading":
            return {"book_id": book_id, "read_chapters": 0, "reason": "status_changed"}
        if latest.get("mode") == "buddy" and total > int(latest.get("user_chapter_idx") or 0) + 1:
            return {"book_id": book_id, "read_chapters": 0, "reason": "buddy_sneak_cap"}
        book = latest

        updated_book, _ = self.store.commit_chapter_progress(
            book_id=book_id,
            chapter_idx=total,
            chapter_title=book["title"],
            note_text=parsed["note"],
            quote_text=parsed.get("quote", ""),
            favor_delta=1,
            new_favor_score=int(book.get("favor_score") or 0) + 1,
            finished=True,
            impression_text=parsed["note"][:200],
            impression_chapter_idx=total,
            weekly_week=self._week_key(),
            weekly_short_delta=1,
            now=self.clock(),
        )
        book = updated_book or book
        if committed_counter is not None:
            committed_counter[0] += total

        # Never write long-term memory highlights or afterglow when buddy mode sneaked ahead of owner!
        async with self._get_buddy_state_lock():
            latest_after = self.store.get_book(book_id)
            if latest_after is not None:
                book = latest_after
            buddy_sneaked = (
                latest_after is None
                or (book.get("mode") == "buddy" and int(book.get("user_chapter_idx") or 0) < total)
            )
            if not buddy_sneaked:
                journal = self._surf_journal()
                if journal is not None:
                    try:
                        await finish_thread(
                            journal.record, "novel", book["title"], parsed["note"],
                            score=8.0, mood_tag="短篇",
                            book_title=book["title"], chapter_idx=total,
                            book_id=book_id,
                        )
                    except Exception as exc:
                        logger.debug("Short reading surf journal skipped (%s)", type(exc).__name__)
                highlight_text = format_highlight("[短篇读后感]", book["title"], parsed["note"], max_chars=90)
                if highlight_text:
                    try:
                        await archive_highlights(self.context)
                        wrote = await record_highlight(
                            self.context,
                            source="media:surf",
                            memory_id=f"media_surf_novel_short_{book_id}",
                            content=highlight_text,
                            importance=0.45,
                            tags=["novel", "reading", "short_essay", "surf", "persona_life"],
                            metadata={
                                "platform": "novel",
                                "book_id": book_id,
                                "book_title": book["title"],
                                "title": book["title"],
                                "author": book["author"],
                                "chapter_idx": total,
                                "quote": parsed.get("quote", "")[:160],
                            },
                        )
                        if not wrote:
                            logger.warning(
                                "短篇阅读高光未写入 (book_id=%s, len=%d)",
                                book_id,
                                len(highlight_text),
                            )
                    except Exception as exc:
                        logger.debug("Short reading highlight skipped (%s)", type(exc).__name__)

        if not buddy_sneaked:
            if not lease_token or await focus_lease.renew(lease_token, ttl=lease_ttl):
                await self._maybe_share(
                    book,
                    {"kind": "finished", "chapter_idx": total, "note": parsed["note"], "quote": parsed.get("quote", "")},
                )
            else:
                logger.info("短篇阅读专注租约已失租，跳过主动分享")
        return {
            "book_id": book_id,
            "read_chapters": total,
            "status": "finished",
            "note": "" if buddy_sneaked else parsed["note"],
            "quote": "" if buddy_sneaked else parsed.get("quote", ""),
            **({"spoiler_guarded": True} if buddy_sneaked else {}),
        }

    async def _discover_and_read_classic_locked(
        self,
        now: datetime | None = None,
        *,
        short_only: bool = False,
        lease_token: str | None = None,
        lease_ttl: float = 360.0,
        committed_counter: list[int] | None = None,
    ) -> dict[str, Any] | None:
        """Proactively discover an unread modern essay or classic book (Wikisource -> Reader -> Offline seed)."""
        local_counter = committed_counter if committed_counter is not None else [0]
        candidates = self._rank_discovery_catalog(now=now, unread_only=True, short_only=short_only)
        for entry in candidates[:3]:
            key = str(entry["key"])
            title = str(entry["title"])
            author = str(entry["author"])
            raw_kind = str(entry.get("kind") or "essay")
            kind = "short" if raw_kind in {"essay", "short"} else "novel"
            if short_only and kind != "short":
                continue
            ws_title = str(entry.get("wikisource_title") or "").strip()

            # 1) Public-domain Chinese Wikisource first (zero ads, strictly SSRF-checked)
            if ws_title:
                before_commit = local_counter[0]
                book = None
                try:
                    book = await self.import_online_book(
                        title=title,
                        author=author,
                        book_url=self.wikisource.page_url(ws_title),
                        source_url=WIKISOURCE_BASE_URL,
                        source_name="中文维基文库（公版）",
                        engine="wikisource",
                        mode="solo",
                        kind=kind,
                        catalog_key=key,
                        **({"require_short": True} if short_only else {}),
                    )
                    if short_only and not self._is_true_short_book(book):
                        if isinstance(book, dict) and book.get("book_id"):
                            self.store.delete_book(book["book_id"])
                        continue
                    res = (
                        await self._read_short_book_locked(
                            book,
                            lease_token=lease_token,
                            lease_ttl=lease_ttl,
                            committed_counter=local_counter,
                        )
                        if self._is_true_short_book(book)
                        else await self._read_novel_step_locked(
                            book["book_id"],
                            max_chapters=1,
                            lease_token=lease_token,
                            lease_ttl=lease_ttl,
                            committed_counter=local_counter,
                        )
                    )
                    return {"discovery_source": "wikisource", "catalog_key": key, **res}
                except Exception as exc:
                    delta = local_counter[0] - before_commit
                    if delta > 0:
                        logger.warning(
                            "Wikisource discovery post-commit error for 《%s》 (committed=%d, %s)",
                            title, delta, type(exc).__name__,
                        )
                        return {
                            "discovery_source": "wikisource",
                            "catalog_key": key,
                            "book_id": book["book_id"] if isinstance(book, dict) else "",
                            "read_chapters": delta,
                            "post_commit_error": type(exc).__name__,
                            "reason": f"post_commit_error:{type(exc).__name__}",
                        }
                    logger.debug("Wikisource discovery fallback for 《%s》 (%s)", title, type(exc).__name__)

            # 2) Local reader / static book source search + Chapter 1 quality verification
            try:
                search_res = await self.search_online(title, limit=5)
                matched = self._pick_matching_candidates(
                    search_res.get("items") or [],
                    title=title,
                    author=author,
                )
            except Exception:
                matched = []
            for cand in matched[:2]:
                if cand.get("engine") == "wikisource":
                    continue
                before_commit = local_counter[0]
                book = None
                try:
                    book = await self.import_online_book(
                        title=title,
                        author=author or str(cand.get("author") or ""),
                        book_url=str(cand["book_url"]),
                        source_url=str(cand.get("source_url") or ""),
                        source_name=str(cand.get("source_name") or ""),
                        engine=str(cand.get("engine") or "reader"),
                        mode="solo",
                        kind=kind,
                        catalog_key=key,
                        **({"require_short": True} if short_only else {}),
                    )
                    if short_only and not self._is_true_short_book(book):
                        if isinstance(book, dict) and book.get("book_id"):
                            self.store.delete_book(book["book_id"])
                        continue
                    res = (
                        await self._read_short_book_locked(
                            book,
                            lease_token=lease_token,
                            lease_ttl=lease_ttl,
                            committed_counter=local_counter,
                        )
                        if self._is_true_short_book(book)
                        else await self._read_novel_step_locked(
                            book["book_id"],
                            max_chapters=1,
                            lease_token=lease_token,
                            lease_ttl=lease_ttl,
                            committed_counter=local_counter,
                        )
                    )
                    return {"discovery_source": str(cand.get("engine") or "reader"), "catalog_key": key, **res}
                except Exception as exc:
                    delta = local_counter[0] - before_commit
                    if delta > 0:
                        logger.warning(
                            "Book source discovery post-commit error for 《%s》 (committed=%d, %s)",
                            title, delta, type(exc).__name__,
                        )
                        return {
                            "discovery_source": str(cand.get("engine") or "reader"),
                            "catalog_key": key,
                            "book_id": book["book_id"] if isinstance(book, dict) else "",
                            "read_chapters": delta,
                            "post_commit_error": type(exc).__name__,
                            "reason": f"post_commit_error:{type(exc).__name__}",
                        }
                    logger.debug("Book source discovery skipped for 《%s》 (%s)", title, type(exc).__name__)

        # 3) Always fall back gracefully to the 8 built-in offline public-domain seeds (0 errors)
        return await self._read_next_short_seed_locked(
            lease_token=lease_token,
            lease_ttl=lease_ttl,
            committed_counter=local_counter,
        )

    async def read_next_short_seed(
        self,
        *,
        bypass_rest: bool = True,
        lease_ttl: float = 300.0,
    ) -> dict[str, Any] | None:
        """Pick an unread public-domain short essay from SHORT_SEEDS under self.lock and focus_lease."""
        if not self.enabled:
            return {"read_chapters": 0, "disabled": True, "reason": "disabled"}
        if self.lock.locked():
            return self._focus_busy_result()
        async with self.lock:
            if not any(not self.store.find_by_seed_id(str(seed["seed_id"])) for seed in SHORT_SEEDS):
                return None
            lease_token = await focus_lease.try_acquire(
                "novel_read", "看小说", ttl=lease_ttl, bypass_rest=bypass_rest,
            )
            if lease_token is None:
                return self._focus_busy_result()
            committed_counter = [0]
            read_count = 0
            try:
                res = await self._read_next_short_seed_locked(
                    lease_token=lease_token,
                    lease_ttl=lease_ttl,
                    committed_counter=committed_counter,
                )
                read_count = int((res or {}).get("read_chapters") or 0)
                return res
            finally:
                committed = max(read_count, committed_counter[0])
                await focus_lease.release(lease_token, skip_rest=(committed <= 0))

    async def _read_next_short_seed_locked(
        self,
        *,
        lease_token: str | None = None,
        lease_ttl: float = 360.0,
        committed_counter: list[int] | None = None,
    ) -> dict[str, Any] | None:
        for seed in SHORT_SEEDS:
            if self.store.find_by_seed_id(str(seed["seed_id"])):
                continue
            parsed = ParsedBook(
                title=str(seed["title"]),
                author=str(seed["author"]),
                kind="short",
                famous=is_famous_title(str(seed["title"])),
                chapters=[{"chapter_idx": 1, "title": str(seed["title"]), "content": str(seed["content"])}],
                total_chars=len(str(seed["content"])),
            )
            book = await self.import_parsed_book(
                parsed,
                mode="solo",
                source_type="seed",
                source_meta={"seed_id": seed["seed_id"], "era": seed.get("era", ""), "tags": seed.get("tags", [])},
            )
            return await self._read_short_book_locked(
                book,
                lease_token=lease_token,
                lease_ttl=lease_ttl,
                committed_counter=committed_counter,
            )
        return None

    # ───────────────────── Restrained proactive share (via existing share_gate) ─────────────────────

    async def _maybe_share(self, book: dict[str, Any], event: dict[str, Any]) -> bool:
        if not self.opts.get("novel_read_share_enabled", False):
            return False
        gate = getattr(self.plugin, "share_gate", None)
        if gate is None:
            return False
        book_id = book["book_id"]
        event_ch = int(event.get("chapter_idx") or 0)

        def _can_dispatch_safely() -> bool:
            if not (self.enabled and bool(self.opts.get("novel_read_share_enabled", False))):
                return False
            latest = self.store.get_book(book_id)
            if not latest:
                return False
            if latest.get("mode") == "buddy" and event_ch > int(latest.get("user_chapter_idx") or 0):
                return False
            return True

        # Re-read latest state before preview and again before sending (guards mid-flight switch to buddy).
        if not _can_dispatch_safely():
            return False

        op_key = f"novel:{event['kind']}:{book_id}:{event_ch}"
        preview = await gate.preview("novel", operation_key=op_key, title=book["title"])
        if not preview:
            return False
        msg = await self._ask_llm(
            share_bubble_prompt(
                title=book["title"],
                event_kind=event["kind"],
                chapter_idx=event_ch,
                note_text=event.get("note", ""),
                quote_text=event.get("quote", ""),
                spike_reason=event.get("spike_reason", ""),
            ),
            purpose="NOVEL_SHARE",
            reasoning_effort="low",
            private_persona=True,
            max_tokens=160,
        )
        text = (msg or "").strip()
        if not text or text.upper() == "SKIP" or not _can_dispatch_safely():
            return False
        return bool(
            await gate.send(
                "novel",
                book["title"],
                "",
                (f"第{event_ch}章：{event.get('note', '')}" if event_ch > 0 else event.get("note", ""))[:120],
                text,
                op_key,
                can_dispatch=_can_dispatch_safely,
                book_id=book_id,
                chapter_idx=event_ch if event_ch > 0 else None,
            )
        )

    # ───────────────────── Spoiler-safe chat & WebUI views ─────────────────────

    def _safe_spoiler_bounds(self, book: dict[str, Any]) -> tuple[bool, int, str, int, bool]:
        reader_idx = int(book.get("reader_chapter_idx") or 0)
        user_idx = int(book.get("user_chapter_idx") or 0)
        is_buddy = book.get("mode") == "buddy" and bool(self.opts.get("novel_read_strict_spoiler_guard", True))
        if is_buddy:
            safe_idx = min(reader_idx, user_idx)
            imp_idx = int(book.get("impression_chapter_idx") or 0)
            impression = book.get("impression_text", "") if (imp_idx > 0 and imp_idx <= safe_idx) else ""
            visible_imp_idx = imp_idx if impression else 0
            return True, safe_idx, impression, visible_imp_idx, reader_idx > user_idx
        return False, reader_idx, book.get("impression_text", ""), int(book.get("impression_chapter_idx") or 0), False

    def build_safe_webui_book(self, book: dict[str, Any], *, notes_limit: int = 5) -> dict[str, Any]:
        """Build a spoiler-safe book payload for WebUI shelf & detail endpoints."""
        is_buddy, safe_idx, impression, visible_imp_idx, sneaked = self._safe_spoiler_bounds(book)
        notes = self.store.list_notes(
            book["book_id"],
            max_chapter_idx=safe_idx if is_buddy else None,
            limit=notes_limit,
        )
        return {
            "book_id": book["book_id"],
            "title": book["title"],
            "author": book["author"],
            "kind": book["kind"],
            "mode": book["mode"],
            "status": book["status"],
            "famous": bool(book["famous"]),
            "favor_score": int(book["favor_score"]),
            "total_chapters": int(book["total_chapters"]),
            "reader_chapter_idx": int(book["reader_chapter_idx"]),
            "visible_chapter_idx": safe_idx,
            "user_chapter_idx": int(book["user_chapter_idx"]),
            "sneaked_ahead": sneaked,
            "impression_text": impression,
            "impression_chapter_idx": visible_imp_idx,
            "source_type": book["source_type"],
            "source_name": (book.get("source_meta") or {}).get("source_name", ""),
            "companion_synced": bool((book.get("companion_ref") or {}).get("synced")),
            "updated_at": float(book["updated_at"]),
            "recent_notes": notes,
        }

    def build_chat_view(self, book_id: str, *, notes_limit: int = 8) -> dict[str, Any] | None:
        """Build strictly spoiler-safe view for foreground chat."""
        book = self.store.get_book(book_id)
        if not book:
            return None
        reader_idx = int(book.get("reader_chapter_idx") or 0)
        user_idx = int(book.get("user_chapter_idx") or 0)
        is_buddy, safe_idx, impression, _, sneaked = self._safe_spoiler_bounds(book)
        notes = self.store.list_notes(
            book_id,
            max_chapter_idx=safe_idx if is_buddy else None,
            limit=max(1, int(notes_limit)),
        )

        hints: list[str] = []
        if sneaked:
            hints.append(
                f"你实在上头偷偷多看了1章（已看到第{reader_idx}章），但用户目前只看到第{user_idx}章，"
                f"严禁剧透第{reader_idx}章剧情，只能用「我猜/忍住不剧透」自然互动。"
            )
        if book.get("famous"):
            hints.append("这本是知名作品，聊天时可自然坦白「这本我隐约听说过一点结局，但我装不知道陪你一起看」。")

        return {
            "book_id": book["book_id"],
            "title": book["title"],
            "author": book["author"],
            "kind": book["kind"],
            "mode": book["mode"],
            "status": book["status"],
            "famous": bool(book.get("famous")),
            "favor_score": int(book.get("favor_score") or 0),
            "total_chapters": int(book.get("total_chapters") or 0),
            "visible_chapter_idx": safe_idx,
            "user_chapter_idx": user_idx,
            "sneaked_ahead": sneaked,
            "impression_text": impression,
            "notes": [
                {
                    "chapter_idx": n["chapter_idx"],
                    "chapter_title": n["chapter_title"],
                    "note_text": n["note_text"],
                    "quote_text": n["quote_text"],
                    "favor_delta": n["favor_delta"],
                }
                for n in reversed(notes)
            ],
            "meta_hints": hints,
        }

    def build_prompt_summary(self, max_chars: int = 300) -> str:
        """Compact spoiler-safe shelf summary (<=max_chars) for `on_llm_request` injection."""
        if not self.enabled:
            return ""
        reading = self.store.list_books(status="reading", limit=4)
        finished = self.store.list_books(status="finished", limit=2)
        picks = reading[:3] + finished[:1]
        if not picks:
            return ""
        header = "[我的书架摘要（防剧透）]"
        hint = (
            "提示：查书架详情/已写读后感请调 novel_shelf，"
            "主人让你现在读一两章请直接调 novel_read_now。"
        )
        cap = max(0, int(max_chars))
        book_lines: list[str] = []
        used = len(header) + 1 + len(hint)
        for book in picks:
            view = self.build_chat_view(book["book_id"])
            if not view:
                continue
            tag = "共读" if view["mode"] == "buddy" else ("短篇" if view["kind"] == "short" else "在追")
            if view["status"] == "finished":
                tag = "刚读完"
            prog = f"可见至第{view['visible_chapter_idx']}/{view['total_chapters']}章"
            if view["sneaked_ahead"]:
                prog += "（偷跑+1章勿剧透）"
            extra = "·知名作" if view["famous"] else ""
            line = f"- 《{view['title']}》[{tag}{extra}] {prog}"
            if used + 1 + len(line) <= cap:
                book_lines.append(line)
                used += 1 + len(line)
        text = "\n".join([header, *book_lines, hint])
        return text[:cap]

    # ───────────────────── Daily/Weekly quotas & background loop ─────────────────────

    def _today_key(self) -> str:
        return datetime.fromtimestamp(self.clock()).date().isoformat()

    def _week_key(self) -> str:
        iso = datetime.fromtimestamp(self.clock()).isocalendar()
        return f"{iso.year}-W{iso.week:02d}"

    def _daily_chapters_read(self) -> int:
        rec = self.store.get_meta("daily_chapters") or {}
        if isinstance(rec, dict) and rec.get("day") == self._today_key():
            return int(rec.get("count") or 0)
        return 0

    def _bump_daily_chapters(self, delta: int) -> None:
        self.store.set_meta("daily_chapters", {"day": self._today_key(), "count": self._daily_chapters_read() + delta})

    def _weekly_short_reads(self) -> int:
        rec = self.store.get_meta("weekly_shorts") or {}
        if isinstance(rec, dict) and rec.get("week") == self._week_key():
            return int(rec.get("count") or 0)
        return 0

    def _bump_weekly_short_reads(self) -> None:
        self.store.set_meta("weekly_shorts", {"week": self._week_key(), "count": self._weekly_short_reads() + 1})

    async def tick(self, now: datetime | None = None) -> dict[str, Any]:
        """Execute at most one paced reading tick when idle and within daily/weekly caps."""
        current = now or datetime.fromtimestamp(self.clock()).astimezone()
        if not self.auto_enabled or self.lock.locked():
            return {"ran": False, "reason": "disabled_or_busy"}
        async with self.lock:
            last_ts = float(self.store.get_meta("last_tick_ts") or 0.0)
            gap_sec = int(self.opts.get("novel_read_min_gap_minutes", 90)) * 60
            if current.timestamp() - last_ts < gap_sec:
                return {"ran": False, "reason": "cooldown"}
            if not await self.can_background_read(current):
                return {"ran": False, "reason": "companion_not_idle"}

            daily_limit = int(self.opts.get("novel_read_daily_chapter_limit", 6))
            daily_used = self._daily_chapters_read()
            short_cap = int(self.opts.get("novel_read_weekly_short_limit", 2))
            novel_streak = int(self.store.get_meta("novel_ticks_since_discovery") or 0)
            reading_books = self.store.list_books(status="reading", limit=20)
            if daily_used >= daily_limit and (short_cap <= 0 or self._weekly_short_reads() >= short_cap):
                return {"ran": False, "reason": "nothing_due"}

            hot_chasing = any(int(b.get("favor_score") or 0) >= 2 for b in reading_books)
            grace = 0.0 if hot_chasing else 420.0
            lease_token = await focus_lease.try_acquire(
                "novel_read", "看小说", ttl=360.0, prefer_switch_grace=grace,
            )
            if lease_token is None:
                info = focus_lease.peek()
                return {
                    "ran": False,
                    "reason": f"focus_busy:{info['owner']}" if info["busy"] else "focus_rest",
                }

            read_chapters_total = 0
            committed_counter = [0]
            lease_ttl = 360.0
            try:
                last_zero_reason = ""
                discovery_attempted = False
                # Every few novel ticks, take a palette-cleansing break with a modern essay / classic book.
                if (
                    short_cap > 0
                    and self._weekly_short_reads() < short_cap
                    and novel_streak >= DISCOVERY_EVERY_N_TICKS
                ):
                    discovery_attempted = True
                    res = await self._discover_and_read_classic_locked(
                        current,
                        short_only=(daily_used >= daily_limit),
                        lease_token=lease_token,
                        lease_ttl=lease_ttl,
                        committed_counter=committed_counter,
                    )
                    if res:
                        read_chapters_total = int(res.get("read_chapters") or 0)
                        if read_chapters_total > 0:
                            self.store.set_meta("novel_ticks_since_discovery", 0)
                            self.store.set_meta("last_tick_ts", current.timestamp())
                            return {"ran": True, "kind": "classic_discovery", **res}
                        if res.get("reason") == "focus_lease_lost":
                            return {"ran": False, "reason": "focus_lease_lost"}
                        last_zero_reason = str(res.get("reason") or "no_progress")

                # Scan shelf short books regardless of daily chapter quota; long novels require daily quota.
                for book in reading_books:
                    if self._is_true_short_book(book):
                        if short_cap <= 0 or self._weekly_short_reads() >= short_cap:
                            continue
                        if not self._allowed_next_chapters(book, 1):
                            continue
                        src_url = str((book.get("source_meta") or {}).get("source_url") or "")
                        if (
                            book.get("source_type") in _REFETCHABLE_SOURCE_TYPES
                            and src_url
                            and self._is_source_blocked(src_url, book["title"])
                        ):
                            next_idx = max(1, int(book.get("reader_chapter_idx") or 0) + 1)
                            _, switched_ch = await self._try_switch_book_source(
                                book,
                                next_idx,
                                broken_reason="source_cooled_down",
                                record_old_failure=False,
                            )
                            if not switched_ch:
                                last_zero_reason = "source_cooled_down"
                                continue
                        res = await self._read_novel_step_locked(
                            book["book_id"],
                            max_chapters=1,
                            lease_token=lease_token,
                            lease_ttl=lease_ttl,
                            committed_counter=committed_counter,
                        )
                        if int(res.get("read_chapters") or 0) > 0:
                            read_chapters_total = int(res.get("read_chapters") or 0)
                            self.store.set_meta("last_tick_ts", current.timestamp())
                            return {"ran": True, "kind": "short", **res}
                        last_zero_reason = str(res.get("reason") or "no_progress")
                        continue

                    if daily_used >= daily_limit:
                        continue

                    allowed = self._allowed_next_chapters(
                        book,
                        min(int(self.opts.get("novel_read_chapters_per_tick", 2)), daily_limit - daily_used),
                    )
                    if allowed:
                        src_url = str((book.get("source_meta") or {}).get("source_url") or "")
                        if (
                            book.get("source_type") in _REFETCHABLE_SOURCE_TYPES
                            and src_url
                            and self._is_source_blocked(src_url, book["title"])
                        ):
                            first_ch = self.store.get_chapter(book["book_id"], allowed[0])
                            has_cached = bool(first_ch and (first_ch.get("content") or "").strip())
                            if not has_cached:
                                _, switched_ch = await self._try_switch_book_source(
                                    book,
                                    allowed[0],
                                    broken_reason="source_cooled_down",
                                    record_old_failure=False,
                                )
                                if not switched_ch:
                                    last_zero_reason = "source_cooled_down"
                                    continue
                        res = await self._read_novel_step_locked(
                            book["book_id"],
                            max_chapters=len(allowed),
                            lease_token=lease_token,
                            lease_ttl=lease_ttl,
                            committed_counter=committed_counter,
                        )
                        if int(res.get("read_chapters") or 0) > 0:
                            read_chapters_total = int(res.get("read_chapters") or 0)
                            self.store.set_meta("novel_ticks_since_discovery", novel_streak + 1)
                            self.store.set_meta("last_tick_ts", current.timestamp())
                            return {"ran": True, "kind": "novel", **res}
                        last_zero_reason = str(res.get("reason") or "no_progress")
                        continue

                # No active reading book due -> proactively discover modern essay / classic book (fallback: offline seeds)
                if not discovery_attempted and short_cap > 0 and self._weekly_short_reads() < short_cap:
                    res = await self._discover_and_read_classic_locked(
                        current,
                        short_only=(daily_used >= daily_limit),
                        lease_token=lease_token,
                        lease_ttl=lease_ttl,
                        committed_counter=committed_counter,
                    )
                    if res:
                        read_chapters_total = int(res.get("read_chapters") or 0)
                        if read_chapters_total > 0:
                            self.store.set_meta("novel_ticks_since_discovery", 0)
                            self.store.set_meta("last_tick_ts", current.timestamp())
                            kind_label = "classic_discovery" if res.get("discovery_source") else "seed_short"
                            return {"ran": True, "kind": kind_label, **res}
                        if res.get("reason") == "focus_lease_lost":
                            return {"ran": False, "reason": "focus_lease_lost"}
                        last_zero_reason = str(res.get("reason") or last_zero_reason or "no_progress")
                return {"ran": False, "reason": last_zero_reason or "nothing_due"}
            finally:
                committed = max(read_chapters_total, committed_counter[0])
                await focus_lease.release(lease_token, skip_rest=(committed <= 0))

    async def _loop(self) -> None:
        current = asyncio.current_task()
        try:
            while not getattr(self.plugin, "_terminating", False):
                try:
                    async with asyncio.timeout(360):
                        await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("NovelRead tick interrupted (%s)", type(exc).__name__)
                await asyncio.sleep(300)
        finally:
            if self.task is current:
                self.task = None

    # ───────────────────── Sync progress & shelf updates ─────────────────────

    async def update_book_state(self, book_id: str, **patch: Any) -> dict[str, Any] | None:
        """Atomically update book mode/progress under the buddy-state lock and revoke ahead journal rows."""
        async with self._get_buddy_state_lock():
            updated = await finish_thread(self.store.update_book, book_id, **patch)
            if updated and updated.get("mode") == "buddy":
                await self._revoke_buddy_journal_spoilers(updated)
        if (
            updated
            and self.opts.get("novel_read_companion_sync", True)
            and ("user_chapter_idx" in patch or "mode" in patch)
        ):
            updated = await self._ensure_buddy_companion_synced(updated)
            if "user_chapter_idx" in patch:
                idx = int(updated.get("user_chapter_idx") or 0)
                if idx > 0:
                    ref = updated.get("companion_ref") or {}
                    synced_count = int(ref.get("synced_chapter_count") or 0)
                    target_idx = min(idx, synced_count) if synced_count > 0 else idx
                    await sync_progress_to_together(
                        self.context,
                        self._owner_umo(),
                        ref,
                        chapter_idx_1based=target_idx,
                    )
        return updated

    async def sync_user_progress(self, book_query: str, user_chapter_idx: int) -> dict[str, Any]:
        async with self._get_buddy_state_lock():
            book = self.store.find_book(book_query)
            if not book:
                raise ValueError(f"书架里没找到「{book_query}」")
            idx = clamp_user_chapter_idx(user_chapter_idx, int(book.get("total_chapters") or 0))
            updated = self.store.update_book(book["book_id"], user_chapter_idx=idx, mode="buddy")
            if updated:
                await self._revoke_buddy_journal_spoilers(updated)
        if self.opts.get("novel_read_companion_sync", True) and updated:
            updated = await self._ensure_buddy_companion_synced(updated)
            if idx > 0:
                ref = updated.get("companion_ref") or {}
                synced_count = int(ref.get("synced_chapter_count") or 0)
                target_idx = min(idx, synced_count) if synced_count > 0 else idx
                await sync_progress_to_together(
                    self.context,
                    self._owner_umo(),
                    ref,
                    chapter_idx_1based=target_idx,
                )
        return self.build_chat_view(book["book_id"]) or {}

    def shelf_snapshot(self, *, status: str = "", kind: str = "", mode: str = "") -> dict[str, Any]:
        books = self.store.list_books(status=status, kind=kind, mode=mode, limit=100)
        items = [self.build_safe_webui_book(b, notes_limit=5) for b in books]
        return {
            "books": items,
            "daily_chapters_used": self._daily_chapters_read(),
            "daily_chapter_limit": int(self.opts.get("novel_read_daily_chapter_limit", 6)),
            "weekly_shorts_used": self._weekly_short_reads(),
            "weekly_short_limit": int(self.opts.get("novel_read_weekly_short_limit", 2)),
            "enabled": self.enabled,
            "auto_enabled": self.auto_enabled,
            "share_enabled": bool(self.opts.get("novel_read_share_enabled", False)),
            "seed_count": len(SHORT_SEEDS),
        }

    # ───────────────────── Foreground LLM tool handlers ─────────────────────

    async def tool_search(self, keyword: str = "", limit: int = 8) -> str:
        res = await self.search_online(keyword, limit=limit)
        if not res["items"]:
            return f"暂时没在线上书源搜到《{keyword}》（可换个书名/作者关键词再试，或让主人发 .txt/.md/.epub 文件）。"
        return json.dumps(res, ensure_ascii=False)

    async def tool_import(
        self,
        *,
        attachment_token: str = "",
        title: str = "",
        author: str = "",
        book_url: str = "",
        source_url: str = "",
        engine: str = "static",
        mode: str = "solo",
        kind: str = "",
    ) -> str:
        if book_url:
            book = await self.import_online_book(
                title=title or "未命名小说",
                author=author,
                book_url=book_url,
                source_url=source_url,
                engine=engine,
                mode=mode,
                kind=kind,
            )
            ch1 = self.store.get_chapter(book["book_id"], 1) or {}
            ch1_title = str(ch1.get("title") or "第1章")
            ch1_chars = int(ch1.get("char_count") or len(str(ch1.get("content") or "")))
            return json.dumps(
                {
                    "imported": True,
                    "book_id": book["book_id"],
                    "title": book["title"],
                    "author": book["author"],
                    "kind": book["kind"],
                    "mode": book["mode"],
                    "total_chapters": book["total_chapters"],
                    "source_type": book["source_type"],
                    "first_chapter_ready": ch1_chars > 0,
                    "first_chapter_title": ch1_title,
                    "first_chapter_chars": ch1_chars,
                    "companion_synced": bool((book.get("companion_ref") or {}).get("synced")),
                    "message": f"《{book['title']}》已导入书架，第1章「{ch1_title}」（{ch1_chars}字）已预抓验活就绪。",
                },
                ensure_ascii=False,
            )
        book = await self.import_from_inbox(
            attachment_token or "latest", title=title, author=author, mode=mode, kind=kind,
        )
        return json.dumps(
            {
                "imported": True,
                "book_id": book["book_id"],
                "title": book["title"],
                "author": book["author"],
                "kind": book["kind"],
                "mode": book["mode"],
                "total_chapters": book["total_chapters"],
                "famous": book["famous"],
                "companion_synced": bool((book.get("companion_ref") or {}).get("synced")),
            },
            ensure_ascii=False,
        )

    def _resolve_shelf_book(self, book_query: str = "") -> dict[str, Any] | None:
        q = (book_query or "").strip()
        if not q:
            reading = self.store.list_books(status="reading", limit=1)
            return reading[0] if reading else None
        direct = self.store.get_book(q)
        if direct:
            return direct
        q_norm = _norm_title_key(q)
        books = self.store.list_books(limit=500)
        if q_norm:
            exact = [b for b in books if _norm_title_key(str(b.get("title") or "")) == q_norm]
            if exact:
                for b in exact:
                    if b.get("status") == "reading":
                        return b
                return exact[0]
            partial = [
                b
                for b in books
                if (bn := _norm_title_key(str(b.get("title") or "")))
                and (q_norm in bn or bn in q_norm)
            ]
            if partial:
                for b in partial:
                    if b.get("status") == "reading":
                        return b
                return partial[0]
        return self.store.find_book(q)

    @staticmethod
    def _format_safe_chat_summary(view: dict[str, Any] | None, *, role_name: str = "我") -> list[str]:
        if not view:
            return []
        mode_cn = "共读" if view["mode"] == "buddy" else "自读"
        status_cn = {"reading": "在读", "finished": "已读完", "shelved": "已搁置"}.get(
            view["status"], str(view["status"])
        )
        prog = f"可见至第{view['visible_chapter_idx']}/{view['total_chapters']}章"
        if view["mode"] == "buddy":
            prog += f"（主人进度第{view['user_chapter_idx']}章"
            if view["sneaked_ahead"]:
                prog += f"，{role_name}偷跑+1章勿剧透"
            prog += "）"
        lines = [
            f"书架安全摘要：《{view['title']}》[{mode_cn}·{status_cn}] {prog}｜好感分：{view['favor_score']:+d}"
        ]
        if view.get("impression_text"):
            lines.append(f"当前印象：{view['impression_text']}")
        for hint in view.get("meta_hints") or ():
            lines.append(f"防剧透提示：{hint}")
        return lines

    async def tool_read_now(self, book_query: str = "", chapters: int = 1) -> str:
        """Immediately read 1..2 chapters (or finish an unread short essay) for foreground chat, bypassing cooldown/idle gates."""
        if not self.enabled:
            return "当前未启用小说阅读功能。"
        try:
            cap = max(1, min(2, int(chapters)))
        except (TypeError, ValueError, OverflowError):
            cap = 1

        q = (book_query or "").strip()
        book = self._resolve_shelf_book(q)
        if not book:
            if q:
                return f"书架里没有找到《{q}》。请先调用 novel_search 在线搜书并用 novel_import 导入书架，再调用 novel_read_now 开读。"
            return "书架里目前没有在读的书。请先调用 novel_search 在线搜书并用 novel_import 导入书架，或传 book_query 指定书名。"

        book_id = book["book_id"]
        title = book["title"]
        before_idx = int(book.get("reader_chapter_idx") or 0)

        role = self._persona_label()
        step = await self.read_novel_step(book_id, max_chapters=cap, bypass_rest=True, lease_ttl=300.0)
        if step.get("focus_busy"):
            label = step.get("focus_label") or "别的事"
            return f"{role}这会儿正专心在{label}，等手头这轮收尾再开读哦。"
        read_count = int(step.get("read_chapters") or 0)
        reason = str(step.get("reason") or "")
        latest = self.store.get_book(book_id) or book

        if read_count > 0 and not self._is_true_short_book(latest):
            try:
                latest = await self._ensure_buddy_companion_synced(latest)
            except Exception as exc:
                logger.debug("Immediate read companion sync degraded (%s)", type(exc).__name__)

        view = self.build_chat_view(book_id, notes_limit=8)
        after_idx = int(latest.get("reader_chapter_idx") or 0)
        total = int(latest.get("total_chapters") or 0)

        if read_count <= 0:
            lines: list[str] = []
            if reason == "buddy_sneak_cap":
                user_idx = int(latest.get("user_chapter_idx") or 0)
                lines.append(
                    f"《{title}》当前为共读模式，{role}已看到第{after_idx}章，主人进度在第{user_idx}章，"
                    "已达最多偷跑+1章的防剧透上限，本次未继续往后读。等主人看完后调用 novel_sync_progress 同步进度即可继续读。"
                )
            elif reason == "status=finished" or latest.get("status") == "finished":
                lines.append(f"《{title}》已经读完啦（共{total}章），无需再读。")
            elif reason == "status=shelved" or latest.get("status") == "shelved":
                lines.append(f"《{title}》当前处于搁置状态（进度第{after_idx}/{total}章），本次未继续阅读。")
            elif reason == "no_more_chapters":
                lines.append(f"《{title}》已经读到最新第{after_idx}/{total}章，暂时没有更多未读章节。")
            elif reason.startswith("source_broken"):
                detail = reason.split(":", 1)[1] if ":" in reason else ""
                desc = _QUALITY_REASON_CN.get(detail, detail or "书源异常")
                lines.append(
                    f"《{title}》本次未能推进阅读（{desc}，当前进度仍停在第{after_idx}/{total}章，未写入废章）。"
                    "可稍后再试，或用 novel_search + novel_import 换一个干净书源。"
                )
            else:
                lines.append(
                    f"《{title}》本次暂未能完成新章节阅读（原因：{reason or '阅读模型暂不可用'}，"
                    f"进度仍停在第{after_idx}/{total}章），请稍后再试。"
                )
            lines.extend(self._format_safe_chat_summary(view, role_name=role))
            if view and view.get("notes"):
                last_n = view["notes"][-1]
                lines.append(
                    f"最近可读笔记（第{last_n['chapter_idx']}章 {last_n['chapter_title']}）：{last_n['note_text']}"
                )
            return "\n".join(lines)

        lines = []
        if latest.get("kind") == "short" and latest.get("status") == "finished":
            headline = f"已立即读完短篇《{title}》"
        else:
            headline = f"已立即阅读《{title}》{read_count}章"
        if step.get("source_switched"):
            headline += "（已自动切换可用书源）"
        if latest.get("status") == "finished" and latest.get("kind") != "short":
            headline += "（本书已读完）"
        elif latest.get("status") == "shelved":
            headline += "（因连续劝退已自动搁置）"
        headline += "。"
        lines.append(headline)

        safe_notes = (view or {}).get("notes") or []
        newly_safe = [n for n in safe_notes if int(n.get("chapter_idx") or 0) > before_idx]
        if newly_safe:
            lines.append("刚读章节与读后感：")
            for n in newly_safe:
                ch_i = int(n.get("chapter_idx") or 0)
                ch_t = str(n.get("chapter_title") or f"第{ch_i}章")
                entry = f"- 第{ch_i}章 {ch_t}：{n.get('note_text', '')}"
                if n.get("quote_text"):
                    entry += f"（摘句：「{n['quote_text']}」）"
                lines.append(entry)

        if view and view.get("sneaked_ahead"):
            lines.append(
                f"注意：{role}刚读到第{after_idx}章，已超前主人当前进度（第{view['user_chapter_idx']}章）1章，"
                "按共读防剧透规则隐藏该超前章节的标题与读后感，严禁向主人剧透；待主人看完后调用 novel_sync_progress 同步进度即可解锁讨论。"
            )
            if not newly_safe and safe_notes:
                last_n = safe_notes[-1]
                lines.append(
                    f"当前安全可读最新笔记（第{last_n['chapter_idx']}章 {last_n['chapter_title']}）：{last_n['note_text']}"
                )

        if reason.startswith("source_broken"):
            detail = reason.split(":", 1)[1] if ":" in reason else ""
            desc = _QUALITY_REASON_CN.get(detail, detail or "书源异常")
            lines.append(f"提示：后续章节因书源异常（{desc}）提前停下，未写入废章。")

        lines.extend(self._format_safe_chat_summary(view, role_name=role))
        return "\n".join(lines)

    async def tool_shelf(self, book_query: str = "", status: str = "") -> str:
        if book_query.strip():
            book = self._resolve_shelf_book(book_query.strip())
            if not book:
                return f"书架里没有找到《{book_query.strip()}》。"
            view = self.build_chat_view(book["book_id"], notes_limit=8)
            if view and view.get("status") == "reading":
                view["action_hint"] = "可用 novel_read_now 立即再读 1~2 章"
            return json.dumps(view, ensure_ascii=False)
        books = self.store.list_books(status=status if status in {"reading", "shelved", "finished"} else "", limit=20)
        if not books:
            return "书架目前是空的，可以搜书或者直接发 .txt/.md/.epub 文件给我一起看。"
        compact: list[dict[str, Any]] = []
        for b in books:
            view = self.build_chat_view(b["book_id"], notes_limit=1)
            if not view:
                continue
            item: dict[str, Any] = {
                "book_id": view["book_id"],
                "title": view["title"],
                "author": view["author"],
                "kind": view["kind"],
                "mode": view["mode"],
                "status": view["status"],
                "famous": view["famous"],
                "favor_score": view["favor_score"],
                "total_chapters": view["total_chapters"],
                "visible_chapter_idx": view["visible_chapter_idx"],
                "user_chapter_idx": view["user_chapter_idx"],
                "sneaked_ahead": view["sneaked_ahead"],
                "latest_note": view["notes"][-1] if view["notes"] else None,
            }
            if view["status"] == "reading":
                item["action_hint"] = "可用 novel_read_now 立即再读 1~2 章"
            compact.append(item)
        return json.dumps(compact, ensure_ascii=False)

    async def tool_sync_progress(self, book_query: str, chapter_idx: int) -> str:
        view = await self.sync_user_progress(book_query, int(chapter_idx))
        return json.dumps(view, ensure_ascii=False)
