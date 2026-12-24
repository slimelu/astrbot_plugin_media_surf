"""Bounded diagnostics, explicit local favorites and media-only temporary storage."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
import time
from collections import deque
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from .core.tasks import finish_thread

try:
    from astrbot.api import logger
except ModuleNotFoundError as exc:  # The isolated extractor runs without AstrBot.
    if exc.name not in {"astrbot", "astrbot.api"}:
        raise
    logger = None

PLATFORMS = {
    "bilibili": "B 站",
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "wechat": "微信",
    "channels": "视频号",
    "weibo": "微博",
    "zhihu": "知乎",
    "wechat_article": "公众号",
    "onebot": "QQ",
    "qq": "QQ",
    "image": "网页长图",
    "document": "主人文档",
    "forward": "合并转发",
    "wechat_channels": "视频号",
    "weibo_video": "微博",
    "tieba": "贴吧",
    "native": "原生视频",
}

CATEGORIES = {
    "video": "视频解析",
    "card": "分享卡片解包",
    "image_doc": "长图与文档",
    "media": "图文解析",
}

ROUTES = {
    "storyboard",
    "native_video",
    "asr",
    "bcut",
    "stt",
    "sensevoice",
    "card_unpacker",
    "channels",
    "read_image_url",
    "media_surf_read_owner_document",
    "bili_wbi",
    "auto_read",
    "metadata",
    "rewatch",
    "native",
    "vision",
    "attachment",
    "bili_surf",
}

SAFE_TITLES = {"合并转发视频", "引用视频", "来聊视频", "长图", "图片", "主人私聊文档", "视频重看"}


PLATFORMS.update(kuaishou="快手", youtube="YouTube / Shorts", x="X / Twitter",
                 reddit="Reddit", tiktok="TikTok", web="网页 / RSS", other="通用卡片")
CATEGORIES.update(evidence="音画处理", surf="自主冲浪")
ROUTES.update({"overseas_read", "article_read", "xiaohongshu_read", "discussion_cache",
               "douyin_surf", "daily_brief", "tieba_dive", "xhs_surf"})
SUMMARY = {"visual_only": "画面解读", "post": "图文正文", "platform_subtitle": "平台字幕", "video_asr": "语音转写",
           "bcut_asr": "必剪转写", "cached_transcript": "缓存转写", "screen_ocr": "画面文字",
           "official_summary": "官方摘要", "note_only": "笔记资料", "metadata_only": "基础信息",
           "unavailable": "未取得资料", "board": "视频故事板"}
SAFE_TITLES.update(SUMMARY.values())
SOURCES = {
    "auto_read": "自动解析", "overseas_read": "海外工具", "article_read": "文章工具",
    "xiaohongshu_read": "小红书工具", "card_unpacker": "卡片解包", "discussion_cache": "讨论缓存",
    "bili_surf": "自主观看", "douyin_surf": "自主观看", "tieba_dive": "贴吧摘要", "xhs_surf": "小红书笔记",
    "native_video": "原生视频", "daily_brief": "早报正文", "channels": "视频号", "rewatch": "按秒重看",
}
STATUS = {"完成", "受限", "失败", "历史", "命中", "已返回"}
# Never preserve share paths, signed parameters, user names or arbitrary hosts.
HOME = dict(bilibili="www.bilibili.com", douyin="www.douyin.com", kuaishou="www.kuaishou.com",
            weibo="weibo.com", tieba="tieba.baidu.com", zhihu="www.zhihu.com",
            xiaohongshu="www.xiaohongshu.com", wechat_article="mp.weixin.qq.com",
            youtube="www.youtube.com", x="x.com", reddit="www.reddit.com", tiktok="www.tiktok.com")

_FAVORITES_LOCK = Lock()
_PLATFORM_KEYS = {
    "b站": "bilibili", "bili": "bilibili", "bilibili": "bilibili", "哔哩哔哩": "bilibili",
    "douyin": "douyin", "抖音": "douyin", "tieba": "tieba", "贴吧": "tieba",
    "xiaohongshu": "xiaohongshu", "小红书": "xiaohongshu", "xhs": "xiaohongshu",
    "brief": "hot", "hot": "hot", "热榜": "hot", "热点": "hot", "rss": "hot", "daily_brief": "hot",
    "weibo": "hot", "zhihu": "hot", "web": "hot", "微博": "hot", "知乎": "hot",
}
_TEMP_BUCKETS = (
    ("video_visual_tmp", "视频临时下载"), ("xhs_media_tmp", "小红书临时下载"),
    ("audio", "临时音轨"), ("storyboards", "视频故事板"), ("rewatch_cache", "重看缓存"),
)
_MEDIA_FILE = re.compile(
    r"\.(?:mp4|webm|mkv|mov|flv|m4s|m4a|aac|wav|mp3|opus|ogg|flac|jpe?g|webp|png|gif)(?:\.part|\.tmp)?$", re.I)
_PROTECTED = re.compile(
    r"^\.|(?:^|[._-])(?:db|sqlite\d*|dpapi|json[l5]?|log[s]?|cookies?|login|session|auth|config|"
    r"settings?|secrets?|credentials?|tokens?|profile|qr(?:code)?|ini|toml|ya?ml|env|conf)(?:$|[._-])", re.I)


def parsed(services, record, started, route="auto_read", platform=""):
    save = getattr(services, "record_media", None)
    if not save:
        return
    site = record.get("platform") or platform
    basis = record.get("evidence_level") if record.get("evidence_level") in ("unavailable", "metadata_only") else record.get("basis")
    video = (site in ("youtube", "tiktok", "bilibili") or record.get("video_post")
             or record.get("douyin_video") or record.get("note_type") == "video")
    status = "失败" if basis == "unavailable" else "受限" if basis == "metadata_only" or (
        video and basis == "note_only" and not record.get("board")) else "完成"
    save("video" if video else "media", "wechat_article" if site == "wechat" else site,
         SUMMARY.get("board" if record.get("board") else basis, ""), route, started, status=status)


async def observed(services, platform, route, operation):
    started = time.monotonic()
    try:
        result = await operation
    except Exception:
        parsed(services, {"basis": "unavailable"}, started, route, platform)
        raise
    parsed(services, result, started, route, platform)
    return result


def _load(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return None


def _write_snapshot(path, data):
    """Atomically replace one plugin-owned JSON snapshot without a shared staging filename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    file = NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False)
    tmp = Path(file.name)
    try:
        with file:
            file.write(json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf8"))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _public_label(value, limit=240):
    if not isinstance(value, str):
        return ""
    text = re.sub(r"(?i)https?://\S+|(?:cookie|authorization|(?:access[_-]?)?token|api[_-]?key|password|"
                  r"secret|session[_-]?id)\s*[:=].*|\bbearer\s+\S+", "", value)
    return re.sub(r"\d{6,}", "***", " ".join(text.split()))[:limit]


def _favorite(item):
    from .core.share_gate import normalized_url
    from .daily_brief_web import _display_url

    raw = item.get("url") or item.get("canonical_url") or ""
    url = _display_url(raw)
    if raw and not url:
        raise ValueError("无效的收藏链接")
    name = str(item.get("platform") or item.get("site") or "").replace(" ", "").casefold()
    platform = _PLATFORM_KEYS.get(name)
    if not platform and not name:
        host = urlsplit(url).hostname or ""
        platform = next((key for key in ("bilibili", "douyin", "tieba", "xiaohongshu")
                         if host in (HOME[key], HOME[key].removeprefix("www."))), "hot")
    if not platform:
        raise ValueError("不支持的收藏平台")
    identity = item.get("bvid") or item.get("aweme_id") or item.get("tid") or item.get("note_id")
    identity = str(identity or item.get("id") or item.get("item_id") or "").strip()
    source = _public_label(item.get("source"), 64)
    title = _public_label(item.get("title"))
    if not url and not identity and title:
        # A redacted card must remain local. Its digest is never a platform-specific URL.
        identity = source + "\n" + title
    elif not url:
        if not re.fullmatch(r"[\w:-]{1,160}", identity):
            raise ValueError("收藏需要条目标识或链接")
        prefix = {"bilibili": "https://www.bilibili.com/video/", "douyin": "https://www.douyin.com/video/",
                  "tieba": "https://tieba.baidu.com/p/", "xiaohongshu": "https://www.xiaohongshu.com/explore/"}
        if platform in prefix:
            url = prefix[platform] + identity
    canonical = normalized_url(url) or identity
    # Only reduce recognized content routes. For short links and generic news, keep the full normalized URL.
    paths = {"bilibili": r"/video/([\w-]+)", "douyin": r"/(?:video|note)/([\w-]+)",
             "xiaohongshu": r"/(?:explore|discovery/item)/([\w-]+)", "tieba": r"/p/([\w-]+)"}
    parts = urlsplit(url)
    if (platform in paths and parts.hostname in (HOME[platform], HOME[platform].removeprefix("www."))
            and (match := re.fullmatch(paths[platform], parts.path.rstrip("/")))):
        canonical = match[1]
        if platform == "bilibili":
            page = parse_qs(parts.query).get("p", [str(item.get("page") or 1)])[0]
            if page.isdecimal() and len(page) <= 6 and int(page) > 1:
                canonical += f"?p={int(page)}"
                if not raw:
                    url += f"?p={int(page)}"
    key = f"{platform}:" + sha256(canonical.encode()).hexdigest()[:24]
    title = title or PLATFORMS.get(platform, "热榜条目")
    summary = _public_label(item.get("summary") or item.get("snippet") or item.get("note"), 1000)
    prompt = _public_label(item.get("chat_prompt"), 600) or f"聊聊这条收藏《{title}》"
    return {"key": key, "platform": platform, "title": title, "url": url, "summary": summary,
            **({"source": source} if source else {}),
            "saved_at": time.time(), "chat_prompt": f"{prompt} {url}".strip()}


def can_clean_media():
    """Do not advertise deletion where ordinary open handles cannot be excluded."""
    if os.name != "nt":
        return False
    try:
        import pywintypes
        import win32con
        import win32file
    except ImportError:
        return False
    return hasattr(win32file, "SetFileInformationByHandle") and hasattr(win32file, "FileDispositionInfo")


def _unlink_media(path, expected):
    """Remove exactly the verified, exclusively opened file, never a redirected name."""
    if not can_clean_media():
        return False
    import pywintypes
    import win32con
    import win32file

    try:
        handle = win32file.CreateFile(str(path), win32con.DELETE, 0, None, win32file.OPEN_EXISTING,
                                      win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
        try:
            actual = win32file.GetFileInformationByHandle(handle)
            final = win32file.GetFinalPathNameByHandle(handle, 0).removeprefix("\\\\?\\")
            if (Path(final) != path or actual[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT or actual[7] != 1
                    or (actual[8] << 32 | actual[9]) != expected.st_ino):
                return False
            win32file.SetFileInformationByHandle(handle, win32file.FileDispositionInfo, True)
            return True
        finally:
            handle.Close()
    except pywintypes.error:
        return False


def _clean(row):
    if not isinstance(row, dict):
        return
    cat, site, route = (str(row.get(k)) for k in ("cat", "site", "route"))
    if cat not in CATEGORIES or route not in ROUTES:
        return
    stamp = row.get("at")
    if type(stamp) not in (int, float) or not 86400 < stamp <= time.time() + 60:
        return
    ms = row.get("ms")
    return dict(at=stamp, site=site if site in PLATFORMS else "", cat=cat, route=route,
                summary=str(row.get("summary")) if str(row.get("summary")) in SAFE_TITLES else CATEGORIES[cat],
                status=row.get("status") if str(row.get("status")) in STATUS else "已返回",
                ms=ms if type(ms) is int and 0 <= ms < 1000000 else None,
                hit=row.get("hit") is True)


def surf_history(folder):
    # Public summaries are separate from foreground reads. Never load post bodies or identities.
    found_bili = False
    for site, name, sql, route in (
        ("bilibili", "bili_surf.sqlite3", "SELECT watched_at FROM watch_memory ORDER BY watched_at DESC LIMIT 20", "bili_surf"),
        ("tieba", "tieba_dive/tieba_dive.sqlite3", "SELECT ts FROM digests ORDER BY ts DESC LIMIT 20", "tieba_dive"),
    ):
        path = folder / name
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                for stamp, in db.execute(sql):
                    if site == "bilibili":
                        found_bili = True
                    yield dict(at=stamp, site=site, cat="surf", route=route, status="历史")
        except (OSError, sqlite3.Error):
            continue
    if not found_bili:
        watches = _load(folder / "watch_log.json")
        for row in watches[-20:] if isinstance(watches, list) else ():
            try:
                stamp = datetime.fromisoformat(row["time"]).timestamp()
            except (KeyError, ValueError, TypeError, OverflowError, OSError):
                continue
            yield dict(at=stamp, site="bilibili", cat="surf", route="bili_surf", status="历史")
    for site, route, name in (("douyin", "douyin_surf", "douyin_watch.json"),
                              ("xiaohongshu", "xhs_surf", "xhs_watch.json")):
        data = _load(folder / name)
        if isinstance(data, dict) and isinstance(data.get("history"), list):
            for r in data["history"][-20:]:
                if isinstance(r, dict):
                    yield dict(at=r.get("at"), site=site, cat="surf", route=route, status="历史")


def _legacy(folder):
    data = _load(folder / "video_discussion_context.json")
    sessions = data.get("sessions") if isinstance(data, dict) else None
    for records in sessions.values() if isinstance(sessions, dict) else ():
        for r in records if isinstance(records, list) else ():
            if not isinstance(r, dict):
                continue
            site = r.get("platform") or ("bilibili" if r.get("bvid") else "")
            video = r.get("bvid") or r.get("video_post") or r.get("douyin_video") or r.get("note_type") == "video"
            yield dict(at=r.get("read_at"), site="wechat_article" if site == "wechat" else site,
                       cat="video" if video else "media", summary=SUMMARY.get(str(r.get("basis"))),
                       route="discussion_cache", status="历史")


class MediaActivity:
    def __init__(self, data_dir=None):
        self.path = Path(data_dir) / "media_activity.json" if data_dir else None
        self._favorites_path = self.path.with_name("favorites.json") if self.path else None
        self._favorites = []
        self.rows = deque(maxlen=200)
        self.last_engine = ""
        self.day = None
        self._writer = None
        self._dirty = False
        if self.path:
            data = _load(self.path)
            source = data if isinstance(data, list) else _legacy(self.path.parent)
            rows = [r for item in source if (r := _clean(item))]
            self.rows.extend((r, "") for r in sorted(rows, key=lambda r: -r["at"])[:200])

    def today(self):
        day = datetime.now().date()
        if self.day != day:
            self.day = day
            self.counts = dict.fromkeys((*CATEGORIES, "cache_hit"), 0)
            for row, _ in self.rows:
                if row["status"] != "历史" and datetime.fromtimestamp(row["at"]).date() == day:
                    self.counts[row["cat"]] += 1
                    self.counts["cache_hit"] += row["hit"]
        return self.counts

    def record(self, cat, platform, title, route, started_at, *, reference="", cache_hit=False, status="完成"):
        if cat not in CATEGORIES:
            return
        engine = route if route in ROUTES else "auto_read"
        if cat == "video":
            self.last_engine = engine
        counts = self.today()
        counts[cat] += 1
        counts["cache_hit"] += bool(cache_hit)
        row = _clean(dict(at=time.time(), site=platform, cat=cat, summary=title, route=engine,
                          status="命中" if cache_hit else status, hit=bool(cache_hit),
                          ms=max(0, round((time.monotonic() - started_at) * 1000))))
        self.rows.appendleft((row, reference))
        if self.path:
            self._dirty = True
            if not self._writer or self._writer.done():
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    self._save([r for r, _ in self.rows])
                else:
                    self._writer = loop.create_task(self._flush())

    def _save(self, rows):
        try:
            _write_snapshot(self.path, rows)
        except OSError:
            if logger is not None:
                logger.warning("Media activity snapshot unavailable")

    async def _flush(self):
        while self._dirty:
            self._dirty = False
            await finish_thread(self._save, [r for r, _ in self.rows])

    async def close(self):
        if self._writer:
            await self._writer

    async def feeds(self, refs):
        history = await finish_thread(lambda: list(surf_history(self.path.parent))) if self.path else []
        return self.items(refs, history)

    def items(self, refs, history=()):
        rows = list(self.rows)
        # Live Bili surf already records the read, before the watch is committed.
        first = min((r["at"] for r, _ in rows if r["route"] == "bili_surf"), default=float("inf"))
        for source in history:
            r = _clean(source)
            if r and (r["route"] != "bili_surf" or r["at"] < first):
                rows.append((r, ""))
        result = []
        for r, ref in sorted(rows, key=lambda pair: -pair[0]["at"]):
            label = PLATFORMS.get(r["site"], "媒体")
            source = SOURCES.get(r["route"], CATEGORIES[r["cat"]])
            host = HOME.get(r["site"])
            result.append(dict(ts=datetime.fromtimestamp(r["at"]).strftime("%m-%d %H:%M:%S"),
                               cat=r["cat"], platform=label, title=f"{label} · {r['summary']}",
                               route=r["route"], source=source, status=r["status"], ms=r["ms"],
                               url=f"https://{host}/" if host else "", rewatch=bool(ref and ref in refs)))
        return result

    def cache_platforms(self):
        return {ref: PLATFORMS.get(row["site"], "视频") for row, ref in reversed(self.rows) if ref}

    def _saved_items(self):
        path = self._favorites_path
        if not path:
            return list(self._favorites)
        if not path.exists():
            return []
        rows = _load(path) if not path.is_symlink() else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("key") for row in rows):
            raise ValueError("收藏文件不可读，已保留原文件")
        return rows

    def list_favorites(self, limit: int = 100) -> list[dict]:
        """Return newest first and never expose mutable references to stored entries."""
        with _FAVORITES_LOCK:
            return [row.copy() for row in self._saved_items()[:max(0, limit)]]

    def toggle_favorite(self, item: dict) -> dict:
        """Toggle a canonical content link, or remove an existing item by its saved key."""
        if not isinstance(item, dict):
            raise ValueError("无效的收藏条目")
        with _FAVORITES_LOCK:
            rows = self._saved_items()
            saved = None if item.get("key") and not item.get("url") and not item.get("title") else _favorite(item)
            key = saved["key"] if saved else item["key"]
            current = next((row for row in rows if row["key"] == key), None)
            if current is not None:
                rows.remove(current)
            elif saved is not None:
                rows.insert(0, saved)
            else:
                raise ValueError("未找到该收藏")
            if self._favorites_path:
                _write_snapshot(self._favorites_path, rows)
            else:
                self._favorites = rows
            return {"favorited": current is None, "key": key, "count": len(rows), "item": (current or saved).copy()}

    def _temp_storage(self, clean):
        # Only fixed children of this plugin's data directory. Never walk system temp or browser profiles.
        base = self.path.parent.absolute() if self.path else None
        buckets = []
        skipped = 0
        for name, label in _TEMP_BUCKETS:
            bucket = {"name": name, "label": label, "bytes": 0, "files": 0}
            buckets.append(bucket)
            pending = [base / name] if base else []
            while pending:
                directory = pending.pop()
                try:
                    parent = directory.lstat()
                    if (not stat.S_ISDIR(parent.st_mode)
                            or getattr(parent, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or directory.resolve(strict=True) != directory):
                        skipped += 1
                        continue
                    entries = list(directory.iterdir())
                    if any(entry.name.casefold() == ".owner.lock" for entry in entries):
                        skipped += 1
                        continue
                except FileNotFoundError:
                    continue
                except (OSError, RuntimeError):
                    skipped += 1
                    continue
                for entry in entries:
                    try:
                        info = entry.lstat()
                        if (_PROTECTED.search(entry.name) or stat.S_ISLNK(info.st_mode)
                                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            skipped += 1
                            continue
                        if name == "audio":
                            # yt-dlp moves the completed track between download and ASR without a job marker.
                            if ((directory == base / name and not entry.name.startswith(("audio-", "ytdlp-")))
                                    or info.st_mtime > time.time() - 3600):
                                skipped += 1
                                continue
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(entry)
                            continue
                        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _MEDIA_FILE.search(entry.name)
                                or entry.resolve(strict=True) != entry):
                            skipped += 1
                            continue
                        if clean and not _unlink_media(entry, info):
                            skipped += 1
                            continue
                        bucket["bytes"] += info.st_size
                        bucket["files"] += 1
                    except (OSError, RuntimeError, ImportError):
                        skipped += 1
        size = sum(row["bytes"] for row in buckets)
        count = sum(row["files"] for row in buckets)
        if clean:
            return {"freed_bytes": size, "removed_files": count, "skipped": skipped}
        return {"total_bytes": size, "file_count": count, "buckets": buckets}

    def scan_temp_storage(self) -> dict:
        return self._temp_storage(False)

    def clean_temp_storage(self) -> dict:
        return self._temp_storage(True)
