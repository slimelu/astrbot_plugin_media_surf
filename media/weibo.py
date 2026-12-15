"""Read public Weibo shares into the current model request."""

import asyncio
import html
import re
import time
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from .media_io import VisualReadError, download_image as _download_image, find_ffmpeg, probe_local_video
from .public_http import bounded_chunks, direct_session as _direct_session
from .public_http import AnonymousCookie, as_dict as mapping, as_list as list_value, embedded_json, read_json, read_text
from .video_cover import describe_video_cover
from .video_routes import downloaded_video
from .video_routes import mark_video_turn

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
HEADERS = {"User-Agent": UA, "Referer": "https://weibo.com/"}
POST_HOSTS = {"weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn"}
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")
SHORT_URL_RE = re.compile(r"""https?://t\.cn/[A-Za-z0-9]{1,24}(?=$|[\s.,;!?"'<>\\\u3000-\u9fff\uff00-\uffef])""")
IMAGE_BYTES = 8 * 1024**2
VIDEO_BYTES = 64 * 1024**2
VIDEO_SECONDS = 180
PICTURE_LIMIT = 6
_GUEST = AnonymousCookie()
_MOBILE = "https://m.weibo.cn"
_DESKTOP = "https://weibo.com"
_ERRORS = (aiohttp.ClientError, TimeoutError, ValueError, VisualReadError, RecursionError)


def parts(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and parsed.port in (None, 443)):
            return parsed
    except ValueError:
        pass
    return None


def share_target(url):
    if url.startswith("http://"):
        url = "https://" + url[7:]
    parsed = parts(url)
    if parsed is None:
        return None
    host, path = parsed.hostname, parsed.path.rstrip("/")
    if host in POST_HOSTS:
        match = re.fullmatch(r"/(?:detail|status|[0-9]+)/([0-9A-Za-z]{1,24})(?:/qq)?", path)
        if match:
            return "post", match[1]
    if host in POST_HOSTS and re.fullmatch(r"/tv/show/\d+:\d+", path):
        mid = parse_qs(parsed.query).get("mid", [""])[0]
        if re.fullmatch(r"\d{1,24}", mid):
            return "post", mid
        return "video", path.split("/")[-1]
    if host == "video.weibo.com" and path == "/show":
        fid = parse_qs(parsed.query).get("fid", [""])[0]
        if re.fullmatch(r"\d{1,5}:\d{1,24}", fid):
            return "video", fid
    if ((host == "t.cn" and re.fullmatch(r"/[A-Za-z0-9]{1,24}", path))
            or (host == "mapp.api.weibo.cn" and re.fullmatch(r"/fx/[A-Za-z0-9]+\.html", path))):
        return "redirect", parsed._replace(fragment="").geturl()
    return None


def media_url(value, kinds):
    if not isinstance(value, str):
        return ""
    value = "https:" + value if value.startswith("//") else value
    parsed = parts(value)
    if parsed and any(parsed.hostname == host or parsed.hostname.endswith("." + host) for host in kinds):
        return value
    return ""


def plain(value):
    return html.unescape(re.sub(r"<[^>]*>", "", re.sub(r"<br\s*/?>", "\n", str(value or "")))).strip()


@dataclass
class Media:
    text: str
    images: list[str] = field(default_factory=list)
    cover: str = ""
    video: str = ""
    duration: float = 0
    repost: "Media | None" = None
    author: str = ""
    video_post: bool = False


def extract(data, *, fid=False, depth=0):
    page = data if fid else mapping(data.get("page_info"))
    info = mapping(page.get("media_info"))
    urls = mapping(page.get("urls"))
    images = []
    for pic in list_value(data.get("pics")):
        pic = mapping(pic)
        images.append(mapping(pic.get("large")).get("url") or pic.get("url"))
    indexed = []
    pic_infos = mapping(data.get("pic_infos"))
    pic_ids = list_value(data.get("pic_ids"))
    for key in pic_ids or (() if images else pic_infos):
        if not isinstance(key, str):
            indexed.append(None)
            continue
        pic = mapping(pic_infos.get(key))
        image = next((mapping(pic.get(size)).get("url") for size in ("largest", "large", "original", "bmiddle")
                      if mapping(pic.get(size)).get("url")), None)
        if not image and re.fullmatch(r"[A-Za-z0-9]{8,64}", key):
            image = f"https://wx1.sinaimg.cn/large/{key}.jpg"
        indexed.append(image)
    # Mobile and desktop fields can describe the same slots.
    if len(indexed) >= len(images):
        images = [value or (images[i] if i < len(images) else None) for i, value in enumerate(indexed)]
    images = [media_url(value, ("sinaimg.cn",)) for value in images]
    streams = [urls.get(key) for key in ("mp4_720p_mp4", "mp4_hd_mp4", "mp4_ld_mp4")]
    streams += [info.get(key) for key in ("mp4_720p_mp4", "mp4_hd_url", "stream_url_hd", "stream_url", "mp4_sd_url")]
    streams += [page.get("stream_url_hd"), page.get("stream_url")]
    known_video = fid or any(streams) or page.get("type") == "video"
    streams += list(urls.values())
    cover = mapping(page.get("page_pic")).get("url") or page.get("cover_image")
    raw_duration = info.get("duration") or page.get("duration") or 0
    try:
        if isinstance(raw_duration, str) and re.fullmatch(r"(?:\d+:){1,2}\d{2}", raw_duration):
            duration = sum(int(part) * 60**i for i, part in enumerate(reversed(raw_duration.split(":"))))
        else:
            duration = float(raw_duration)
    except (ValueError, TypeError):
        duration = 0
    repost = mapping(data.get("retweeted_status"))
    text = plain(data.get("longTextContent") or data.get("text_raw") or data.get("text") or page.get("title"))
    if text and _folded(data):
        text += "\n（本轮仅取得公开节选）"
    return Media(
        text,
        images, media_url(cover, ("sinaimg.cn",)),
        next(filter(None, (media_url(x, ("weibocdn.com",)) for x in streams)), ""),
        duration, extract(repost, depth=depth + 1) if repost and depth < 2 else None,
        plain(mapping(data.get("user")).get("screen_name") or data.get("author_name")
              or data.get("author"))[:120],
        video_post=known_video,
    )


async def bounded_response(response, limit, target=None):
    body = bytearray()
    async for chunk in bounded_chunks(response, limit, error_message="weibo_size_limit"):
        if target is None:
            body.extend(chunk)
        else:
            target.write(chunk)
    return bytes(body)


class OtherShortLink(ValueError):
    pass


async def fetch_post(session, target):
    for _ in range(5):
        kind, value = target
        if kind != "redirect":
            break
        async with session.get(value, allow_redirects=False) as response:
            location = response.headers.get("Location") if response.status in {301, 302, 303, 307, 308} else None
        target = share_target(urljoin(value, location)) if location else None
        if target is None:
            if location and urlsplit(value).hostname == "t.cn":
                raise OtherShortLink
            raise ValueError("weibo_redirect_unavailable")
    else:
        raise ValueError("weibo_redirect_limit")
    kind, value = target
    if kind == "video":
        page = f"/show/{value}"
        async with session.post(
            "https://h5.video.weibo.com/api/component", params={"page": page},
            data={"data": '{"Component_Play_Playinfo":{"oid":"' + value + '"}}'},
            headers={"Referer": "https://h5.video.weibo.com" + page}, allow_redirects=False,
        ) as response:
            data = mapping(mapping(await read_json(response)).get("data")).get("Component_Play_Playinfo")
        if not mapping(data):
            raise ValueError("weibo_video_unavailable")
        return extract(data, fid=True)

    try:
        result = await _post_json(session, _MOBILE + "/statuses/show", value)
        data = mapping(result.get("data"))
    except _ERRORS:
        data = {}
    if not _has_post(data):
        try:
            data = await _h5_post(session, value)
        except _ERRORS:
            data = {}

    repost = mapping(data.get("retweeted_status"))
    if not _has_post(data) or _folded(data) or _folded(repost):
        try:
            cookie = await _GUEST.get(lambda: _visitor_cookie(session))
            try:
                desktop = await _post_json(session, _DESKTOP + "/ajax/statuses/show", value, cookie=cookie)
                if _has_post(desktop):
                    merged = {**data, **desktop}
                    if repost and mapping(desktop.get("retweeted_status")):
                        merged["retweeted_status"] = {**repost, **desktop["retweeted_status"]}
                    data = merged
            except _ERRORS:
                pass
            await _complete_text(session, data, cookie, value)
            repost = mapping(data.get("retweeted_status"))
            await _complete_text(session, repost, cookie)
        except _ERRORS:
            pass
    if _has_post(data):
        return extract(data)
    raise ValueError("weibo_post_unavailable")


def _has_post(data):
    return any(key in data for key in ("text", "text_raw", "longTextContent"))


def _folded(data):
    return not data.get("longTextContent") and (
        data.get("isLongText") is True or
        bool(re.search(r"(?:\.{3}|…+)\s*(?:展开)?全文|展开全文", plain(data.get("text"))))
    )


async def _post_json(session, endpoint, ident, *, cookie=""):
    headers = {
        "Referer": _DESKTOP + "/" if cookie else f"{_MOBILE}/detail/{ident}",
        "Accept": "application/json, text/plain, */*", "X-Requested-With": "XMLHttpRequest",
    }
    if cookie:
        headers["Cookie"] = f"SUB={cookie}"
    async with session.get(endpoint, params={"id": ident}, headers=headers, allow_redirects=False) as response:
        return mapping(await read_json(response))


async def _h5_post(session, ident):
    async with session.get(f"{_MOBILE}/detail/{ident}", allow_redirects=False) as response:
        page = await read_text(response, 3 * 1024**2)
    payload = embedded_json(page, r"\$render_data\s*=\s*")
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    payload = mapping(payload)
    return mapping(payload.get("status") or payload.get("mblog"))


async def _visitor_cookie(session):
    for domain in ("weibo.com", "weibo.cn"):
        try:
            async with session.post(
                f"https://visitor.passport.{domain}/visitor/genvisitor2",
                data={"cb": "visitor_gray_callback"}, allow_redirects=False,
            ) as response:
                response.raise_for_status()
                if response.status == 200 and (cookie := response.cookies.get("SUB")):
                    return cookie.value
        except _ERRORS:
            continue
    return ""


async def _complete_text(session, data, cookie, fallback=""):
    if not _folded(data):
        return
    ident = str(data.get("mblogid") or data.get("idstr") or data.get("id") or fallback)
    if not re.fullmatch(r"[0-9A-Za-z]{1,24}", ident):
        return
    try:
        payload = await _post_json(session, _DESKTOP + "/ajax/statuses/longtext", ident, cookie=cookie)
        content = mapping(payload.get("data")).get("longTextContent")
        if isinstance(content, str) and content.strip():
            data["longTextContent"] = content
    except _ERRORS:
        pass


def direct_session():
    return _direct_session(HEADERS)


async def download_image(session, url):
    return await _download_image(session, url, IMAGE_BYTES)


async def read_video(session, media, services, *, event=None, detail=False):
    ffmpeg = find_ffmpeg()
    allow_visual = getattr(services.config, "enable_video_visual_understanding", False)
    allow_audio = getattr(services.config, "discussion_allow_audio_asr", False)
    if (not ffmpeg or not (allow_visual or allow_audio) or getattr(services, "visual", None) is None
            or (media.duration and not 0 < media.duration <= VIDEO_SECONDS)):
        return {}
    if not media_url(media.video, ("weibocdn.com",)):
        return {}

    async def fetch(video):
        async with session.get(media.video, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=22)) as response:
            if response.status != 200 or response.content_type not in {"video/mp4", "application/octet-stream"}:
                return None
            with video.open("wb") as target:
                await bounded_response(response, VIDEO_BYTES, target)
        probe = await probe_local_video(ffmpeg, video)
        return probe if 0 < probe[0] <= VIDEO_SECONDS else None

    return await services.visual.read_local(
        None, source_key="weibo_video:" + sha256(media.video.encode()).hexdigest()[:20],
        load=lambda: downloaded_video(fetch), umo=getattr(event, "unified_msg_origin", ""),
        event=event, detail=detail, allow_visual=allow_visual, allow_audio=allow_audio,
    )


def targets(text):
    # Match short codes before the generic URL scanner eats adjacent Chinese prose.
    text = html.unescape(text)
    found = []
    for match in URL_RE.finditer(text):
        candidate = SHORT_URL_RE.match(text, match.start())
        url = candidate[0] if candidate else match[0].rstrip("，。、）),.;!?！？]")
        if target := share_target(url):
            found.append(target)
    return list(dict.fromkeys(found))


def event_targets(event, *, include_reply=True):
    from .parsing.message_router import card_source_message, card_source_urls

    sources = card_source_urls(event, include_reply=include_reply)
    text = card_source_message(event)
    hits = targets(text + "\n" + "\n".join(source for source in sources if isinstance(source, str)))
    for item in event.get_messages():
        kind = type(item).__name__
        if include_reply and kind == "Reply":
            hits.extend(targets(str(getattr(item, "message_str", "") or "")))
            for component in getattr(item, "chain", []) or []:
                if type(component).__name__ == "Plain":
                    hits.extend(targets(card_text(component)))
    unique = list(dict.fromkeys(hits))
    direct = [hit for hit in unique if hit[0] != "redirect"]
    return direct or unique


def card_text(item):
    value = getattr(item, "text", "") or getattr(item, "data", "") or ""
    return str(value).replace(r"\/", "/")


class WeiboReader:
    def __init__(self, services):
        self.services = services
        self.slot = asyncio.Semaphore(2)

    async def read(self, target, gallery=None, *, skip_attachments=False, event=None, detail=False):
        if self.slot.locked():
            return "当前媒体读取繁忙，本轮未读取该微博内容。", []
        if target[0] == "video":
            mark_video_turn(event)
        try:
            async with self.slot, direct_session() as session:
                post = await asyncio.wait_for(fetch_post(session, target), timeout=40)
                return await self.evidence(session, post, gallery, skip_attachments=skip_attachments,
                                           event=event, detail=detail)
        except OtherShortLink:
            return "", []
        except (aiohttp.ClientError, TimeoutError, ValueError, VisualReadError):
            return "微博公开正文或媒体暂时无法读取，可参考分享卡片摘要。", []

    async def evidence(self, session, post, gallery=None, *, skip_attachments=False, event=None, detail=False):
        source = post
        while gallery is not None and source is not None:
            gallery.extend(source.images)
            source = source.repost
        prioritize_gallery = gallery is not None and len(gallery) > PICTURE_LIMIT
        lines = []
        images = []
        remaining = 0 if skip_attachments else PICTURE_LIMIT
        picture_budget = 16 * 1024**2
        used_video = False
        index = 0
        deadline = time.monotonic() + 88
        while post is not None:
            label = "当前微博" if index == 0 else f"第 {index} 层转发原博"
            if post.author:
                lines.append(f"{label}作者：{post.author}")
            if post.text:
                lines.append(f"{label}正文：{post.text[:4000]}")
            if post.video or post.video_post:
                mark_video_turn(event)
            urls = post.images[:min(remaining, PICTURE_LIMIT - len(images))]
            first_number = PICTURE_LIMIT - remaining + 1
            remaining -= len(urls)
            for start in range(0, len(urls), 4):
                if time.monotonic() >= deadline or not picture_budget:
                    lines.append(f"{label}原图第 {first_number + start} 到 {first_number + len(urls) - 1} 张暂未取得。")
                    break
                batch = await asyncio.gather(*(download_image(session, url) for url in urls[start:start + 4]))
                usable = []
                for position, image in enumerate(batch, first_number + start):
                    if image and len(image) <= picture_budget:
                        usable.append(image)
                        if gallery is not None:
                            lines.append(f"原图第 {position} 张对应附件 {len(images) + len(usable)}。")
                        picture_budget -= len(image)
                    elif gallery is not None:
                        lines.append(f"原图第 {position} 张暂未取得。")
                if usable:
                    lines.append(f"{label}配图对应附件 {len(images) + 1} 到 {len(images) + len(usable)}。")
                    images.extend(usable)
                if gallery is None and len(usable) < len(batch):
                    lines.append(f"{label}有配图未取得或超出附件大小上限。")
            allow_cover = not used_video
            if post.video and not used_video:
                used_video = True
                try:
                    result = await asyncio.wait_for(
                        read_video(session, post, self.services, event=event, detail=detail),
                        timeout=min(85, max(0, deadline - time.monotonic())),
                    )
                except Exception:
                    result = {}
                if result.get("status") == "ready" and result.get("text"):
                    lines.append(f"{label}视频音画资料\n{result['text'][:6000]}")
                else:
                    lines.append(f"{label}未取得视频资料。")
                allow_cover = not result.get("visual_text")
            if post.cover and allow_cover and not skip_attachments and not prioritize_gallery and len(images) < PICTURE_LIMIT:
                cover = await download_image(session, post.cover)
                description = await describe_video_cover(
                    getattr(self.services, "astrbot_context", None), cover, self.services.config,
                    getattr(event, "unified_msg_origin", ""),
                )
                if description:
                    lines.append(f"{label}视频封面观察：{description}")
            if gallery is None and not skip_attachments and len(post.images) > len(urls):
                lines.append(f"{label}还有配图超出本次读取上限。")
            post = post.repost
            index += 1
        return "\n".join(lines), images
