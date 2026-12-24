"""Public share metadata for display only. Readers keep the original URL."""

import html
import re
import unicodedata
from ipaddress import ip_address
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

_SECRET_FIELD = re.compile(
    r"(?i)(?<![a-z0-9])(?:[a-z0-9]+[_-])*(?:key|authkey|accessToken|session|ticket|token|cookie|password|passwd|secret|"
    r"secret[_-]?key|api[_-]?key|authorization|session[_-]?(?:id|key)|openid|wxid|"
    r"pass_ticket|uin|share_id|spm|vd_source|ut_sk|luicode|suid|uct2|track_code|utm_\w+)[\"']?\s*[:=]\s*\S"
)


def share_title(value: object) -> str:
    if not isinstance(value, str):
        return ""
    title = "".join(
        ch for ch in value[:160].translate(str.maketrans("\r\n\t", "   ")) if unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
    )
    if "://" in title or _SECRET_FIELD.search(unquote(unquote(title))):
        return ""
    return " ".join(title.split())


def public_share_url(value: object) -> str:
    """Keep only a bounded public HTTP(S) link and its public resource locator."""
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        return ""
    if re.search(r'[\s\x00-\x1f\x7f\\<>"\ud800-\udfff]', value):
        return ""
    if any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in unquote(unquote(value))):
        return ""
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            url.scheme not in {"http", "https"}
            or url.username is not None
            or url.port not in {None, 80, 443}
            or "%" in host
            or len(host) > 253
        ):
            return ""
        path = unquote(unquote(url.path))
        if (
            re.search(r"%(?![0-9a-fA-F]{2})", url.path)
            or re.search(r"[\\?#]", path)
            or ".." in path.split("/")
            or _SECRET_FIELD.search(path)
        ):
            return ""
    except ValueError:
        return ""
    try:
        address = ip_address(host)
    except ValueError:
        # Reject local names and alternate numeric forms such as 127.1.
        if not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host
        ):
            return ""
        if host.endswith(
            (".localhost", ".local", ".internal", ".lan", ".home", ".invalid", ".test")
        ):
            return ""
    else:
        if (
            not address.is_global
            or address.is_multicast
            or address.is_reserved
            or (address.version == 6 and address.is_site_local)
        ):
            return ""
    fields = parse_qs(url.query.replace("+", "%2B"), keep_blank_values=True)

    def param(key, pattern=r"[0-9]+"):
        values = fields.get(key, [])
        return values[0] if len(values) == 1 and len(values[0]) <= 256 and re.fullmatch(pattern, values[0]) else ""

    query = fragment = ""
    route = path.rstrip("/")
    if host == "mp.weixin.qq.com" and route == "/s":
        keys = ("__biz", "mid", "idx", "sn")
        for key in keys:
            pattern = r"[0-9]+" if key in {"mid", "idx"} else r"[A-Za-z0-9_+/-]+={0,2}"
            if not param(key, pattern):
                return ""
        query = urlencode([(key, fields[key][0]) for key in keys])
    elif host in {"bilibili.com", "b23.tv"} or host.endswith(".bilibili.com"):
        if (host == "b23.tv" and route or route.startswith("/video/")) and (
            page := param("p", r"[1-9][0-9]*")
        ):
            query = "p=" + page
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}:
        video_id = r"[A-Za-z0-9_-]{6,32}"
        if route == "/watch":
            if not (video := param("v", video_id)):
                return ""
            query = "v=" + video
        if (query or (host == "youtu.be" and re.fullmatch("/" + video_id, route))
                or re.fullmatch("/(?:shorts|live)/" + video_id, route)):
            if stamp := param("t", r"[0-9]+|(?=[0-9])(?:[0-9]+h)?(?:[0-9]+m)?(?:[0-9]+s)?"):
                query += ("&" if query else "") + "t=" + stamp
    elif host in {"music.163.com", "y.music.163.com"}:
        music = r"/(?:m/)?(?:song|playlist|album|dj|program|mv)"
        if re.fullmatch(music, route):
            if not (resource := param("id")):
                return ""
            query = "id=" + resource
        elif not route:
            spa, _, params = url.fragment.partition("?")
            fields = parse_qs(params, keep_blank_values=True)
            if not re.fullmatch(music, spa) or not (resource := param("id")):
                return ""
            fragment = spa + "?id=" + resource
    elif host in {
        "item.taobao.com", "detail.tmall.com", "m.intl.taobao.com",
        "h5.m.taobao.com", "item.m.taobao.com", "detail.m.tmall.com",
    } and route in {"/item.htm", "/item.html", "/detail.htm", "/detail.html", "/detail/detail.html",
                    "/awp/core/detail.htm", "/awp/core/detail.html"}:
        if not (item := param("id")):
            return ""
        query = "id=" + item
    elif host == "tieba.baidu.com" and route in {"/f", "/f/index", "/f/index.php"}:
        if not (thread := param("kz")):
            return ""
        query = "kz=" + thread
    elif host in {"weibo.com", "m.weibo.cn", "video.weibo.com", "h5.video.weibo.com"}:
        if route in {"/show", "/tv/show", "/video/show", "/video", "/tv"}:
            if not (fid := param("fid", r"[A-Za-z0-9:_-]{4,64}")):
                return ""
            query = "fid=" + fid
    result = url._replace(query=query, fragment=fragment).geturl()
    return result if len(result) <= 1024 else ""


_INLINE = re.compile(r"""https?://(?:\[[0-9a-f:.]+\])?[^\s<>"'\[\]（）。，！？、]*""", re.I)


def clean_share_text(text, sources=(), *, remove=False):
    """Sanitize card variants and signed links, preserving unrelated queries."""
    def identity(value):
        try:
            url = urlsplit(value)
            return url.hostname, unquote(url.path).rstrip("/")
        except ValueError:
            return None

    cards = {identity(url) for url in sources}

    def replace(match):
        raw = match[0]
        link = raw.rstrip(".,;!")
        while link.endswith(")") and link.count(")") > link.count("("):
            link = link[:-1]
        decoded = html.unescape(link)
        same = identity(decoded) in cards
        if not same and not _SECRET_FIELD.search(unquote(unquote(decoded))):
            return raw
        safe = "" if same and remove else public_share_url(decoded)
        return safe + raw[len(link):]

    return _INLINE.sub(replace, text)
