"""Extract the current share and, if needed, the quoted share."""

import html
import re
from urllib.parse import parse_qs, urlparse

from ..api.endpoints import get_video_info
from ..domestic_http import share_text
from .url_extractor import is_bilibili_domain, is_short_bili_url

_URL = re.compile(r"""https?://[^\s"'<>\\\u3000-\u303f\uff00-\uffef\u3400-\u9fff]+""", re.I)
_VIDEO = re.compile(r"BV[0-9A-Za-z]{10}|(?i:av)[0-9]+")
_VIDEO_REFERENCE = re.compile(r"(BV[0-9A-Za-z]{10}|(?i:av)[0-9]+)(?:\?p=([1-9][0-9]{0,5}))?")
_SHORT = re.compile(r"/[A-Za-z0-9]+/?")
_XHS_HOSTS = {"xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com", "www.xhslink.com",
              "xhslink.cn", "www.xhslink.cn"}


_HTML_ENTITY = re.compile(r"&(?:#[xX][0-9a-fA-F]+|#[0-9]+|[A-Za-z][A-Za-z0-9]*);")


def _urls(text, *, decode_html=True, structured=False):
    text = str(text or "").replace(r"\/", "/")
    if decode_html:
        text = _HTML_ENTITY.sub(lambda match: html.unescape(match[0]), text)
    tokens = _URL.findall(text if structured else share_text(text))
    if structured:
        return tokens
    # Query strings can end in legal signature characters such as "." or "!".
    return [token.rstrip(")]}") if "?" in token.rstrip("?") else token.rstrip("),.;!?]}")
            for token in tokens]


def card_source_urls(event, *, include_reply=True):
    getter = getattr(event, "get_extra", None)
    urls = getter("card_reader_source_urls", []) if callable(getter) else []
    if not isinstance(urls, (list, tuple)):
        return ()
    if include_reply or not callable(getter):
        return urls
    quoted = getter("card_reader_quoted_urls", []) or []
    return [url for url in urls if url not in quoted]


def card_source_message(event):
    current = getattr(event, "message_str", "") or ""
    if card_source_urls(event):
        return current.split("\n\n[分享卡片]", 1)[0] if not current.startswith("[分享卡片]") else ""
    return current


def event_sources(event, *, include_reply=True):
    """Share URLs from text, card extras, and Reply components."""
    original = list(card_source_urls(event, include_reply=include_reply))
    aliases = {variant for url in original for variant in _urls(url)} - set(original)
    sources = original.copy()
    sources.extend(_urls(card_source_message(event)))
    messages = getattr(event, "get_messages", None)
    for item in messages() if callable(messages) else []:
        kind = type(item).__name__
        if kind == "Plain":
            sources.extend(_urls(getattr(item, "text", "")))
        elif include_reply and kind == "Reply":
            sources.extend(_urls(getattr(item, "message_str", "")))
            for part in getattr(item, "chain", None) or []:
                if type(part).__name__ == "Plain":
                    sources.extend(_urls(getattr(part, "text", "")))
    return list(dict.fromkeys(source for source in sources if source not in aliases))


def xhs_source(url):
    """Classify a trusted XHS note or short-link host."""
    try:
        parsed = urlparse(url)
        if parsed.hostname not in _XHS_HOSTS or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 443) or parsed.scheme not in {"http", "https"}:
            return None
    except ValueError:
        return None
    signed = parsed._replace(scheme="https", fragment="").geturl()
    if parsed.hostname.endswith("xiaohongshu.com"):
        note = re.fullmatch(r"/(?:explore|discovery/item|user/profile/[a-zA-Z0-9_-]+)/([0-9a-fA-F]{24})/?", parsed.path)
        if note and parsed.path.startswith("/user/profile/"):
            signed = parsed._replace(scheme="https", path="/explore/" + note[1], fragment="").geturl()
        return (note[1].lower(), signed) if note else None
    if _SHORT.fullmatch(parsed.path):
        return signed.split("?", 1)[0].rstrip("/"), signed
    return None


def is_media_share_url(url):
    """Distinguish failed shares from ordinary text that asks about the last source."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        return host in _XHS_HOSTS or any(
            host == domain or host.endswith("." + domain)
            for domain in ("b23.tv", "bilibili.com", "bili2233.cn", "douyin.com", "iesdouyin.com", "kuaishou.com", "gifshow.com", "chenzhongtech.com",
                           "mp.weixin.qq.com", "tieba.baidu.com", "zhihu.com", "weibo.com", "weibo.cn")
        )
    except ValueError:
        return False


def split_bili_reference(value):
    match = _VIDEO_REFERENCE.fullmatch(value)
    if match:
        video_id = match[1]
        return (video_id if video_id.startswith("BV") else video_id.lower()), int(match[2] or 1)
    return None


def _bili_reference(video_id, page):
    return f"{video_id}?p={page}" if page > 1 else video_id


def _page_query(parsed):
    values = parse_qs(parsed.query, keep_blank_values=True).get("p")
    if values is None:
        return None
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", values[0]):
        raise ValueError("invalid_video_page")
    return int(values[0])


def bili_target(value):
    """Normalize Bilibili video IDs and share URLs while preserving page selection."""
    value = value.strip()
    if reference := split_bili_reference(value):
        return _bili_reference(*reference)
    if not is_bilibili_domain(value):
        return None
    try:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 443, 80):
            return None
        page = _page_query(parsed)
    except ValueError:
        return None
    if is_short_bili_url(value) and _SHORT.fullmatch(parsed.path):
        return parsed._replace(scheme="https", netloc=parsed.hostname, query=f"p={page}" if page else "",
                               fragment="").geturl()
    path = re.fullmatch(r"/video/([^/]+)/?", parsed.path)
    if path and _VIDEO.fullmatch(path[1]):
        video_id = path[1] if path[1].startswith("BV") else path[1].lower()
        return _bili_reference(video_id, page or 1)
    return None


async def resolve_bvid(services, value):
    target = bili_target(value)
    inherited_page = 1
    if target and target.startswith("https://"):
        inherited_page = _page_query(urlparse(target)) or 1
        final = await services.http_client.follow_redirect(target)
        target = bili_target(final or "")
        if not target or target.startswith("https://"):
            return None
        if _page_query(urlparse(final)) is not None:
            inherited_page = 1
    reference = split_bili_reference(target or "")
    if not reference:
        return None
    video_id, page = reference
    if page == 1:
        page = inherited_page
    if video_id.startswith("av"):
        info = await get_video_info(services.http_client, video_id)
        if str(info.raw.get("aid")) != str(int(video_id[2:])) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", info.bvid):
            return None
        video_id = info.bvid
    return _bili_reference(video_id, page)
