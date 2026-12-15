"""Anonymous handheld shares. Each hop must remain a work or an allowed CDN."""
import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from .douyin import VIDEO_BYTES, _REDIRECTS, _UA
from .public_http import bounded_chunks, direct_session, https_url, public_target, read_text

ERRORS = (aiohttp.ClientError, OSError, TimeoutError, ValueError, RecursionError)
_WALL = re.compile(
    r"""__ac_nonce|captcha[-_ ]?(?:container|verify|challenge)|verify[-_]center|"""
    r"""(?:id|class)=["'](?:captcha|login-wall|verify-wrap|geetest|secverify)\b|"""
    r"安全验证|访问验证|请完成验证|滑块验证|请输入验证码|登录后(?:才可|方可|可)?(?:观看|查看)|"
    r"请先登录|请登录后|访问过于频繁|操作过于频繁|请拖动滑块|访问异常|验证码验证|"
    r"<title[^>]*>\s*(?:登录|验证|请登录|验证码|captcha|sign in|log in)", re.I,
)
# Only fill in missing schemes at a token boundary, never inside another URL.
_BARE = re.compile(r"(^|[\s，。！【（：>])((?:v|www|m)\.(?:douyin|kuaishou)\.com/|"
                   r"(?:www\.)?iesdouyin\.com/|(?:douyin|kuaishou)\.com/)", re.I)


def share_text(text):
    return _BARE.sub(r"\1https://\2", text)


class Blocked(ValueError):
    """Stop trying alternate media addresses on a verification response."""


def share_url(raw, domains):
    if not isinstance(raw, str):
        return ""
    # Tracking parameters are discarded at entry, preserved on actual redirects.
    raw = re.split(r"[?#]", raw, maxsplit=1)[0]
    return clean_url(re.sub(r"[\u200b\ufe0f\U0001f000-\U0001faff]+$", "", raw), domains)


def clean_url(raw, domains):
    if not isinstance(raw, str) or not raw.isascii() or "\\" in raw or re.search(r"[\x00-\x20\x7f]", raw):
        return ""
    url = https_url(raw, domains)
    if not url or not re.fullmatch(r"[a-z0-9.-]+", urlsplit(url).hostname):
        return ""
    return url


@asynccontextmanager
async def _response(start, validate, referer=""):
    headers = {"User-Agent": _UA, "Accept-Encoding": "identity"}
    if referer:
        headers["Referer"] = referer
    async with direct_session(headers) as session:
        url = start
        for _ in range(5):
            if (not url or not validate(url)
                    or re.search(r"/(?:captcha|verify|login|passport)(?:/|$)", urlsplit(url).path, re.I)):
                raise Blocked("invalid share hop")
            async with session.get(public_target(url), allow_redirects=False, auto_decompress=False) as response:
                if response.status in _REDIRECTS:
                    loc = response.headers.get("Location")
                    if not loc or re.search(r"[\x00-\x20\\\x7f]", loc):
                        raise Blocked("invalid redirect")
                    url = urljoin(url, loc)
                    continue
                if response.status in (401, 403, 429):
                    raise Blocked("public share blocked")
                if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("public share unavailable")
                yield url, response
                return
    raise ValueError("redirect limit")


async def page(start, validate):
    async with asyncio.timeout(10), _response(start, validate) as (final, response):
        body = await read_text(response, 2 * 1024**2)
        if _WALL.search(body):
            raise ValueError("verification required")
        return final, body


async def download(url, path, domains, referer, max_bytes):
    """Keep signed MP4 addresses intact. Never hand a remote URL to ffmpeg."""
    def valid(value):
        return clean_url(value, domains) == value

    path = Path(path)
    created = complete = False
    try:
        async with asyncio.timeout(12), _response(url, valid, referer) as (_, response):
            if response.content_type not in ("video/mp4", "application/mp4", "application/octet-stream"):
                raise Blocked("unexpected media type")
            with path.open("xb") as dest:
                created = True
                header = bytearray()
                async for chunk in bounded_chunks(response, min(VIDEO_BYTES, max_bytes)):
                    if len(header) < 8:
                        header.extend(chunk[:8 - len(header)])
                        if len(header) == 8 and header[4:] != b"ftyp":
                            raise Blocked("invalid MP4")
                    dest.write(chunk)
                if dest.tell() < 16:
                    raise Blocked("short MP4")
        complete = True
    finally:
        if created and not complete:
            path.unlink(missing_ok=True)
