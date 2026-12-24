"""Bounded public fetching for daily brief feeds and linked articles."""

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from importlib.util import find_spec
import ipaddress
from itertools import pairwise
import json
import os
import re
import ssl
import time
from urllib import request
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from xml.etree import ElementTree as ET

import aiohttp
import httpx

from .activity import _public_label, logger
from .public_http import PublicResolver, anonymous_session, public_ip, public_target

MAX_FEED_BYTES = 2 * 1024**2
ARCHIVE_DAYS = 30
_PREFIX_BYTES = 256 * 1024
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
DEFAULT_RSS_FEEDS = (
    "橘鸦AI早报 https://daily.juya.uk/rss.xml",
    "量子位 https://www.qbitai.com/feed",
    "IT之家 https://www.ithome.com/rss/",
    "少数派 https://sspai.com/feed",
    "Solidot https://www.solidot.org/index.rss",
    "极客公园 https://www.geekpark.net/rss",
    "Hacker News https://hnrss.org/frontpage",
)


def compact(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def article_url(value):
    target = public_target(value)
    if target.port != (443 if target.scheme == "https" else 80):
        raise ValueError("unexpected public web port")
    return target


class _FeedRequest:
    """Bind validators and already parsed rows to one source and one exact URL."""

    def __init__(self, source, cache=None):
        self.source = source
        self.cache = cache or {}
        self.status = 0
        self.title = ""
        self.saved = None
        self.cached = None

    def headers(self, url):
        self.status = 0
        self.key = sha256(f"{self.source}\0{url}".encode()).hexdigest()
        self.cached = self.cache.get(self.key)
        headers = {}
        if self.cached:
            etag, modified, _ = self.cached
            if etag:
                headers["If-None-Match"] = etag
            if modified:
                headers["If-Modified-Since"] = modified
        return headers

    def complete(self, headers, rows=None):
        if self.status == 304:
            if not self.cached:
                raise ValueError("304 without a representation")
            rows = self.cached[2]
        previous = self.cached if self.status == 304 else ("", "", None)
        etag = headers.get("ETag", previous[0])
        modified = headers.get("Last-Modified", previous[1])
        # Only bounded, printable HTTP field values may be echoed on a later request.
        etag, modified = (s if re.fullmatch(r"[\x20-\x7e]{1,512}", s or "") else ""
                          for s in (etag, modified))
        self.saved = (self.key, etag, modified, rows)
        return rows


getproxies_registry = getattr(request, "getproxies_registry", lambda: {})
_REDIRECTS = {301, 302, 303, 307, 308}
_WEB_ERRORS = (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, OSError, TimeoutError)


def _system_proxy():
    try:
        proxies = getproxies_registry()
    except (OSError, ValueError):
        return None
    for value in (proxies.get("https"), proxies.get("http")):
        if not value:
            continue
        try:
            host = httpx.URL(value).host
            if host == "localhost" or ipaddress.ip_address(host).is_loopback:
                return value
        except (ValueError, httpx.InvalidURL):
            continue
    return None


def _proxy_candidates(configured):
    if isinstance(configured, str) and configured.strip():
        yield configured
        return
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        yield os.getenv(name.lower()) or os.getenv(name)
    yield _system_proxy()


def fallback_proxy(configured):
    for value in _proxy_candidates(configured):
        if not value:
            continue
        value = value.strip()
        try:
            proxy = httpx.URL(value)
            if (proxy.scheme not in {"http", "https", "socks5", "socks5h"}
                    or not proxy.host or proxy.port is not None and not 1 <= proxy.port <= 65535
                    or proxy.raw_path != b"/" or proxy.fragment
                    or any(char.isspace() or char == "\\" for char in value)):
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            if logger is not None:
                logger.debug("Daily brief proxy ignored (invalid URL)")
            continue
        if proxy.scheme.startswith("socks5") and find_spec("socksio") is None:
            if logger is not None:
                logger.debug("Daily brief SOCKS proxy ignored (socksio unavailable)")
            continue
        return value
    return None


async def _pin_target(target):
    try:
        ipaddress.ip_address(target.raw_host)
    except ValueError:
        records = await PublicResolver().resolve(target.raw_host, target.port)
        if not records or not all(public_ip(row["host"]) for row in records):
            raise ValueError("nonpublic address")
        # Prefer IPv4 when both families are available to the local resolver.
        ip = min((row["host"] for row in records), key=lambda host: ":" in host)
        return target.with_host(ip)
    return target


class _RedactedBytes(bytes):
    def __repr__(self):
        return "<redacted>"


class _SocksProxy(httpx.Proxy):
    @property
    def raw_auth(self):
        # httpcore includes the raw auth tuple in SOCKS negotiation DEBUG traces.
        auth = super().raw_auth
        return tuple(_RedactedBytes(value) for value in auth) if auth is not None else None


@asynccontextmanager
async def _web_response(target, proxy, *, validators=None, pin_direct=False):
    headers = {"Accept-Encoding": "identity", **(validators or {})}
    if proxy is None:
        options = {}
        if pin_direct:
            headers["Host"] = target.raw_authority
            options["server_hostname"] = target.raw_host
            target = await _pin_target(target)
        client = anonymous_session()
        async with client.get(target, allow_redirects=False, auto_decompress=False, headers=headers,
                              **options) as response:
            yield response.status, response.headers, response.content_type, response.charset, response.content.iter_chunked(65536)
        return

    pinned = await _pin_target(target)
    # Route to the validated IP while retaining the origin Host and TLS identity.
    headers["Host"] = target.raw_authority
    if proxy.lower().startswith(("socks5://", "socks5h://")):
        # Use the transport directly to avoid logging signed origin URLs.
        async with httpx.AsyncHTTPTransport(proxy=_SocksProxy(proxy), trust_env=False) as transport:
            request = httpx.Request("GET", str(pinned), headers=headers,
                                    extensions={"sni_hostname": target.raw_host})
            response = await transport.handle_async_request(request)
            try:
                yield (response.status_code, response.headers,
                       response.headers.get("Content-Type", "").partition(";")[0].strip().lower(),
                       response.encoding, response.aiter_raw())
            finally:
                await response.aclose()
        return

    connector = None
    request_options = {"proxy": proxy, "server_hostname": target.raw_host}
    tunnel_errors = ()
    if target.scheme == "http" and pinned != target:
        # Forward proxies can replace Host with the absolute URL authority.
        # Tunnel to the pinned IP so the origin receives the domain in Host.
        try:
            from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError, ProxyTimeoutError, ProxyType
        except ImportError:
            if logger is not None:
                logger.warning("未安装 aiohttp-socks，无法为此 HTTP 订阅建立安全代理隧道，已跳过代理。")
            raise OSError("HTTP proxy tunnel unavailable") from None

        endpoint = httpx.URL(proxy)
        tls = endpoint.scheme == "https"
        connector = ProxyConnector(
            host=endpoint.host, port=endpoint.port or (443 if tls else 80),
            proxy_type=ProxyType.HTTP, username=endpoint.username, password=endpoint.password,
            rdns=False, proxy_ssl=ssl.create_default_context() if tls else None,
        )
        request_options = {}
        tunnel_errors = (ProxyConnectionError, ProxyError, ProxyTimeoutError)
    try:
        async with aiohttp.ClientSession(connector=connector, trust_env=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as client:
            async with client.get(pinned, allow_redirects=False, auto_decompress=False, headers=headers,
                                  **request_options) as response:
                yield (response.status, response.headers, response.content_type, response.charset,
                       response.content.iter_chunked(65536))
    except tunnel_errors as error:
        raise OSError(type(error).__name__) from None


class _RetryableStatus(ValueError):
    pass


async def read_public(url, limit, *, media_types=None, proxy=None, feed_source=None,
                      request_state=None, preview_limit=None):
    trial = preview_limit is not None
    active_proxy = proxy if trial and proxy else None
    redirects = 0
    for attempt in range(2):
        feed = None
        try:
            async with asyncio.timeout(8):
                while redirects <= 5:
                    target = article_url(url)
                    options = {}
                    if request_state:
                        options["validators"] = request_state.headers(str(target))
                    if trial:
                        options["pin_direct"] = True
                    async with _web_response(target, active_proxy, **options) as response:
                        status, headers, content_type, charset, chunks = response
                        if request_state:
                            request_state.status = status
                            if status == 304:
                                return request_state.complete(headers), str(target), charset
                        if status in _REDIRECTS and headers.get("Location"):
                            url = urljoin(str(target), headers["Location"])
                            redirects += 1
                            continue
                        if status == 403 or 500 <= status <= 599 or (status == 429 and media_types is None):
                            raise _RetryableStatus(f"public web status {status}")
                        if (status != 200 or headers.get("Content-Encoding", "identity").lower() != "identity"
                                or media_types is not None and content_type not in media_types):
                            raise ValueError("unexpected public response")
                        size = int(headers.get("Content-Length", 0))
                        if size > limit and feed_source is None:
                            raise ValueError("response too large")
                        if feed_source is not None:
                            feed = _Feed(str(target), feed_source, preview_limit)
                        body = await _read_body(chunks, limit, feed, target.host == "www.geekpark.net" or size > limit)
                        if feed is not None and request_state:
                            request_state.title = feed.title
                            request_state.complete(headers, body)
                        if active_proxy:
                            if logger is not None:
                                logger.debug("Daily brief proxy succeeded")
                        return body, str(target), charset
                raise ValueError("too many redirects")
        except (*_WEB_ERRORS, httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError) as error:
            if not trial and isinstance(error, TimeoutError) and feed and feed.size >= _PREFIX_BYTES and len(feed.rows) >= 4:
                return feed.latest(), str(target), charset
            if not trial and attempt == 0 and isinstance(error, (*_WEB_ERRORS, _RetryableStatus)):
                if active_proxy := fallback_proxy(proxy):
                    continue
            elif active_proxy:
                if logger is not None:
                    logger.debug("Daily brief proxy failed (%s)", type(error).__name__)
            raise


class _Feed(ET.TreeBuilder):
    """Commit only complete top-level RSS or Atom records, once each."""

    def __init__(self, base, source, preview_limit=None):
        super().__init__()
        self.base, self.source = base, source
        self.title = ""
        self.preview_limit = preview_limit
        self.path, self.rows = [], []
        self.size = 0

    def doctype(self, name, pubid, system):
        raise ValueError("feed DTD is forbidden")

    def start(self, tag, attrs):
        if not self.path:
            if tag not in ("rss", "{http://www.w3.org/2005/Atom}feed"):
                raise ValueError("unsupported feed XML")
            self.base = urljoin(self.base, attrs.get(_XML_BASE, ""))
        self.path.append(tag)
        return super().start(tag, attrs)

    def end(self, tag):
        node = super().end(tag)
        if self.path in (["rss", "channel", "title"],
                         ["{http://www.w3.org/2005/Atom}feed", "{http://www.w3.org/2005/Atom}title"]):
            self.title = compact("".join(node.itertext()), 160)
        if self.path in (["rss", "channel", "item"],
                          ["{http://www.w3.org/2005/Atom}feed", "{http://www.w3.org/2005/Atom}entry"]):
            if row := _entry(node, self.base, self.source):
                self.rows.append(row)
            node.clear()
        self.path.pop()
        return node

    def latest(self):
        if self.preview_limit is not None:
            return self.rows[:self.preview_limit]
        return sorted(self.rows, key=lambda row: row["published_at"] or 0, reverse=True)[:4]


async def _read_body(chunks, limit, feed, early):
    body = bytearray()
    if feed is not None:
        parser = ET.XMLParser(target=feed)
    async for chunk in chunks:
        if (len(body) if feed is None else feed.size) + len(chunk) > limit:
            raise ValueError("response too large")
        if feed is None:
            body.extend(chunk)
            continue
        feed.size += len(chunk)
        parser.feed(chunk)
        if feed.preview_limit is not None and len(feed.rows) >= feed.preview_limit:
            return feed.latest()
        if feed.preview_limit is None and early and len(feed.rows) >= 4:
            rows = feed.rows
            if all((a["published_at"] or 0) >= (b["published_at"] or 0) for a, b in pairwise(rows)):
                return rows[:4]
            early = False  # Unsorted feeds need the full document.
    if feed is None:
        return bytes(body)
    parser.close()
    return feed.latest()


def _date(value):
    try:
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            stamp = parsedate_to_datetime(value)
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class _Text(HTMLParser):
    def __init__(self, limit):
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.ignored = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "script", "style", "template", "noscript", "nav", "footer", "svg"}:
            self.ignored.append(tag)

    def handle_endtag(self, tag):
        if self.ignored and tag == self.ignored[-1]:
            self.ignored.pop()

    def handle_data(self, data):
        if not self.ignored and self.limit > 0:
            value = compact(data, self.limit)
            if value:
                self.parts.append(value)
                self.limit -= len(value) + 1


def _text(html, limit):
    parser = _Text(limit)
    parser.feed(html)
    parser.close()
    return " ".join(parser.parts)


def parse_rss(body, base_url, source):
    if len(body) > MAX_FEED_BYTES:
        raise ValueError("feed too large")
    feed = _Feed(base_url, source)
    ET.fromstring(body, parser=ET.XMLParser(target=feed))
    return feed.latest()


def _entry(entry, root_base, source):
    def field(*tags):
        for tag in tags:
            node = entry.find("{*}" + tag)
            if node is not None:
                return "".join(node.itertext())
        return ""

    try:
        base = urljoin(root_base, entry.get(_XML_BASE, ""))
        if entry.tag == "item":
            link = field("link").strip()
            if not link and (guid := entry.find("{*}guid")) is not None:
                candidate = field("guid").strip()
                if guid.get("isPermaLink", "true").lower() != "false" and candidate.startswith(("http://", "https://")):
                    link = candidate
        else:
            alternate = next((tag for tag in entry.iterfind("{*}link")
                              if tag.get("rel", "alternate") == "alternate" and tag.get("href")), None)
            if alternate is None:
                return
            base = urljoin(base, alternate.get(_XML_BASE, ""))
            link = alternate.get("href").strip()
        title = compact(field("title"), 240)
        if not title or not link or len(link) > 2048:
            return
        url = str(article_url(urljoin(base, link)))
        if len(url) > 2048:
            return
    except ValueError:
        return
    return {
        "source": source, "title": title, "url": url,
        "guid": compact(field("guid", "id"), 2048),
        "summary": _text(field("summary", "description", "content"), 450),
        "published_at": _date(field("published", "pubDate", "updated")),
    }


async def fetch_rss(url, source, *, proxy=None, request_state=None):
    try:
        options = {"request_state": request_state} if request_state else {}
        body, final_url, _ = await read_public(url, MAX_FEED_BYTES, proxy=proxy, feed_source=source, **options)
        return body if isinstance(body, list) else parse_rss(body, final_url, source)
    except (aiohttp.ClientError, httpx.HTTPError, httpx.InvalidURL, OSError, TimeoutError,
            ValueError, LookupError, ImportError, ET.ParseError) as error:
        if logger is not None:
            logger.debug("RSS unavailable (%s)", type(error).__name__)
        return None


async def article_text(url, limit, *, proxy=None):
    body, _, charset = await read_public(url, 512 * 1024, media_types={"text/html", "application/xhtml+xml"}, proxy=proxy)
    try:
        html = body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")
    return _text(html, limit)


def _display_url(value):
    """Keep public article identifiers but discard credentials and tracking data."""
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        parts = urlsplit(str(article_url(value)))
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not re.search(r"token|secret|pass(?:word|wd)|auth|cookie|session|signature|credential|"
                                  r"(?:api|access|private)[_-]?key|^(?:sign|key|sig|uid|user_id|openid|vd_source)$|"
                                  r"^utm_|^spm|^share_|^xsec_", k, re.I)]
        return parts._replace(query=urlencode(query), fragment="").geturl()
    except (TypeError, ValueError, UnicodeError):
        return ""


async def test_rss_source(url: str, limit: int = 3, proxy: str = "") -> dict:
    """Preview public RSS/Atom records in feed order without altering the subscription list."""
    started = time.monotonic()
    result = dict(ok=False, title="", items=[], latency_ms=0, not_modified=False, error="")
    state = _FeedRequest("preview")
    try:
        if not isinstance(url, str) or len(url) > 2048 or type(limit) is not int or limit <= 0:
            raise ValueError("invalid feed parameters")
        async with asyncio.timeout(10):
            # A trial is user input. Do not inherit machine credentials or proxy fallbacks.
            if proxy:
                endpoint = public_target(proxy)
                if endpoint.raw_path_qs != "/" or endpoint.fragment:
                    raise ValueError("invalid proxy")
                proxy = str(await _pin_target(endpoint))
            rows, final, _ = await read_public(
                url, MAX_FEED_BYTES, proxy=proxy, feed_source="preview",
                request_state=state, preview_limit=limit,
            )
        result.update(ok=True, title=_public_label(state.title) or urlsplit(final).hostname or "",
                      items=[{"title": _public_label(row["title"]), "url": _display_url(row["url"]),
                              "published_at": row["published_at"], "snippet": _public_label(row["summary"], 450)}
                             for row in rows])
    except TimeoutError:
        result["error"] = "订阅源请求超时"
    except (ET.ParseError, LookupError):
        result["error"] = "无法解析 RSS 或 Atom 内容"
    except (ValueError, TypeError, AttributeError, aiohttp.ClientError, httpx.HTTPError,
            httpx.InvalidURL, OSError, ImportError):
        result["error"] = (f"订阅源响应异常（HTTP {state.status}）" if state.status and state.status != 200
                           else "请检查公网 HTTP/HTTPS 地址、网络及订阅格式")
    result["not_modified"] = state.status == 304
    result["latency_ms"] = round((time.monotonic() - started) * 1000)
    return result


def get_rss_presets() -> list[dict]:
    """Return independent copies so the UI can edit individual subscriptions."""
    groups = (
        ("tech", "科技与开源", "开发实践、技术周刊和开源动态", (
            ("InfoQ 中文站", "https://www.infoq.cn/feed"),
            ("阮一峰的网络日志", "https://www.ruanyifeng.com/blog/atom.xml"),
            ("Phoronix", "https://www.phoronix.com/rss.php"),
        )),
        ("games", "二次元与游戏", "游戏文化、动画新番与主机新作", (
            ("机核", "https://www.gcores.com/rss"),
            ("Anime Corner", "https://animecorner.me/feed/"),
            ("PlayStation Blog", "https://blog.playstation.com/feed/"),
        )),
        ("daily", "每日热点资讯", "综合快讯、消费电子和科学趣闻", (
            ("中国新闻网", "https://www.chinanews.com.cn/rss/scroll-news.xml"),
            ("IT之家", "https://www.ithome.com/rss/"),
            ("Solidot", "https://www.solidot.org/index.rss"),
        )),
    )
    return [{"id": key, "name": name, "desc": desc,
             "feeds": [{"name": label, "url": url, "category": name} for label, url in feeds]}
            for key, name, desc, feeds in groups]


def _brief_item(row, index):
    return {
        "id": row.get("id") or row.get("item_id") or index,
        "title": _public_label(row.get("title")), "url": _display_url(row.get("url")),
        "source": _public_label(row.get("source"), 100), "category": _public_label(row.get("category"), 80) or "其他",
        "snippet": _public_label(row.get("snippet") or row.get("note") or row.get("summary"), 450),
        "published_at": row.get("published_at"),
    }


def douyin_error(value):
    if isinstance(value, str) and re.fullmatch(
            r"http_[1-5]\d\d|timeout|empty_word_list|parse_error|restricted|inactive|"
            r"unavailable|connect_error|network_error", value):
        return value
    return ""


def health_error(value, code=0):
    reason = value.strip().lower()[:128] if isinstance(value, str) else ""
    if reason in {"dns失败", "连接超时", "连接失败", "抓取为空", "解析失败", "访问受限", "源未启用",
                  "请求失败", "http 4xx", "http 5xx"}:
        return reason.replace("http", "HTTP").replace("dns", "DNS")
    if match := re.fullmatch(r"http[ _]?([45]\d\d)", reason):
        code = int(match[1])
    if 400 <= code <= 599:
        return f"HTTP {code // 100}xx"
    if "dns" in reason or "gaierror" in reason or "getaddrinfo" in reason:
        return "DNS失败"
    if "timeout" in reason or "timed out" in reason or "超时" in reason:
        return "连接超时"
    if "connect" in reason or reason == "network_error":
        return "连接失败"
    if reason in {"empty_word_list", "empty", "empty_result", "未能获取有效内容"} or (not reason and code == 200):
        return "抓取为空"
    return {"parse_error": "解析失败", "restricted": "访问受限", "inactive": "源未启用"}.get(reason, "请求失败")


def _health_snapshot(rounds):
    # Newest result per source. A manual hot-only refresh must not drop earlier RSS results.
    latest = {}
    for stamp, encoded in rounds:
        try:
            data = json.loads(encoded)
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(data, list):
            data = {r.get("source"): r for r in data if isinstance(r, dict)}
        if not isinstance(data, dict):
            continue
        for name, row in data.items():
            if not name or name in latest or not isinstance(row, dict):
                continue
            status = row.get("status")
            if status not in ("ok", "304", "error"):
                status = "ok" if row.get("ok") else "error"
            http = row.get("http_status", 0)
            http = http if type(http) is int and 100 <= http <= 599 else 0
            count = row.get("item_count", row.get("count", 0))
            latest[name] = {
                "source": _public_label(name, 100), "status": status, "http_status": http,
                "item_count": count if type(count) is int else 0, "latency_ms": row.get("latency_ms", 0),
                "not_modified": status == "304", "updated_at": row.get("updated_at", stamp),
                "error": health_error(row.get("error"), http) if status == "error" else "",
            }
    return list(latest.values())


class BriefArchive:
    """WebUI queries over the existing HotTopics ledger, clock and subscriptions."""

    test_rss_source = staticmethod(test_rss_source)
    get_rss_presets = staticmethod(get_rss_presets)

    def _legacy_brief(self, day):
        # Only known, date-derived filenames. Never rewrite or prune legacy JSON.
        for path in (self.data_dir / "daily_briefs" / f"{day}.json", self.data_dir / f"daily_brief_{day}.json"):
            try:
                if (not path.is_file() or path.is_symlink() or path.parent.is_symlink()
                        or path.resolve().parent != self.data_dir.resolve() / path.parent.relative_to(self.data_dir)
                        or path.stat().st_size > MAX_FEED_BYTES):
                    continue
                data = json.loads(path.read_bytes())
                if isinstance(data, list):
                    return {"items": data}
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError, RuntimeError, RecursionError):
                continue
        return {}

    def _archive_day(self, db, day, *, index_only=False):
        editions = self._rows(db, day)
        rounds = db.execute("SELECT collected_at, health FROM daily_brief_rounds "
                            "WHERE day = ? ORDER BY collected_at DESC, rowid DESC", (day,)).fetchall()
        count = db.execute("SELECT COUNT(*) FROM daily_brief_items WHERE day = ?", (day,)).fetchone()[0]
        legacy = {} if editions or count else self._legacy_brief(day)
        if not (editions or rounds or count or legacy):
            return None
        if not editions and isinstance(legacy.get("items"), list):
            editions = [row for row in legacy["items"] if isinstance(row, dict)]
        if legacy.get("health"):
            rounds.append((0, json.dumps(legacy["health"])))
        title = _public_label(legacy.get("title"), 160) or f"{day} 见闻小本本"
        health = _health_snapshot(rounds)
        if index_only:
            return self._day_index(day, title, count or len(editions), health)
        curated = [_brief_item(row, n) for n, row in enumerate(editions, 1)]
        grouped = {}
        for item in curated:
            grouped.setdefault(item["category"], []).append(item)
        items = []
        for payload, in db.execute("SELECT payload FROM daily_brief_items WHERE day = ? ORDER BY rowid", (day,)):
            try:
                row = json.loads(payload)
                if isinstance(row, dict):
                    items.append(_brief_item(row, len(items) + 1))
            except (TypeError, ValueError, RecursionError):
                continue
        return {
            "date": day, "title": title, "health": health, "items": items or curated,
            "summary": _public_label(legacy.get("summary"), 4000) or "\n".join(
                f"#{row['id']} {row['title']} {row['snippet']}".strip() for row in curated),
            "sections": [{"category": key, "items": rows} for key, rows in grouped.items()],
        }

    @staticmethod
    def _day_index(day, title, count, health):
        return {"date": day, "title": title, "item_count": count, "health_total": len(health),
                "health_ok": sum(row["status"] != "error" for row in health),
                "source_304_count": sum(row["not_modified"] for row in health)}

    def get_brief_day(self, date_str: str) -> dict | None:
        """Return one local calendar day, rejecting partial dates and non-date paths."""
        if not isinstance(date_str, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_str):
            return None
        try:
            day = date.fromisoformat(date_str)
        except ValueError:
            return None
        if not 0 <= (datetime.fromtimestamp(self.clock()).date() - day).days < ARCHIVE_DAYS:
            return None
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            return self._archive_day(db, date_str)

    def get_brief_overview(self, days: int = 30) -> dict:
        """Read a consistent overview without fetching, curating or triggering shares."""
        now = datetime.fromtimestamp(self.clock()).date()
        count = min(ARCHIVE_DAYS, max(1, days)) if type(days) is int else ARCHIVE_DAYS
        archive = []
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            today = self._archive_day(db, now.isoformat())
            if today is not None:
                archive.append(self._day_index(today["date"], today["title"], len(today["items"]), today["health"]))
            for offset in range(1, count):
                day = (now - timedelta(days=offset)).isoformat()
                if row := self._archive_day(db, day, index_only=True):
                    archive.append(row)
            health = today["health"] if today else []
            if not health and archive:
                health = self._archive_day(db, archive[0]["date"])["health"]
        return {"today": today, "archive_days": archive, "health": health,
                "rss_sources": [{"name": _public_label(name, 100), "url": _display_url(url)}
                                for name, url in self.rss.items()],
                "presets": get_rss_presets()}
