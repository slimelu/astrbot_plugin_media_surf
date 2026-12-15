"""Resolve a shared WeChat Channels preview with the owner's Yuanbao session."""

import asyncio
import json
import math
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
from yarl import URL

from .public_http import PublicResolver, bounded_chunks

YUANBAO = "https://yuanbao.tencent.com"
CHANNELS = "https://channels.weixin.qq.com"
PREVIEW_PAGE = CHANNELS + "/finder-preview/pages/feed"
PREVIEW_API = CHANNELS + "/finder-preview/api/feed/get_feed_info"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
AUTH_MISSING = "元宝登录态还没配好，目前可以先看卡片封面。"
AUTH_EXPIRED = "元宝登录态可能已过期，重新登录后就能看短链正片。"
PREVIEW_UNAVAILABLE = "视频号预览不可用，可能已删除、不可见或预览链接已失效。"
NETWORK_ERROR = "视频号接口请求失败或超时。"
MEDIA_ERROR = "视频号媒体下载失败或超时。"
MEDIA_TOO_LARGE = "视频号媒体超过大小上限。"
_REDIRECT = {301, 302, 303, 307, 308}
_COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~\w-]+", re.ASCII)
_COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+")
_SHORT_PATH = re.compile(r"/sph/[A-Za-z0-9_-]{1,128}/?")
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")


class ChannelsError(Exception):
    """A fixed public message without request details."""


@dataclass(frozen=True)
class ChannelsFeed:
    video_url: str = field(default="", repr=False)
    image_urls: tuple[str, ...] = field(default=(), repr=False)
    cover_url: str = field(default="", repr=False)
    description: str = field(default="", repr=False)
    author: str = field(default="", repr=False)
    duration: float | None = None


def _split(value):
    if not isinstance(value, str) or not 0 < len(value) <= 8192:
        return None
    if any(not "!" <= char <= "~" or char in "\\#" for char in value):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and not parts.fragment
                and parts.port in (None, 443) and parts.username is None
                and parts.hostname and _HOST.fullmatch(parts.hostname)):
            return parts
    except ValueError:
        pass
    return None


def _preview_credentials(parts):
    if not parts or parts.hostname != "channels.weixin.qq.com":
        return None
    if parts.path.rstrip("/") != "/finder-preview/pages/feed":
        return None
    try:
        query = parse_qs(parts.query, max_num_fields=48)
    except ValueError:
        return None
    token = query.get("token", [])
    export_id = query.get("eid", query.get("exportId", []))
    if len(token) == len(export_id) == 1 and all(
        0 < len(value) <= 2048 and all("!" <= char <= "~" for char in value)
        for value in (token[0], export_id[0])
    ):
        return token[0], export_id[0]
    return None


def share_kind(value):
    parts = _split(value)
    if parts and parts.hostname == "weixin.qq.com" and _SHORT_PATH.fullmatch(parts.path):
        return "short"
    return "preview" if _preview_credentials(parts) else ""


def _media_url(value):
    parts = _split(value)
    if parts and parts.hostname.endswith((".qq.com", ".qpic.cn")):
        if parts.hostname != "channels.weixin.qq.com" or not parts.path.startswith("/finder-preview/"):
            return value
    return ""


@asynccontextmanager
async def _session():
    resolver = PublicResolver(error_message="视频号域名解析到非公网地址。")
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=resolver),
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=25, connect=8, sock_read=10),
            trust_env=False,
        ) as session:
            yield session
    finally:
        await resolver.close()


def load_cookie(auth_path):
    """Read the local JSON file, with no side effects or secret-bearing errors."""
    try:
        with Path(auth_path).open("rb") as source:
            raw = source.read(16_385)
        auth = json.loads(raw.decode("utf-8-sig")) if len(raw) <= 16_384 else None
    except (OSError, ValueError, RecursionError):
        raise ChannelsError(AUTH_MISSING) from None
    if not isinstance(auth, dict):
        raise ChannelsError(AUTH_MISSING)
    cookie = auth.get("cookie")
    if isinstance(cookie, str) and cookie.strip():
        if "\r" in cookie or "\n" in cookie:
            raise ChannelsError(AUTH_MISSING)
        pairs = [entry.strip().partition("=") for entry in cookie.strip().rstrip(";").split(";")]
    else:
        pairs = [(key, "=", auth.get(key)) for key in ("hy_user", "hy_token")]
    values = {}
    for name, equals, value in pairs:
        if (not equals or name in values or not _COOKIE_NAME.fullmatch(name)
                or not isinstance(value, str) or not _COOKIE_VALUE.fullmatch(value)):
            raise ChannelsError(AUTH_MISSING)
        values[name] = value
    if not {"hy_user", "hy_token"}.issubset(values):
        raise ChannelsError(AUTH_MISSING)
    return "; ".join(f"{name}={value}" for name, value in values.items())


async def _json_request(session, method, url, *, headers, payload=None, yuanbao=False):
    async with session.request(method, url, headers=headers, json=payload, allow_redirects=False) as response:
        if yuanbao and response.status in {401, 403}:
            raise ChannelsError(AUTH_EXPIRED)
        if not yuanbao and response.status in {400, 401, 403, 404, 410}:
            raise ChannelsError(PREVIEW_UNAVAILABLE)
        if response.status != 200 and (yuanbao or response.status != 201):
            raise ChannelsError(NETWORK_ERROR)
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            body.extend(chunk)
            if len(body) > 1024 * 1024:
                raise ChannelsError(NETWORK_ERROR)
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ChannelsError(NETWORK_ERROR)
        return data


def _headers(origin, referer):
    return {"Accept": "application/json", "User-Agent": USER_AGENT, "Origin": origin, "Referer": referer}


def _yuanbao_headers(cookie):
    return {**_headers(YUANBAO, YUANBAO + "/chat"), "X-Source": "web", "Cookie": cookie}


def _object(value):
    return value if isinstance(value, dict) else {}


async def _check_login(session, cookie):
    result = await _json_request(session, "GET", YUANBAO + "/api/getuserinfo",
                                 headers=_yuanbao_headers(cookie), yuanbao=True)
    anonymous = _object(result.get("anonUser")).get("isAnon")
    refresh = result.get("needRefreshToken")
    user_id = result.get("userId")
    if anonymous is True or refresh is True or (isinstance(user_id, str) and not user_id.strip()):
        raise ChannelsError(AUTH_EXPIRED)
    if anonymous is not False or refresh is not False or not isinstance(user_id, str):
        raise ChannelsError(NETWORK_ERROR)


async def check_login(auth_path):
    cookie = load_cookie(auth_path)
    try:
        async with _session() as session:
            await _check_login(session, cookie)
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError, RecursionError):
        raise ChannelsError(NETWORK_ERROR) from None


async def _exchange(session, source, auth_path):
    cookie = load_cookie(auth_path)
    result = await _json_request(
        session, "POST", YUANBAO + "/api/weixin/get_parse_result",
        headers=_yuanbao_headers(cookie), yuanbao=True,
        payload={"type": "video_channel_url", "url": source, "scene": 1},
    )
    parsed = _object(result.get("data"))
    credentials = _preview_credentials(_split(parsed.get("playable_url")))
    if result.get("code") not in (None, 0) or not credentials:
        await _check_login(session, cookie)
        raise ChannelsError("元宝没有解析出视频号预览，请检查分享链接。")
    return credentials, parsed


async def _get_feed(session, token, export_id):
    query = urlencode({"_rid": f"{int(time.time()):x}-{secrets.token_hex(4)}", "_pageUrl": PREVIEW_PAGE})
    referer_query = urlencode({"entry_card_type": 48, "comment_scene": 39, "appid": 0,
                               "token": token, "entry_scene": 0, "eid": export_id})
    return await _json_request(
        session, "POST", PREVIEW_API + "?" + query,
        headers=_headers(CHANNELS, PREVIEW_PAGE + "?" + referer_query),
        payload={"baseReq": {"generalToken": token}, "exportId": export_id},
    )


def _text(*values, limit):
    return next((value.strip()[:limit] for value in values if isinstance(value, str) and value.strip()), "")


def _duration(feed):
    for value in (feed.get("duration"), feed.get("mediaDuration"),
                  _object(feed.get("h264VideoInfo")).get("duration")):
        if not isinstance(value, bool) and isinstance(value, (float, int, str)):
            try:
                duration = float(value)
            except (ValueError, OverflowError):
                continue
            if math.isfinite(duration) and duration > 0:
                return duration
    return None


def _parse_feed(payload, parsed):
    data = _object(payload.get("data"))
    feed = _object(data.get("feedInfo"))
    for candidate in (data, feed):
        error = _object(candidate.get("errMsg"))
        if any(error.get(key) for key in ("type", "title", "content")):
            raise ChannelsError(PREVIEW_UNAVAILABLE)
    if payload.get("errCode") not in (None, 0) or not feed:
        raise ChannelsError(PREVIEW_UNAVAILABLE)

    video = ""
    if str(feed.get("mediaType")) in {"4", "None"}:
        candidates = (_object(feed.get("h264VideoInfo")).get("videoUrl"), feed.get("videoUrl"),
                      _object(feed.get("h265VideoInfo")).get("videoUrl"), feed.get("originVideoUrl"))
        video = next(filter(None, map(_media_url, candidates)), "")
    picture_list = feed.get("picInfo")
    if not isinstance(picture_list, list):
        picture_list = []
    pictures = tuple(dict.fromkeys(filter(None, (
        _media_url(_object(picture).get("url")) for picture in picture_list
    ))))[:8]
    cover = _media_url(feed.get("coverUrl")) or _media_url(parsed.get("cover_url"))
    images = pictures if str(feed.get("mediaType")) == "2" else ()
    cover = cover or next(iter(pictures), "")
    if not (video or images or cover):
        raise ChannelsError(PREVIEW_UNAVAILABLE)
    return ChannelsFeed(
        video_url=video, image_urls=images, cover_url=cover, duration=_duration(feed),
        description=_text(feed.get("description"), parsed.get("desc"), limit=700),
        author=_text(_object(data.get("authorInfo")).get("nickname"), parsed.get("author"), limit=100),
    )


async def resolve_share(url, auth_path):
    kind = share_kind(url)
    if not kind:
        raise ChannelsError("这条链接不是有效的视频号分享链接。")
    try:
        async with asyncio.timeout(24), _session() as session:
            if kind == "short":
                credentials, parsed = await _exchange(session, url, auth_path)
            else:
                credentials, parsed = _preview_credentials(_split(url)), {}
            return _parse_feed(await _get_feed(session, *credentials), parsed)
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError, RecursionError):
        raise ChannelsError(NETWORK_ERROR) from None


async def _download(session, url, destination, limit, kind):
    for _ in range(4):
        if not _media_url(url):
            raise ChannelsError(MEDIA_ERROR)
        async with session.get(URL(url, encoded=True), allow_redirects=False, auto_decompress=False,
                               headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}) as response:
            if response.status in _REDIRECT:
                location = response.headers.get("Location", "")
                if not location or any(not "!" <= char <= "~" or char == "\\" for char in location):
                    raise ChannelsError(MEDIA_ERROR)
                url = str(response.url.join(URL(location, encoded=True)))
                continue
            if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ChannelsError(MEDIA_ERROR)
            if not (response.content_type.startswith(kind + "/") or response.content_type == "application/octet-stream"):
                raise ChannelsError(MEDIA_ERROR)
            total = 0
            async for chunk in bounded_chunks(
                response, limit, error_type=ChannelsError, error_message=MEDIA_TOO_LARGE,
            ):
                total += destination.write(chunk)
            if not total:
                raise ChannelsError(MEDIA_ERROR)
            return
    raise ChannelsError(MEDIA_ERROR)


async def fetch_media(url, path, *, max_bytes=60 * 1024 * 1024, kind="video"):
    """Download only public HTTPS Tencent media to a caller-owned temporary path."""
    if kind not in {"video", "image"} or max_bytes <= 0 or not _media_url(url):
        raise ChannelsError(MEDIA_ERROR)
    path = Path(path)
    created = complete = False
    try:
        async with asyncio.timeout(25), _session() as session:
            with path.open("xb") as destination:
                created = True
                await _download(session, url, destination, max_bytes, kind)
            complete = True
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
        raise ChannelsError(MEDIA_ERROR) from None
    finally:
        if created and not complete:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
