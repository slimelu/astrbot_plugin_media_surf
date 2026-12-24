"""Resolve public Douyin shares and read item metadata from mobile SSR."""

import asyncio
import json
import re
import sys
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp
from yarl import URL

from .core.logging import get_logger
from .public_http import (
    PublicResolver, as_dict, as_list, bounded_chunks, direct_session, embedded_json,
    https_url, read_json, read_text,
)

logger = get_logger("MediaSurf/Douyin")
_SHARE = "https://www.iesdouyin.com/share/"
_REFERER = "https://www.douyin.com/"
_HOSTS = {"douyin.com", "www.douyin.com", "iesdouyin.com", "www.iesdouyin.com"}
_SHORT = "v.douyin.com"
_API = "https://www.iesdouyin.com/web/api/v2/aweme/iteminfo/"
_PATH = re.compile(r"/(?:share/)?(video|note|slides)/(\d{5,24})/?")
_VIDEO_DOMAINS = (*_HOSTS, "douyinvod.com", "douyinstatic.com", "bytecdn.cn", "byteimg.com",
                  "amemv.com", "snssdk.com", "ixigua.com")
_REDIRECTS = {301, 302, 303, 307, 308}
VIDEO_BYTES = 60 * 1024 * 1024
_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
       "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
_STATS = {"digg_count": "点赞", "comment_count": "评论", "collect_count": "收藏",
          "share_count": "分享", "play_count": "播放"}


def target(url):
    safe = https_url(url, (*_HOSTS, _SHORT))
    if safe:
        parsed = urlsplit(safe)
        if parsed.netloc == _SHORT and re.fullmatch(r"/[A-Za-z0-9_-]+/?", parsed.path):
            return f"https://{_SHORT}/{parsed.path.strip('/')}/"
        if parsed.netloc in _HOSTS and (match := _PATH.fullmatch(parsed.path)):
            kind = "note" if match[1] == "slides" else match[1]
            return f"{_SHARE}{kind}/{match[2]}/"


def _picture(value):
    data = as_dict(value)
    choices = (value, *as_list(data.get("url_list")), *as_list(data.get("download_url_list")),
               *as_list(as_dict(data.get("display_image")).get("url_list")))
    return next((url for raw in choices if (url := https_url(raw, ("douyinpic.com", "byteimg.com")))), "")


def _video_url(value):
    safe = https_url(value, _VIDEO_DOMAINS)
    if not safe:
        return ""
    parts = urlsplit(safe)
    path = re.sub(r"^(/aweme/v1/)playwm(?=/|$)", r"\1play", parts.path)
    return parts._replace(path=path).geturl()


def _video_urls(item):
    video = as_dict(item.get("video"))
    play_addr = as_dict(video.get("play_addr") or video.get("playAddr"))
    addresses = [play_addr, *(
        as_dict(row).get("play_addr") for row in as_list(video.get("bit_rate") or video.get("bitRate"))[:8]
    ), video.get("play_addr_h264")]
    candidates = []
    for address in addresses:
        data = as_dict(address)
        candidates.extend([address, *as_list(data.get("url_list") or data.get("urlList"))[:8]])
    uri = play_addr.get("uri")
    if isinstance(uri, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,90}", uri):
        candidates.append(f"https://www.iesdouyin.com/aweme/v1/play/?video_id={uri}&ratio=720p")
    return list(dict.fromkeys(filter(None, map(_video_url, candidates))))[:6]


def _find_item(payload, aweme_id):
    nodes = deque([payload])
    for _ in range(2500):
        if not nodes:
            break
        value = nodes.popleft()
        if isinstance(value, dict):
            if str(value.get("aweme_id") or value.get("awemeId")) == aweme_id:
                return value
            nodes.extend(v for v in value.values() if isinstance(v, (dict, list)))
        elif isinstance(value, list):
            nodes.extend(value[:100])
    raise ValueError("missing matching item")


def parse_html(page, url):
    path = _PATH.fullmatch(urlsplit(url).path)
    if not path:
        raise ValueError("missing item data")
    try:
        payload = embedded_json(page, r"\b_ROUTER_DATA\s*=\s*")
        return _record(_find_item(payload, path[2]), url, path[1])
    except ValueError:
        if match := re.search(r'<script\b[^>]*\bid=["\']RENDER_DATA["\'][^>]*>(.*?)</script>', page, re.S):
            payload = json.loads(unquote(match[1].strip()))
            return _record(_find_item(payload, path[2]), url, path[1])
    raise ValueError("missing matching item")


class _OpenGraph(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            fields = dict(attrs)
            field = fields.get("property")
            if field in {"og:title", "og:description", "og:image", "og:video", "og:video:secure_url"}:
                self.meta[field] = fields.get("content") or ""


def _open_graph_record(page, url, kind):
    tags = _OpenGraph()
    tags.feed(page)
    title = tags.meta.get("og:title", "").strip()[:160]
    caption = tags.meta.get("og:description", "").strip()[:2000]
    cover = _picture(tags.meta.get("og:image"))
    stream = _video_url(tags.meta.get("og:video:secure_url")) or _video_url(tags.meta.get("og:video"))
    if title and (caption or cover or stream):
        return dict(platform="douyin", basis="post", url=url, referer=_REFERER, title=title,
                    text=caption or title, images=[cover] if cover else [], douyin_video=kind == "video",
                    video_urls=[stream] if stream and kind == "video" else [])
    return None


def _record(item, url, kind):
    caption = str(item.get("desc") or "").strip()
    images = as_list(item.get("images")) or as_list(item.get("slides"))
    pictures = list(map(_picture, images))  # Keep empty slots for numbered follow-ups.
    is_video = kind == "video" and not images
    if is_video:
        video = as_dict(item.get("video"))
        cover = _picture(video.get("origin_cover")) or _picture(video.get("cover"))
        pictures = [cover] if cover else []
    millis = as_dict(item.get("video")).get("duration")
    if type(millis) not in (int, float) or not 0 < millis <= sys.float_info.max:
        millis = None
    stats = as_dict(item.get("statistics"))
    metadata = [f"{label}：{stats[key]}" for key, label in _STATS.items() if type(stats.get(key)) is int]
    title = str(item.get("title") or (caption.splitlines() or ["抖音作品"])[0])[:160]
    author = str(as_dict(item.get("author")).get("nickname") or "")
    return dict(platform="douyin", basis="post", url=url, referer=_REFERER, title=title,
                author=author, text=caption or title, metadata=metadata, images=pictures,
                duration=millis / 1000 if millis else None,
                douyin_video=is_video, video_urls=_video_urls(item) if is_video else [])


async def _download(session, url, destination, limit):
    for _ in range(4):
        if not url or _video_url(url) != url:
            raise ValueError("invalid video URL")
        async with session.get(URL(url, encoded=True), allow_redirects=False, auto_decompress=False) as response:
            if response.status in _REDIRECTS:
                url = _video_url(urljoin(url, response.headers.get("Location", "")))
                continue
            if (response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or response.content_type not in {"video/mp4", "application/mp4", "application/octet-stream"}):
                raise ValueError("video response unavailable")
            header = bytearray()
            async for chunk in bounded_chunks(response, limit):
                if len(header) < 8:
                    header.extend(chunk)
                    if len(header) < 8:
                        continue
                    if header[4:8] != b"ftyp":
                        raise ValueError("media is not MP4")
                    destination.write(header)
                else:
                    destination.write(chunk)
            if len(header) >= 8:
                return
            raise ValueError("empty video response")
    raise ValueError("too many media redirects")


async def fetch_video(url, path, *, max_bytes=VIDEO_BYTES):
    """Fetch one public MP4, refusing private IPs, wrong formats and oversized responses."""
    headers = {"User-Agent": _UA, "Referer": _REFERER, "Accept-Encoding": "identity"}
    resolver = PublicResolver()
    created = complete = False
    path = Path(path)
    try:
        timeout = aiohttp.ClientTimeout(total=20, connect=6, sock_read=8)
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=resolver), headers=headers, timeout=timeout,
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
        ) as session:
            with path.open("xb") as destination:
                created = True
                await _download(session, url, destination, max_bytes)
            complete = True
    finally:
        if created and not complete:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        await resolver.close()


async def _guest_cookie(session):
    try:
        async with asyncio.timeout(3), session.post(
            "https://ttwid.bytedance.com/ttwid/union/register/",
            json={"region": "cn", "aid": 1768, "needFid": False, "service": "www.ixigua.com",
                  "migrate_info": {"ticket": "", "source": "node"}, "cbUrlProtocol": "https", "union": True},
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            cookie = response.cookies.get("ttwid")
            return {"Cookie": "ttwid=" + cookie.value} if cookie else {}
    except (aiohttp.ClientError, TimeoutError):
        return {}


async def _read_item(session, final, headers):
    path = _PATH.fullmatch(urlsplit(final).path)
    if not path:
        raise ValueError("missing item ID")
    best = None
    desktop = f"https://www.douyin.com/{path[1]}/{path[2]}"
    for page_url in (final, desktop):
        try:
            async with asyncio.timeout(5), session.get(page_url, headers=headers, allow_redirects=False) as response:
                page = await read_text(response, 2 * 1024 * 1024)
            try:
                record = parse_html(page, final)
            except ValueError:
                record = _open_graph_record(page, final, path[1])
            if record:
                if record["video_urls"] or not record["douyin_video"] and record["images"]:
                    return record
                best = best or record
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            continue
    try:
        async with asyncio.timeout(3), session.get(
            _API, params={"item_ids": path[2]}, headers=headers, allow_redirects=False,
        ) as response:
            record = _record(_find_item(await read_json(response), path[2]), final, path[1])
        if best and record["video_urls"]:
            return {**best, "video_urls": record["video_urls"]}
        return best or record
    except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
        if best:
            return best
        raise ValueError("item unavailable") from None


async def read(url):
    final = None
    try:
        final = target(url)
        if not final:
            raise ValueError("invalid share URL")
        async with direct_session({"User-Agent": _UA}) as session:
            if urlsplit(final).hostname == _SHORT:
                for _ in range(3):
                    async with session.get(final, allow_redirects=False) as response:
                        location = response.headers.get("Location")
                        final = target(urljoin(final, location)) if response.status in _REDIRECTS and location else None
                    if not final or final.startswith(_SHARE):
                        break
                if not final or not final.startswith(_SHARE):
                    raise ValueError("short link returned no work")
            return await _read_item(session, final, await _guest_cookie(session))
    except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError) as exc:
        logger.warning("抖音作品读取失败 (%s)", type(exc).__name__)
        path = _PATH.fullmatch(urlsplit(final).path) if final else None
        return {"platform": "douyin", "basis": "unavailable", "url": url, "text": "暂时无法读取抖音作品",
                "douyin_video": bool(path and path[1] == "video")}
