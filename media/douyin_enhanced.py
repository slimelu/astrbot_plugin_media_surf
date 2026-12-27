"""Use Douyin's public share page, without device registration or challenge retries."""
import json
import re
from urllib.parse import unquote, urlsplit

from . import domestic_http as http, douyin as base
from .public_http import as_dict, as_list, embedded_json

_HOSTS = (*base._HOSTS, base._SHORT, "m.douyin.com")
_IMAGES = ("douyinpic.com", "byteimg.com")


def target(value):
    safe = http.share_url(value, _HOSTS)
    parsed = urlsplit(safe)
    if parsed.hostname == "m.douyin.com":
        safe = parsed._replace(netloc="www.douyin.com").geturl()
    return base.target(safe)


def _variants(entry):
    if isinstance(entry, str):
        yield entry
    data = as_dict(entry)
    for key in ("url_list", "urlList", "download_url_list", "downloadUrlList"):
        yield from as_list(data.get(key))[:8]


def _picture(item):
    data = as_dict(item)
    for entry in (item, data.get("display_image"), data.get("displayImage"), data.get("image")):
        for raw in _variants(entry):
            if url := http.clean_url(raw, _IMAGES):
                return url
    return ""


def _streams(video):
    rates = as_list(video.get("bit_rate") or video.get("bitRate"))[:8]
    for entry in (video, *map(as_dict, rates)):
        for key in ("play_addr", "playAddr", "play_addr_h264", "playAddrH264"):
            for raw in _variants(entry.get(key)):
                if url := http.clean_url(raw, base._VIDEO_DOMAINS):
                    yield url


def _record(item, url, kind):
    gallery = (as_list(item.get("images")) or as_list(item.get("slides"))
               or as_list(as_dict(item.get("image_post_info") or item.get("imagePostInfo")).get("images")))
    video = as_dict(item.get("video"))
    # Reuse the stock description/statistics, separately validate media. Never rewrite a signed playwm URL.
    title = item["title"].strip() if isinstance(item.get("title"), str) else ""
    desc = item["desc"].strip() if isinstance(item.get("desc"), str) else ""
    record = base._record({**item, "title": title, "desc": desc, "video": {"duration": video.get("duration")},
                           "images": [], "slides": []}, url, kind)
    if gallery or kind != "video":
        record.update(images=list(map(_picture, gallery[:64])), douyin_video=False)
    else:
        cover = next(filter(None, map(_picture, (video.get("origin_cover"), video.get("originCover"),
                                                 video.get("cover"), video.get("dynamicCover")))), "")
        record.update(images=[cover] if cover else [], video_urls=list(dict.fromkeys(_streams(video)))[:6])
    if not (any(record["images"]) or record["video_urls"] or title or desc):
        raise ValueError("empty item")
    return record


def parse_html(body, url):
    path = base._PATH.fullmatch(urlsplit(url).path)
    if not path:
        raise ValueError("missing work id")
    router = r"\b_ROUTER_DATA\s*=\s*"
    if re.search(router, body):
        return _record(base._find_item(embedded_json(body, router), path[2]), url, path[1])
    render = re.search(r'<script\b[^>]*\bid=["\']RENDER_DATA["\'][^>]*>(.*?)</script>', body, re.S)
    if render:
        data = json.loads(unquote(render[1].strip()))
        return _record(base._find_item(data, path[2]), url, path[1])
    tags = base._OpenGraph()
    tags.feed(body)
    meta = tags.meta
    title = meta.get("og:title", "").strip()
    if not title:
        raise ValueError("missing metadata")
    item = dict(desc=meta.get("og:description", "").strip()[:2000],
                video=dict(cover=meta.get("og:image"), play_addr=meta.get("og:video:secure_url")
                           or meta.get("og:video")))
    if path[1] != "video" and meta.get("og:image"):
        item["images"] = [meta.get("og:image")]
    record = _record(item, url, path[1])
    record.update(title=title[:160], text=item["desc"] or title[:160])
    return record


def _is_risk_block(exc) -> bool:
    if isinstance(exc, http.Blocked):
        return True
    if isinstance(exc, ValueError):
        msg = str(exc).lower()
        return any(token in msg for token in ("verification", "captcha", "verify", "risk", "blocked", "验证", "滑块", "风控"))
    return False


async def read(value, *, reader=None):
    start = target(value)
    work = None

    def validate(url):
        nonlocal work
        canonical = target(url)
        if not canonical or http.clean_url(url, _HOSTS) != url:
            return False
        if canonical.startswith(base._SHARE):
            work = work or canonical
        return not work or canonical == work

    unavailable = dict(platform="douyin", basis="unavailable", url=start or "",
                       text="暂时无法读取抖音作品", douyin_video=False)
    if not start:
        return unavailable
    if reader and not reader.active:
        reader = None
    record = None
    risk_blocked = False
    try:
        _, body = await http.page(start, validate)
        if http._WALL.search(body):
            risk_blocked = True
        else:
            if not work:
                raise ValueError("unresolved short link")
            record = parse_html(body, work)
    except http.ERRORS as exc:
        if _is_risk_block(exc):
            risk_blocked = True
    work = work or start
    match = base._PATH.fullmatch(urlsplit(work).path)
    unavailable.update(url=work, douyin_video=bool(match and match[1] == "video"))
    if risk_blocked:
        return unavailable
    if reader and match and match[1] == "video":
        from .douyin_surf.client import clean_cdn
        if record:
            record["douyin_owner_read"] = True
            record["video_urls"] = [u for u in record.get("video_urls", ()) if clean_cdn(u)]
        if not record or not record["video_urls"]:
            payload = await reader.read("detail", match[2])
            if not reader.active:
                return unavailable
            item = as_dict((payload or {}).get("aweme_detail"))
            if str(item.get("aweme_id")) == match[2] and not item.get("images"):
                links = [u for u in _streams(as_dict(item.get("video"))) if clean_cdn(u)]
                if links:
                    record = _record(item, work, "video")
                    record.update(video_urls=links[:1], douyin_private_stream=True,
                                  requires_owner_private=True, images=[])
    return record or unavailable


async def fetch_video(url, path, *, max_bytes=http.VIDEO_BYTES):
    await http.download(url, path, base._VIDEO_DOMAINS, base._REFERER, max_bytes)
