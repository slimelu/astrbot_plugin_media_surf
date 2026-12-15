"""Read public WeChat articles and their ordered body images."""

import re
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp

from .core.logging import get_logger
from .public_http import TIMEOUT, direct_session, https_url, read_text

try:
    from curl_cffi import requests as curl_requests
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR
    from curl_cffi.requests.exceptions import RequestException
except ImportError:
    curl_requests = None
    RequestException = aiohttp.ClientError

logger = get_logger("MediaSurf/WeChat")
_HOST = "mp.weixin.qq.com"
_HOME = "https://" + _HOST + "/"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_BLOCK = {"p", "div", "section", "li", "blockquote", "br", *(f"h{i}" for i in range(1, 7))}
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_REGIONS = {"js_content": "text", "activity-name": "title", "js_name": "author"}
_DELETED = "内容已被发布者删除"
_VERIFY = "触发微信安全验证，未取得公众号正文与配图"
_REDIRECTS = {301, 302, 303, 307, 308}
_LIMIT = 6 * 1024 * 1024
_ARTICLE_QUERY = {"__biz", "mid", "idx", "sn", "chksm"}


def _article_url(url):
    safe = https_url(url, (_HOST,))
    if not safe:
        return None
    parsed = urlsplit(safe)
    if parsed.netloc == _HOST and (
        re.fullmatch(r"/s/[\w-]+/?", parsed.path)
        or (parsed.path in {"/s", "/s/"} and parsed.query)
    ):
        return parsed


def target(url):
    parsed = _article_url(url)
    if parsed is None:
        return None
    path = parsed.path.rstrip("/")
    query = "&".join(
        field for field in parsed.query.split("&")
        if field.partition("=")[0] in _ARTICLE_QUERY and field.partition("=")[2]
    )
    if path != "/s":
        return parsed._replace(path=path, query="").geturl()
    if query:
        return parsed._replace(path=path, query=query).geturl()


def _image(attrs):
    width = attrs.get("width") or attrs.get("data-w") or ""
    if not width and (styled := re.search(r"(?:^|;)\s*width:\s*(\d+(?:\.\d+)?px)", attrs.get("style") or "")):
        width = styled[1]
    small = re.fullmatch(r"(\d+(?:\.\d+)?)(?:px)?", width)
    if small and float(small[1]) < 80 or "emoji" in (attrs.get("class") or "").lower():
        return ""
    for key in ("data-src", "data-original", "src"):
        url = https_url(attrs.get(key), ("qpic.cn",))
        if url and not re.search(r"/mmbiz_svg/|(?:\.svg|wx_fmt=svg)(?:[?&]|$)", url, re.I):
            return url
    return ""


class _Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.region, self.og_title = "", ""
        self.stack, self.images = [], []
        self.parts = {name: [] for name in _REGIONS.values()}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("property") == "og:title":
            self.og_title = attrs.get("content") or ""
        if not self.region:
            self.region = _REGIONS.get(attrs.get("id"), "")
        elif self.region == "text":
            if tag in _BLOCK:
                self.parts["text"].append("\n")
            if tag == "img" and (url := _image(attrs)):
                self.images.append(url)
        if self.region and tag not in _VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag not in self.stack:
            return
        while self.stack.pop() != tag:
            pass
        if self.region == "text" and tag in _BLOCK:
            self.parts["text"].append("\n")
        if not self.stack:
            self.region = ""

    def handle_data(self, data):
        if self.region and not ({"script", "style"} & set(self.stack)):
            self.parts[self.region].append(re.sub(r"\s+", " ", data))


def parse_html(page, url):
    parser = _Article()
    parser.feed(page)
    fields = {key: "\n".join(line.strip() for line in "".join(parts).split("\n") if line.strip())
              for key, parts in parser.parts.items()}
    fields["title"] = fields["title"] or parser.og_title
    if fields["text"] or parser.images:
        return dict(fields, platform="wechat", basis="post", url=url, referer=url, images=parser.images)
    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", page, flags=re.I | re.S)
    if _DELETED not in visible and "环境异常" in visible:
        return _blocked(url)
    reason = _DELETED if _DELETED in visible else "未取得公众号文章正文"
    return {"platform": "wechat", "basis": "unavailable", "url": url, "text": reason}


def _blocked(url):
    return {"platform": "wechat", "basis": "unavailable", "verified_blocked": True,
            "url": url, "text": _VERIFY}


def _verification_url(url):
    return "appmsgcaptcha" in unquote(url).casefold()


async def _curl_response(session, url):
    body = bytearray()

    def collect(chunk):
        if len(body) + len(chunk) > _LIMIT:
            return CURL_WRITEFUNC_ERROR
        body.extend(chunk)
        return len(chunk)

    response = await session.get(url, allow_redirects=False, content_callback=collect)
    if response.status_code not in _REDIRECTS and response.status_code != 200:
        raise ValueError("unexpected response")
    return response.status_code, response.headers.get("Location", ""), body.decode("utf-8", errors="replace")


async def _aiohttp_response(session, url):
    async with session.get(url, allow_redirects=False) as response:
        if response.status in _REDIRECTS:
            return response.status, response.headers.get("Location", ""), ""
        return response.status, "", await read_text(response, _LIMIT)


async def read(url):
    safe = None
    try:
        safe = target(url)
        if not safe:
            raise ValueError("invalid article URL")
        if _verification_url(safe):
            return _blocked(safe)
        headers = {"Referer": _HOME}
        if curl_requests is None:
            session = direct_session({**headers, "User-Agent": _UA})
            fetch = _aiohttp_response
        else:
            session = curl_requests.AsyncSession(
                impersonate="chrome", trust_env=False, proxies={"http": "", "https": ""},
                headers=headers, timeout=TIMEOUT.total,
            )
            fetch = _curl_response
        current = safe
        async with session as client:
            for hop in range(3):
                status, location, page = await fetch(client, current)
                if status not in _REDIRECTS:
                    return parse_html(page, safe)
                if _verification_url(location):
                    return _blocked(safe)
                resolved = urljoin(current, location)
                if (not location or hop == 2 or "\\" in resolved
                        or urlsplit(resolved).netloc.lower() not in {_HOST, _HOST + ":443"}
                        or urlsplit(resolved).scheme != "https"):
                    break
                destination = _article_url(resolved)
                if destination is None:
                    break
                current = destination.geturl()
    except (aiohttp.ClientError, RequestException, TimeoutError, ValueError) as exc:
        logger.warning("公众号文章读取失败 (%s)", type(exc).__name__)
    return {"platform": "wechat", "basis": "unavailable", "url": safe or "", "text": "暂时无法读取公众号文章"}
