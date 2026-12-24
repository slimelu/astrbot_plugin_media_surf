"""High-level Bilibili API helpers.

Each function takes a `BilibiliHTTPClient` (allowing dependency-injection
in tests) and returns typed dataclasses from `core.types` instead of raw
dicts. Errors propagate as exceptions from `core.exceptions`.
"""

from __future__ import annotations

import asyncio
import re

from ..cache.lru_ttl import LRUTTLCache
from ..core.constants import (
    API_BASE,
    DEFAULT_USER_AGENT,
    ENDPOINT_SEARCH_TYPE,
    ENDPOINT_SEARCH_TYPE_WBI,
    ENDPOINT_VIEW,
    VIDEO_INFO_CACHE_MAX,
    VIDEO_INFO_CACHE_TTL_SECONDS,
)
from ..core.exceptions import MediaSurfError
from ..core.logging import get_logger
from ..core.types import (
    SearchResult,
    SearchVideoItem,
    VideoInfo,
)
from ..public_http import as_dict, as_list
from .client import BilibiliHTTPClient
from .wbi import sign_params

logger = get_logger("MediaSurf/API")

_HIGHLIGHT_RE = re.compile(r'</?em[^>]*>')
_HOT_COMMENTS_TIMEOUT = 2.5


def _strip_highlight(text: str) -> str:
    """Remove `<em class="keyword">` tags wrapping the search query."""

    return _HIGHLIGHT_RE.sub("", text or "")


def _count(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _normalize_pic(pic: str) -> str:
    if pic.startswith("//"):
        return "https:" + pic
    return pic


# Cache scope: per-process. We don't bind it to a client instance so
# different short-lived BilibiliHTTPClients (e.g. in tests) still benefit.
_video_info_cache: LRUTTLCache[str, VideoInfo] = LRUTTLCache(
    max_size=VIDEO_INFO_CACHE_MAX, ttl_seconds=VIDEO_INFO_CACHE_TTL_SECONDS
)


def video_info_cache_size() -> int:
    return len(_video_info_cache)


async def clear_video_info_cache() -> None:
    await _video_info_cache.clear()


# ──────────────────────────── reading ───────────────────────────────


async def get_video_info(client: BilibiliHTTPClient, bvid: str) -> VideoInfo:
    """Fetch /x/web-interface/view for a BV or av identifier."""

    av = re.fullmatch(r"av([0-9]{1,20})", bvid, re.IGNORECASE)
    params = {"aid": int(av[1])} if av else {"bvid": bvid}

    async def fetch() -> VideoInfo:
        payload = await client.request_json("GET", ENDPOINT_VIEW, params=params)
        data = as_dict(payload.get("data"))
        if not data:
            raise MediaSurfError("B 站视频信息为空，请稍后重试")
        owner = as_dict(data.get("owner"))
        stat = as_dict(data.get("stat"))
        return VideoInfo(
            bvid=str(data.get("bvid") or ("" if av else bvid)),
            title=str(data.get("title", "")),
            pic=_normalize_pic(str(data.get("pic", ""))),
            desc=str(data.get("desc", "")),
            pubdate=int(data.get("pubdate", 0) or 0),
            duration=int(data.get("duration", 0) or 0),
            owner_name=str(owner.get("name", "未知")),
            owner_mid=str(owner.get("mid", "")),
            view=_count(stat.get("view")),
            danmaku=_count(stat.get("danmaku")),
            like=_count(stat.get("like")),
            raw=data,
        )

    return await _video_info_cache.get_or_set(bvid, fetch)


async def get_video_playback(client: BilibiliHTTPClient, bvid: str, cid: str) -> dict[str, object]:
    """Fetch public DASH tracks through the shared client and guest fallback."""
    return await client.request_json(
        "GET", f"{API_BASE}/x/player/playurl",
        params={"bvid": bvid, "cid": cid, "qn": 64, "fnval": 4048, "fnver": 0, "fourk": 0},
    )


def _rank_comment_rows(rows: list, limit: int, *, message_limit: int = 180) -> list[tuple[str, list]]:
    ranked = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        message = " ".join(str(as_dict(row.get("content")).get("message") or "").split())
        if not message:
            continue
        name = " ".join(str(as_dict(row.get("member")).get("uname") or "未知").split())
        likes = _count(row.get("like"))
        children = as_list(row.get("replies"))
        identity = str(row.get("rpid_str") or row.get("rpid") or (name, message))
        if identity in ranked and not children:
            children = ranked[identity][2]
        ranked[identity] = (likes, f"{name[:40]}（赞 {likes}）：{message[:message_limit]}", children)
    top = sorted(ranked.values(), key=lambda entry: entry[0], reverse=True)[:limit]
    return [(line, children) for _, line, children in top]


async def get_hot_comments(client: BilibiliHTTPClient, info: VideoInfo) -> tuple[str, ...]:
    """Return up to eight hot comments with up to two inline replies each."""

    aid = info.raw.get("aid")
    if not aid:
        return ()
    try:
        async with asyncio.timeout(_HOT_COMMENTS_TIMEOUT):
            params = await sign_params({"oid": aid, "type": 1, "mode": 3}, client=client, retry=False)
            if "w_rid" not in params:
                return ()
            payload = await client.request_json(
                "GET", f"{API_BASE}/x/v2/reply/wbi/main", params=params,
                headers={"User-Agent": DEFAULT_USER_AGENT, "Referer": info.url}, retry=False,
            )
        data = payload.get("data") or {}
        rows = [*(data.get("replies") or []), *(data.get("top_replies") or [])]
        return tuple(
            "\n".join([line, *(f"  ↳ {reply}" for reply, _ in _rank_comment_rows(children, 2, message_limit=90))])
            for line, children in _rank_comment_rows(rows, 8)
        )
    except (MediaSurfError, TimeoutError, AttributeError, ValueError, TypeError):
        return ()


async def search_videos(
    client: BilibiliHTTPClient,
    keyword: str,
    *,
    page: int = 1,
    page_size: int = 20,
    order: str = "totalrank",
    duration: int = 0,
    tids: int = 0,
) -> SearchResult | None:
    params = {
        "search_type": "video",
        "keyword": keyword,
        "page": page,
        "page_size": page_size,
        "order": order,
        "duration": duration,
        "tids": tids,
    }
    signed = await sign_params(params, client=client)

    payload: dict[str, object] | None = None
    endpoint_candidates = (
        ((ENDPOINT_SEARCH_TYPE_WBI, signed), (ENDPOINT_SEARCH_TYPE, params))
        if "w_rid" in signed
        else ((ENDPOINT_SEARCH_TYPE, params),)
    )
    for endpoint, qparams in endpoint_candidates:
        try:
            logger.debug(f"search_videos keyword={keyword} endpoint={endpoint} page={page}")
            candidate = await client.request_json("GET", endpoint, params=qparams)
        except MediaSurfError as exc:
            logger.warning(f"search_videos endpoint={endpoint} failed: {exc}; fallback")
            continue
        raw = ((candidate.get("data") or {}).get("result") or [])
        if raw:
            payload = candidate
            break
        logger.debug(f"search_videos endpoint={endpoint} returned empty result; fallback")
        payload = candidate
    if payload is None:
        return None

    data = payload.get("data") or {}
    raw_results = data.get("result") or []
    items: list[SearchVideoItem] = []
    for r in raw_results:
        if not isinstance(r, dict) or r.get("type") != "video":
            continue
        try:
            item = SearchVideoItem(
                bvid=str(r.get("bvid", "")),
                aid=int(r.get("aid", 0) or 0),
                title=_strip_highlight(str(r.get("title", ""))),
                author=str(r.get("author", "")),
                mid=int(r.get("mid", 0) or 0),
                pic=_normalize_pic(str(r.get("pic", ""))),
                description=str(r.get("description", "")),
                play=int(r.get("play", 0) or 0),
                danmaku=int(r.get("danmaku", 0) or 0),
                like=int(r.get("like", 0) or 0),
                favorites=int(r.get("favorites", 0) or 0),
                duration=str(r.get("duration", "")),
                pubdate=int(r.get("pubdate", 0) or 0),
                tag=str(r.get("tag", "")),
            )
        except (TypeError, ValueError, OverflowError) as error:
            logger.debug("Skipping malformed video search row (%s)", type(error).__name__)
            continue
        items.append(item)
    return SearchResult(
        results=tuple(items),
        num_results=int(data.get("numResults", len(items))),
        page=int(data.get("page", page)),
        num_pages=int(data.get("numPages", 0)),
    )
