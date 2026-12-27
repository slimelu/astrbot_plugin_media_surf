"""Offline Legado source cleaning, pure-static no-JS engine, and local Reader client."""

from __future__ import annotations

import asyncio
from html import unescape
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
import httpx
from lxml import html as lxml_html

from ..core.logging import get_logger
from ..public_http import PublicResolver, checked_https_url, public_ip, public_target

import aiohttp

try:
    import charset_normalizer
except ImportError:  # pragma: no cover
    charset_normalizer = None

try:
    import chardet
except ImportError:  # pragma: no cover
    chardet = None

logger = get_logger("MediaSurf/NovelSources")

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_READER_CONTENT_BYTES = 4 * 1024 * 1024
MAX_READER_LIST_BYTES = 10 * 1024 * 1024
MAX_REGEX_INPUT_CHARS = 200_000
MAX_REGEX_PATTERN_LEN = 512
DEFAULT_TIMEOUT = 12.0
READER_TOC_TIMEOUT = 20.0
READER_MULTI_SEARCH_MAX_BATCHES = 3
READER_MULTI_SEARCH_MAX_ELAPSED = 8.0
READER_MULTI_MAX_PER_SOURCE = 5
MAX_REDIRECTS = 5
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_SENSITIVE_HEADER_NAMES = frozenset({"cookie", "authorization", "proxy-authorization"})
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*?{]")


class UnsupportedDynamicRuleError(ValueError):
    """Raised when a Legado rule requires JS or host runtime evaluation."""


class UnsafeSourceUrlError(ValueError):
    """Raised when a book source URL or redirect target fails SSRF validation."""


class ResponseTooLargeError(ValueError):
    """Raised when a book source or local Reader response exceeds its byte limit."""


class NetworkSourceError(RuntimeError):
    """Raised when Wikisource or an online book source is unreachable (distinct from local disk OSError)."""


# Explicit JS / dynamic evaluation markers — never eval/exec.
_JS_MARKER_RE = re.compile(
    r"@js:|<js>|&lt;js&gt;|\bjava\.|\bcookie\.|\bsource\.|\bbook\.|\bchapter\.|\bcache\.|"
    r"\bput\s*\(|\bget\s*\(|\beval\s*\(|\bFunction\s*\(|jsLib",
    re.I,
)
_DYNAMIC_TEMPLATE_RE = re.compile(
    r"\{\{(?![^{}]*\b(?:key|page)\b\s*\}\})[^{}]*(?:java\.|cookie\.|source\.|book\.|\bvar\b|\blet\b|\bfunction\b|=>|\+\s*['\"])",
    re.I,
)

# Sensitive / adult / NSFW markers across group, name, comment, and URL.
_SENSITIVE_GROUP_TOKEN_RE = re.compile(
    r"^(?:18\+?|r18|nsfw|特殊书源|颜色|色色|深夜|r|🔞|🈲)$",
    re.I,
)
_SENSITIVE_TEXT_RE = re.compile(
    r"(?:🔞|🈲|tg敏感|敏感资源|r18|nsfw|色情|seqing|色色|桃色|情色|春色|里番|福利|"
    r"禁书|成人|(?<![a-z0-9])h文|肉文|辣文|高h|po18|po52|powenwu|脸红心跳|海棠|御书屋|"
    r"御宅|yuzhai|版主|banzhu|dybz|rourouwu|blpopo|绅士|黄文|小黄书|涩趣|污趣|涩涩|"
    r"禁漫|本子|av小说|伦理|乱伦|淫|欲海|春宫|调教|肉漫|色漫|18\+|18禁|18岁|18笔趣|"
    r"187小说|ntr|无码|有码|性爱|情欲|艳情|porn|hentai)",
    re.I,
)

# Non-text sources (audio, manga, video, image, file, games).
_NON_TEXT_RE = re.compile(
    r"(?:漫画|听书|有声|影视|图片|图库|视频|壁纸|音乐|广播剧|直播|磁力|种子|动漫|游戏\s*书源|百度图片|rss)",
    re.I,
)
# Non-novel junk sources (dictionaries, book-review/recommendation sites, encyclopedias, news, forums, etc.).
# Keep light-novel reading sites like "轻小说百科" / "轻说百科" unaffected.
_NON_NOVEL_SOURCE_RE = re.compile(
    r"(?:词典|辞典|海词|字典|推书|书评|优书|豆瓣|(?<!轻小说)(?<!轻说)百科|维基|"
    r"新闻|知乎|导航|查词|翻译|题库|论文|杂志|论坛|英语资源|蜻蜓\s*fm)",
    re.I,
)
_AUTHOR_PREFIX_STRIP_RE = re.compile(r"^(?:(?:作者|著|编著|译|文)\s*[:：]\s*|(?:作者|著|编著|译)\s+|[:：@]+\s*)")
_AUTHOR_INLINE_META_RE = re.compile(r"\s+(?:分类|类别|类型|状态|来源|更新|字数|简介|最新)\s*[:：].*$")
_DEAD_GROUP_RE = re.compile(r"(?:网站失效|校验超时)", re.I)


def clean_author_name(raw: Any) -> str:
    """Extract clean single-line author name, stripping trailing metadata lines and common prefixes."""
    if not isinstance(raw, str):
        return ""
    first_line = ""
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = line.strip()
        if s:
            first_line = s
            break
    if not first_line:
        return ""
    cleaned = _AUTHOR_INLINE_META_RE.sub("", first_line).strip()
    while True:
        nxt = _AUTHOR_PREFIX_STRIP_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    return cleaned[:80]


def is_non_novel_source(source_or_name: dict[str, Any] | str, source_group: str = "") -> bool:
    """Return True if a source name/group indicates a non-novel site (dictionary, review, wiki, news, etc.)."""
    if isinstance(source_or_name, dict):
        name = _norm_str(
            source_or_name.get("bookSourceName")
            or source_or_name.get("sourceName")
            or source_or_name.get("originName")
        )
        group = _norm_str(source_or_name.get("bookSourceGroup"))
    else:
        name = _norm_str(source_or_name)
        group = _norm_str(source_group)
    if not name and not group:
        return False
    return bool(_NON_NOVEL_SOURCE_RE.search(f"{group}\n{name}"))


def _norm_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _rule_blob(source: dict[str, Any]) -> str:
    parts = [
        source.get("searchUrl"),
        source.get("exploreUrl"),
        source.get("header"),
        source.get("loginUrl"),
        source.get("loginCheckJs"),
        source.get("jsLib"),
        source.get("ruleSearch"),
        source.get("ruleBookInfo"),
        source.get("ruleToc"),
        source.get("ruleContent"),
    ]
    return json.dumps(parts, ensure_ascii=False)


_EXPLICIT_JS_ONLY_RE = re.compile(
    r"@js:|<js>|&lt;js&gt;|\beval\s*\(|\bFunction\s*\(|jsLib",
    re.I,
)


def _strip_sensitive_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in headers.items()
        if str(k).strip().lower() not in _SENSITIVE_HEADER_NAMES
    }


def _sanitize_source_headers(source: dict[str, Any]) -> dict[str, Any]:
    """Strip embedded Cookie/Authorization/Proxy-Authorization from static source headers."""
    cleaned = dict(source)
    raw_hdr = cleaned.get("header")
    if isinstance(raw_hdr, str) and raw_hdr.strip():
        try:
            parsed = json.loads(raw_hdr)
            if isinstance(parsed, dict):
                safe_hdr = _strip_sensitive_headers(parsed)
                if len(safe_hdr) != len(parsed):
                    cleaned["header"] = json.dumps(safe_hdr, ensure_ascii=False) if safe_hdr else ""
        except ValueError:
            pass
    raw_search = cleaned.get("searchUrl")
    if isinstance(raw_search, str) and ",{" in raw_search:
        idx = raw_search.find(",{")
        url_part = raw_search[:idx]
        cfg_str = raw_search[idx + 1 :].strip()
        try:
            cfg = json.loads(cfg_str)
            if isinstance(cfg, dict) and isinstance(cfg.get("headers"), dict):
                safe_hdr = _strip_sensitive_headers(cfg["headers"])
                if len(safe_hdr) != len(cfg["headers"]):
                    cfg = dict(cfg)
                    if safe_hdr:
                        cfg["headers"] = safe_hdr
                    else:
                        cfg.pop("headers", None)
                    cleaned["searchUrl"] = f"{url_part},{json.dumps(cfg, ensure_ascii=False)}"
        except ValueError:
            pass
    return cleaned


def has_dynamic_js(source: dict[str, Any]) -> bool:
    """Return True if a Legado 3.0 source uses JS/dynamic rules."""
    if _norm_str(source.get("jsLib")) or _norm_str(source.get("loginCheckJs")):
        return True
    login_url = _norm_str(source.get("loginUrl"))
    if login_url and _EXPLICIT_JS_ONLY_RE.search(login_url):
        return True
    for field in ("searchUrl", "exploreUrl", "header"):
        val = _norm_str(source.get(field))
        if val and (_JS_MARKER_RE.search(val) or _DYNAMIC_TEMPLATE_RE.search(val)):
            return True
    for section_name in ("ruleSearch", "ruleExplore", "ruleBookInfo", "ruleToc", "ruleContent"):
        section = source.get(section_name)
        if isinstance(section, dict):
            for v in section.values():
                if isinstance(v, str) and (_JS_MARKER_RE.search(v) or _DYNAMIC_TEMPLATE_RE.search(v)):
                    return True
    return False


def is_sensitive_source(source: dict[str, Any]) -> bool:
    """Check whether a source belongs to adult/NSFW/sensitive categories."""
    group = _norm_str(source.get("bookSourceGroup"))
    name = _norm_str(source.get("bookSourceName"))
    comment = _norm_str(source.get("bookSourceComment"))
    url = _norm_str(source.get("bookSourceUrl"))
    for raw_token in re.split(r"[,，;/|\n]+", group):
        token = raw_token.strip()
        if token and _SENSITIVE_GROUP_TOKEN_RE.fullmatch(token):
            return True
    combined = f"{group}\n{name}\n{comment}\n{url}"
    return bool(_SENSITIVE_TEXT_RE.search(combined))


def is_non_text_source(source: dict[str, Any]) -> bool:
    """Check whether a source is audio/manga/image/video/file rather than text."""
    stype = source.get("bookSourceType")
    if type(stype) is not int or stype != 0:
        return True
    group = _norm_str(source.get("bookSourceGroup"))
    name = _norm_str(source.get("bookSourceName"))
    return bool(_NON_TEXT_RE.search(f"{group}\n{name}"))


def is_legado_v3_text_structure(source: dict[str, Any]) -> bool:
    """Validate that source uses Legado 3.0 structured rules rather than 2.0 flat keys."""
    if type(source.get("bookSourceType")) is not int:
        return False
    # Legado 2.0 flat keys (e.g. ruleSearchList / ruleChapterList) without 3.0 dicts
    if any(k in source for k in ("ruleSearchList", "ruleChapterList", "ruleBookContent")):
        return False
    for key in ("ruleSearch", "ruleToc", "ruleContent"):
        if not isinstance(source.get(key), dict):
            return False
    return True


def _valid_http_source_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname)
    except ValueError:
        return False


def clean_book_sources(raw_sources: list[Any]) -> dict[str, Any]:
    """Filter raw Legado JSON sources into clean_all and clean_static sets with stats."""
    stats = {
        "total": len(raw_sources) if isinstance(raw_sources, list) else 0,
        "dropped_invalid": 0,
        "dropped_legacy_v2": 0,
        "dropped_non_text": 0,
        "dropped_non_novel": 0,
        "dropped_sensitive": 0,
        "dropped_dead_group": 0,
        "dropped_duplicate": 0,
        "all_clean_total": 0,
        "all_clean_enabled": 0,
        "all_clean_disabled": 0,
        "static_clean_total": 0,
        "skipped_dynamic_js_for_static": 0,
        "skipped_disabled_for_static": 0,
        "skipped_missing_search_for_static": 0,
    }
    if not isinstance(raw_sources, list):
        return {"all_clean": [], "static_clean": [], "stats": stats}

    dedup: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for item in raw_sources:
        if not isinstance(item, dict):
            stats["dropped_invalid"] += 1
            continue
        url = _norm_str(item.get("bookSourceUrl"))
        name = _norm_str(item.get("bookSourceName"))
        if not url or not name or not _valid_http_source_url(url):
            stats["dropped_invalid"] += 1
            continue
        if type(item.get("bookSourceType")) is not int or not is_legado_v3_text_structure(item):
            # Distinguish non-text integer types (1=audio, 2=manga, 3=file, 4=etc.) vs legacy v2
            if type(item.get("bookSourceType")) is int and item.get("bookSourceType") != 0:
                stats["dropped_non_text"] += 1
            else:
                stats["dropped_legacy_v2"] += 1
            continue
        if is_non_text_source(item):
            stats["dropped_non_text"] += 1
            continue
        if is_non_novel_source(item):
            stats["dropped_non_novel"] += 1
            continue
        if is_sensitive_source(item):
            stats["dropped_sensitive"] += 1
            continue
        group = _norm_str(item.get("bookSourceGroup"))
        if _DEAD_GROUP_RE.search(group):
            stats["dropped_dead_group"] += 1
            continue

        norm_key = url.rstrip("/").casefold()
        cleaned = _sanitize_source_headers(item)
        cleaned["enabled"] = bool(item.get("enabled", True))
        if norm_key in dedup:
            stats["dropped_duplicate"] += 1
            prev = dedup[norm_key]
            # Prefer enabled and higher weight
            if (cleaned["enabled"], int(cleaned.get("weight") or 0)) > (
                prev["enabled"],
                int(prev.get("weight") or 0),
            ):
                dedup[norm_key] = cleaned
            continue
        dedup[norm_key] = cleaned
        order.append(norm_key)

    all_clean = [dedup[k] for k in order]
    static_clean: list[dict[str, Any]] = []

    for src in all_clean:
        if src["enabled"]:
            stats["all_clean_enabled"] += 1
        else:
            stats["all_clean_disabled"] += 1
            stats["skipped_disabled_for_static"] += 1
            continue

        if has_dynamic_js(src):
            stats["skipped_dynamic_js_for_static"] += 1
            continue

        rs = src.get("ruleSearch") or {}
        rt = src.get("ruleToc") or {}
        rc = src.get("ruleContent") or {}
        if not (
            _norm_str(src.get("searchUrl"))
            and _norm_str(rs.get("bookList"))
            and _norm_str(rs.get("name"))
            and _norm_str(rt.get("chapterList"))
            and _norm_str(rc.get("content"))
        ):
            stats["skipped_missing_search_for_static"] += 1
            continue
        static_clean.append(src)

    stats["all_clean_total"] = len(all_clean)
    stats["static_clean_total"] = len(static_clean)
    return {"all_clean": all_clean, "static_clean": static_clean, "stats": stats}


def clean_book_sources_file(
    input_path: Path | str,
    out_all_path: Path | str,
    out_static_path: Path | str,
) -> dict[str, Any]:
    """Clean a Legado JSON file and write clean_legado_all.json & clean_legado_static.json."""
    raw = json.loads(Path(input_path).read_text(encoding="utf-8-sig"))
    result = clean_book_sources(raw)
    out_all = Path(out_all_path)
    out_static = Path(out_static_path)
    out_all.parent.mkdir(parents=True, exist_ok=True)
    out_static.parent.mkdir(parents=True, exist_ok=True)
    out_all.write_text(json.dumps(result["all_clean"], ensure_ascii=False, indent=2), encoding="utf-8")
    out_static.write_text(json.dumps(result["static_clean"], ensure_ascii=False, indent=2), encoding="utf-8")
    return result["stats"]


# ─────────────────────────── SSRF-safe HTTP fetcher ───────────────────────────


def _same_origin(url_a: str, url_b: str) -> bool:
    a = urlsplit(url_a)
    b = urlsplit(url_b)
    sa = (a.scheme or "").lower()
    sb = (b.scheme or "").lower()
    pa = a.port or (443 if sa == "https" else 80)
    pb = b.port or (443 if sb == "https" else 80)
    return sa == sb and (a.hostname or "").lower() == (b.hostname or "").lower() and pa == pb


def _validate_target_syntax(url: str) -> tuple[str, str, int]:
    """Validate URL syntax, literal IP, and internal hostnames before DNS."""
    try:
        target = public_target(url)
    except ValueError as exc:
        raise UnsafeSourceUrlError(f"blocked non-public url: {exc}") from exc
    host = (target.raw_host or "").rstrip(".").lower()
    if not host or host in {"localhost"} or host.endswith((".localhost", ".local", ".internal")):
        raise UnsafeSourceUrlError("blocked localhost or internal host")
    port = target.port or (443 if target.scheme == "https" else 80)
    return str(target), host, port


class _PinnedPublicResolver(PublicResolver):
    """aiohttp resolver that binds sockets strictly to vetted public IPs (anti-DNS-rebinding)."""

    def __init__(self, custom_resolver=None):
        super().__init__(error_type=UnsafeSourceUrlError, error_message="blocked non-public resolved IP")
        self._custom_resolver = custom_resolver

    async def resolve(self, host, port=0, family=0):
        clean_host = (host or "").rstrip(".").lower()
        if not clean_host or clean_host in {"localhost"} or clean_host.endswith((".localhost", ".local", ".internal")):
            raise UnsafeSourceUrlError("blocked localhost or internal host")
        if self._custom_resolver is not None:
            try:
                ips = await self._custom_resolver(clean_host, int(port or 0))
            except OSError as exc:
                raise UnsafeSourceUrlError(f"dns resolution failed: {type(exc).__name__}") from exc
            if not ips or any(not public_ip(ip) for ip in ips):
                raise UnsafeSourceUrlError("blocked non-public resolved IP")
            records = []
            for ip in ips:
                fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
                records.append(
                    {
                        "hostname": host,
                        "host": ip,
                        "port": int(port or 0),
                        "family": fam,
                        "proto": 0,
                        "flags": socket.AI_NUMERICHOST,
                    }
                )
            return records
        return await super().resolve(host, port, family)


async def _default_resolve_ips(host: str, port: int) -> list[str]:
    resolver = PublicResolver(error_type=UnsafeSourceUrlError, error_message="blocked non-public resolved IP")
    try:
        records = await resolver.resolve(host, port)
    except UnsafeSourceUrlError:
        raise
    except OSError as exc:
        raise UnsafeSourceUrlError(f"dns resolution failed: {type(exc).__name__}") from exc
    return list(dict.fromkeys(row["host"] for row in records if row.get("host")))


async def validate_public_url(url: str, *, resolver=None) -> str:
    """Validate URL syntax, literal IP, and DNS resolution against SSRF."""
    validated_url, host, port = _validate_target_syntax(url)
    resolve_fn = resolver or _default_resolve_ips
    try:
        ips = await resolve_fn(host, port)
    except UnsafeSourceUrlError:
        raise
    except OSError as exc:
        raise UnsafeSourceUrlError(f"dns resolution failed: {type(exc).__name__}") from exc
    if not ips or any(not public_ip(ip) for ip in ips):
        raise UnsafeSourceUrlError("blocked non-public resolved IP")
    return validated_url


def decode_html_bytes(raw: bytes, *, hint_charset: str = "", content_type: str = "") -> str:
    """Detect encoding safely using hint, headers, HTML meta, charset_normalizer/chardet."""
    if not raw:
        return ""
    candidates: list[str] = []
    if hint_charset:
        candidates.append(hint_charset.strip())
    if m := re.search(r"charset=([a-zA-Z0-9._-]+)", content_type or "", re.I):
        candidates.append(m.group(1))
    head = raw[:4096]
    if m := re.search(rb"charset\s*=\s*['\"]?([a-zA-Z0-9._-]+)", head, re.I):
        candidates.append(m.group(1).decode("ascii", errors="ignore"))

    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass

    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass

    if charset_normalizer is not None:
        match = charset_normalizer.from_bytes(raw).best()
        if match is not None and match.encoding:
            try:
                return str(match)
            except Exception:
                pass
    if chardet is not None:
        detected = chardet.detect(raw[:16384]) or {}
        if enc := detected.get("encoding"):
            try:
                return raw.decode(enc, errors="replace")
            except LookupError:
                pass
    return raw.decode("utf-8", errors="replace")


async def safe_fetch_text(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | str | None = None,
    charset: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_RESPONSE_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver=None,
) -> tuple[str, str]:
    """Fetch public HTTP text with IP-pinned PublicResolver (anti-DNS-rebinding),
    cross-origin credential stripping, and hard byte cap.
    """
    req_headers: dict[str, str] = {"User-Agent": DEFAULT_UA, **(headers or {})}
    current_url = url
    current_method = method.upper()
    current_data = data

    # Production path (no mock httpx transport): bind TCP sockets directly to PublicResolver's
    # vetted public IPs via aiohttp.TCPConnector, closing the DNS-rebinding TOCTOU window.
    if transport is None:
        connector = aiohttp.TCPConnector(resolver=_PinnedPublicResolver(custom_resolver=resolver))
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=client_timeout,
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            for hop in range(max_redirects + 1):
                validated_url, _, _ = _validate_target_syntax(current_url)
                try:
                    async with session.request(
                        current_method,
                        validated_url,
                        headers=req_headers,
                        data=current_data if current_method == "POST" else None,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in {301, 302, 303, 307, 308}:
                            location = resp.headers.get("Location")
                            if not location or hop >= max_redirects:
                                raise ValueError("too many redirects or missing Location")
                            next_url = urljoin(validated_url, location)
                            if not _same_origin(validated_url, next_url):
                                req_headers = _strip_sensitive_headers(req_headers)
                            current_url = next_url
                            if resp.status in {301, 302, 303}:
                                current_method = "GET"
                                current_data = None
                            continue

                        if resp.status >= 400:
                            raise ValueError(f"http status {resp.status}")

                        cl_header = resp.headers.get("Content-Length")
                        if cl_header and cl_header.isdigit() and int(cl_header) > max_bytes:
                            raise ResponseTooLargeError("response exceeds max_bytes")

                        buf = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                raise ResponseTooLargeError("response exceeds max_bytes")
                        text = decode_html_bytes(
                            bytes(buf),
                            hint_charset=charset,
                            content_type=resp.headers.get("Content-Type", ""),
                        )
                        return text, validated_url
                except aiohttp.ClientConnectorError as exc:
                    if isinstance(exc.os_error, UnsafeSourceUrlError):
                        raise exc.os_error from exc
                    raise
        raise ValueError("redirect loop")

    # Mock-transport path (offline unit tests with httpx.MockTransport)
    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=timeout,
        trust_env=False,
        transport=transport,
    ) as client:
        for hop in range(max_redirects + 1):
            validated_url = await validate_public_url(current_url, resolver=resolver)
            async with client.stream(
                current_method,
                validated_url,
                headers=req_headers,
                content=current_data if current_method == "POST" else None,
            ) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location or hop >= max_redirects:
                        raise ValueError("too many redirects or missing Location")
                    next_url = urljoin(validated_url, location)
                    if not _same_origin(validated_url, next_url):
                        req_headers = _strip_sensitive_headers(req_headers)
                    current_url = next_url
                    if resp.status_code in {301, 302, 303}:
                        current_method = "GET"
                        current_data = None
                    continue

                if resp.status_code >= 400:
                    raise ValueError(f"http status {resp.status_code}")

                cl_header = resp.headers.get("content-length")
                if cl_header and cl_header.isdigit() and int(cl_header) > max_bytes:
                    raise ResponseTooLargeError("response exceeds max_bytes")

                buf = bytearray()
                async for chunk in resp.aiter_bytes(65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ResponseTooLargeError("response exceeds max_bytes")
                text = decode_html_bytes(
                    bytes(buf),
                    hint_charset=charset,
                    content_type=resp.headers.get("content-type", ""),
                )
                return text, validated_url

    raise ValueError("redirect loop")


# ─────────────────────────── Static Legado rule engine ───────────────────────────


def assert_static_rule(rule: str) -> str:
    """Reject any rule containing JS/dynamic host calls."""
    text = (rule or "").strip()
    if not text:
        return ""
    if _JS_MARKER_RE.search(text) or _DYNAMIC_TEMPLATE_RE.search(text):
        raise UnsupportedDynamicRuleError(f"dynamic/JS rule rejected: {text[:80]}")
    return text


def _split_regex_suffix(rule: str) -> tuple[str, list[tuple[str, str, bool]]]:
    """Parse Legado `##pattern##replacement` (optional trailing `###` for first-only)."""
    if "##" not in rule:
        return rule, []
    first_only = rule.endswith("###")
    work = rule[:-3] if first_only else rule
    parts = work.split("##")
    selector = parts[0]
    pattern = parts[1] if len(parts) >= 2 else ""
    replacement = parts[2] if len(parts) >= 3 else ""
    ops = [(pattern, replacement, first_only)] if pattern else []
    return selector, ops


def _is_safe_regex_pattern(pattern: str) -> bool:
    if not pattern or len(pattern) > MAX_REGEX_PATTERN_LEN:
        return False
    if _NESTED_QUANTIFIER_RE.search(pattern):
        return False
    return True


def _apply_regex_ops(text: str, ops: list[tuple[str, str, bool]]) -> str:
    out = text[:MAX_REGEX_INPUT_CHARS] if len(text) > MAX_REGEX_INPUT_CHARS else text
    for pattern, repl, first_only in ops:
        if not _is_safe_regex_pattern(pattern):
            continue
        try:
            out = re.sub(pattern, repl, out, count=1 if first_only else 0, flags=re.S)
        except re.error:
            continue
    return out


def _eval_jsonpath(data: Any, expr: str) -> list[Any]:
    """Minimal safe JSONPath evaluator supporting `$.a.b`, `$.a[*].b`, `$.a[0].b`."""
    path = expr.strip()
    if path.startswith("$."):
        path = path[2:]
    elif path.startswith("$"):
        path = path[1:]
    if not path:
        return [data]

    nodes = [data]
    for seg in path.split("."):
        if not seg:
            continue
        next_nodes: list[Any] = []
        m = re.fullmatch(r"([^\[\]]+)?(?:\[(\*|-?\d+)\])?", seg)
        if not m:
            return []
        key, idx = m.group(1), m.group(2)
        for node in nodes:
            cur = node
            if key:
                if isinstance(cur, dict) and key in cur:
                    cur = cur[key]
                else:
                    continue
            if idx is None:
                next_nodes.append(cur)
            elif idx == "*":
                if isinstance(cur, list):
                    next_nodes.extend(cur)
                elif isinstance(cur, dict):
                    next_nodes.extend(cur.values())
            else:
                i = int(idx)
                if isinstance(cur, list) and -len(cur) <= i < len(cur):
                    next_nodes.append(cur[i])
        nodes = next_nodes
        if not nodes:
            break
    return nodes


def _select_soup_step(nodes: list[Tag], token: str) -> list[Any]:
    """Evaluate one Legado `@`-chain step on BeautifulSoup Tag nodes."""
    tok = token.strip()
    if not tok:
        return nodes

    # Terminal extractors
    if tok in {"text", "textNodes", "ownText", "html", "all", "href", "src", "content", "title", "alt"}:
        out: list[str] = []
        for n in nodes:
            if not isinstance(n, Tag):
                out.append(str(n))
                continue
            if tok == "text":
                out.append(n.get_text("\n", strip=True))
            elif tok == "textNodes":
                parts = [str(s).strip() for s in n.find_all(string=True, recursive=False) if str(s).strip()]
                out.append("\n".join(parts))
            elif tok == "ownText":
                parts = [str(s).strip() for s in n.find_all(string=True, recursive=False) if str(s).strip()]
                out.append(" ".join(parts))
            elif tok in {"html", "all"}:
                out.append(str(n))
            else:
                val = n.get(tok)
                if isinstance(val, list):
                    val = " ".join(str(x) for x in val)
                if val:
                    out.append(str(val).strip())
        return out

    # Explicit index suffix: e.g. class.item.0 or tag.li.-1 or div.0
    index: int | None = None
    m_cls = re.fullmatch(r"class\.([^.\s]+)(?:\.(-?\d+))?", tok)
    m_id = re.fullmatch(r"id\.([^.\s]+)(?:\.(-?\d+))?", tok)
    m_tag = re.fullmatch(r"tag\.([^.\s]+)(?:\.(-?\d+))?", tok)

    found: list[Tag] = []
    if m_cls:
        cls_name = m_cls.group(1)
        index = int(m_cls.group(2)) if m_cls.group(2) is not None else None
        for n in nodes:
            if isinstance(n, Tag):
                found.extend(n.find_all(class_=cls_name))
    elif m_id:
        id_name = m_id.group(1)
        index = int(m_id.group(2)) if m_id.group(2) is not None else None
        for n in nodes:
            if isinstance(n, Tag):
                found.extend(n.find_all(id=id_name))
    elif m_tag:
        tag_name = m_tag.group(1)
        index = int(m_tag.group(2)) if m_tag.group(2) is not None else None
        for n in nodes:
            if isinstance(n, Tag):
                found.extend(n.find_all(tag_name))
    else:
        # CSS selector (possibly with trailing .N index only if unambiguous)
        css = tok[4:].strip() if tok.startswith("css:") else tok
        for n in nodes:
            if isinstance(n, Tag):
                try:
                    found.extend(n.select(css))
                except Exception:
                    continue

    if index is not None:
        if -len(found) <= index < len(found):
            return [found[index]]
        return []
    return found


def _eval_single_selector(doc: Any, selector: str, *, is_list: bool = False) -> list[Any]:
    sel = selector.strip()
    if not sel:
        return []

    # JSONPath
    if sel.startswith("$.") or sel == "$":
        payload = doc
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return []
        if not isinstance(payload, (dict, list)):
            return []
        vals = _eval_jsonpath(payload, sel)
        if is_list and len(vals) == 1 and isinstance(vals[0], list):
            return vals[0]
        return vals

    # XPath
    if sel.startswith("//") or sel.startswith("./") or sel.startswith("@XPath:"):
        xpath = sel[7:].strip() if sel.startswith("@XPath:") else sel
        if isinstance(doc, str):
            tree = lxml_html.fromstring(doc)
        elif isinstance(doc, Tag):
            tree = lxml_html.fromstring(str(doc))
        else:
            tree = doc
        try:
            res = tree.xpath(xpath)
        except Exception:
            return []
        if not isinstance(res, list):
            return [res]
        out = []
        for item in res:
            if hasattr(item, "tag"):
                out.append(BeautifulSoup(lxml_html.tostring(item, encoding="unicode"), "lxml"))
            else:
                out.append(str(item))
        return out

    # BeautifulSoup HTML / CSS / Legado `@` chain
    if isinstance(doc, Tag):
        root: Tag = doc
    elif isinstance(doc, str):
        root = BeautifulSoup(doc, "lxml")
    else:
        return []

    if sel.startswith("@css:"):
        rest = sel[5:].strip()
        steps = [p.strip() for p in rest.split("@") if p.strip()]
        if steps:
            nodes: list[Any] = list(root.select(steps[0]))
            for step in steps[1:]:
                nodes = _select_soup_step(nodes, step)
            return nodes
        return []

    steps = [p.strip() for p in sel.split("@") if p.strip()]
    nodes = [root]
    for step in steps:
        nodes = _select_soup_step(nodes, step)
        if not nodes:
            break
    return nodes


def eval_static_list(doc: Any, rule: str) -> list[Any]:
    """Evaluate a Legado list rule (e.g. bookList / chapterList)."""
    cleaned = assert_static_rule(rule)
    if not cleaned:
        return []
    for branch in cleaned.split("||"):
        sel, _ = _split_regex_suffix(branch.strip())
        res = _eval_single_selector(doc, sel, is_list=True)
        if res:
            return res
    return []


def eval_static_text(doc: Any, rule: str, *, base_url: str = "", resolve_url: bool = False) -> str:
    """Evaluate a Legado scalar rule and return normalized text/URL."""
    cleaned = assert_static_rule(rule)
    if not cleaned:
        return ""

    for or_branch in cleaned.split("||"):
        and_parts: list[str] = []
        for part in or_branch.split("&&"):
            sel, ops = _split_regex_suffix(part.strip())
            items = _eval_single_selector(doc, sel, is_list=False)
            if not items:
                continue
            rendered: list[str] = []
            for item in items:
                if isinstance(item, Tag):
                    rendered.append(item.get_text("\n", strip=True))
                elif isinstance(item, (dict, list)):
                    rendered.append(json.dumps(item, ensure_ascii=False))
                else:
                    rendered.append(str(item).strip())
            joined = "\n".join(x for x in rendered if x)
            if ops:
                joined = _apply_regex_ops(joined, ops)
            if joined.strip():
                and_parts.append(joined.strip())
        if and_parts:
            value = "\n".join(and_parts).strip()
            if resolve_url and base_url and value:
                value = urljoin(base_url, value)
            return value
    return ""


def _parse_search_url(source: dict[str, Any], keyword: str) -> tuple[str, str, bytes | None, dict[str, str], str]:
    """Expand Legado static `searchUrl` into (url, method, body, headers, charset)."""
    raw_search = assert_static_rule(_norm_str(source.get("searchUrl")))
    if not raw_search:
        raise ValueError("empty searchUrl")
    base_url = _norm_str(source.get("bookSourceUrl"))

    url_part = raw_search
    cfg: dict[str, Any] = {}
    if ",{" in raw_search:
        idx = raw_search.find(",{")
        url_part = raw_search[:idx].strip()
        cfg_str = raw_search[idx + 1 :].strip()
        assert_static_rule(cfg_str)
        try:
            loaded = json.loads(cfg_str)
            if isinstance(loaded, dict):
                cfg = loaded
        except ValueError as exc:
            raise UnsupportedDynamicRuleError("non-JSON searchUrl options") from exc

    charset = _norm_str(cfg.get("charset")) or "utf-8"
    method = (_norm_str(cfg.get("method")) or "GET").upper()
    if method not in {"GET", "POST"}:
        raise UnsupportedDynamicRuleError(f"unsupported HTTP method: {method}")

    try:
        encoded_key = quote(keyword, encoding=charset, errors="ignore")
    except LookupError:
        encoded_key = quote(keyword, encoding="utf-8", errors="ignore")

    url_expanded = url_part.replace("{{key}}", encoded_key).replace("{{page}}", "1")
    full_url = urljoin(base_url.rstrip("/") + "/", url_expanded) if base_url else url_expanded

    headers: dict[str, str] = {}
    raw_hdr = source.get("header")
    if isinstance(raw_hdr, str) and raw_hdr.strip():
        assert_static_rule(raw_hdr)
        try:
            parsed_hdr = json.loads(raw_hdr)
            if isinstance(parsed_hdr, dict):
                headers.update(_strip_sensitive_headers(parsed_hdr))
        except ValueError:
            pass
    if isinstance(cfg.get("headers"), dict):
        headers.update(_strip_sensitive_headers(cfg["headers"]))

    body_bytes: bytes | None = None
    if method == "POST":
        raw_body = _norm_str(cfg.get("body"))
        body_str = raw_body.replace("{{key}}", encoded_key).replace("{{page}}", "1")
        body_bytes = body_str.encode("utf-8")
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    return full_url, method, body_bytes, headers, charset


def _clean_chapter_text(raw: str) -> str:
    if not raw:
        return ""
    text = raw
    if "<" in text and ">" in text:
        text = re.sub(r"(?i)<br\s*/?>", "\n", text)
        text = re.sub(r"(?i)</p\s*>", "\n", text)
        text = BeautifulSoup(text, "lxml").get_text("\n")
    text = unescape(text).replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    return "\n\n".join(lines)


class StaticSourceEngine:
    """Pure-static no-JS Legado 3.0 book source engine with SSRF protection."""

    def __init__(
        self,
        sources: list[dict[str, Any]] | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver=None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.sources: list[dict[str, Any]] = [_sanitize_source_headers(s) for s in (sources or []) if isinstance(s, dict)]
        self._transport = transport
        self._resolver = resolver
        self.timeout = timeout

    @classmethod
    def from_file(cls, path: Path | str, **kwargs) -> StaticSourceEngine:
        p = Path(path)
        if not p.is_file():
            return cls([], **kwargs)
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return cls(data if isinstance(data, list) else [], **kwargs)

    def get_source(self, source_url: str) -> dict[str, Any] | None:
        norm = source_url.rstrip("/").casefold()
        for src in self.sources:
            if _norm_str(src.get("bookSourceUrl")).rstrip("/").casefold() == norm:
                return src
        return None

    async def search_in_source(self, source: dict[str, Any], keyword: str, limit: int = 5) -> list[dict[str, Any]]:
        if has_dynamic_js(source):
            raise UnsupportedDynamicRuleError("source uses dynamic JS")
        url, method, body, headers, charset = _parse_search_url(source, keyword)
        page, final_url = await safe_fetch_text(
            url,
            method=method,
            headers=headers,
            data=body,
            charset=charset,
            timeout=self.timeout,
            transport=self._transport,
            resolver=self._resolver,
        )
        rs = source.get("ruleSearch") or {}

        def _parse_search() -> list[dict[str, Any]]:
            items = eval_static_list(page, _norm_str(rs.get("bookList")))
            results: list[dict[str, Any]] = []
            for item in items[: max(1, limit)]:
                title = eval_static_text(item, _norm_str(rs.get("name")))
                book_url = eval_static_text(item, _norm_str(rs.get("bookUrl")), base_url=final_url, resolve_url=True)
                if not title or not book_url:
                    continue
                results.append(
                    {
                        "title": title[:160],
                        "author": clean_author_name(eval_static_text(item, _norm_str(rs.get("author")))),
                        "book_url": book_url,
                        "source_url": _norm_str(source.get("bookSourceUrl")),
                        "source_name": _norm_str(source.get("bookSourceName")),
                        "intro": eval_static_text(item, _norm_str(rs.get("intro")))[:300],
                        "last_chapter": eval_static_text(item, _norm_str(rs.get("lastChapter")))[:120],
                        "engine": "static",
                    }
                )
            return results

        async with asyncio.timeout(5.0):
            return await asyncio.to_thread(_parse_search)

    async def search(
        self,
        keyword: str,
        *,
        limit: int = 10,
        max_sources: int = 8,
        health_check=None,
        record_health=None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        tried = 0
        for src in self.sources:
            if tried >= max_sources or len(results) >= limit:
                break
            if not src.get("enabled", True):
                continue
            src_url = _norm_str(src.get("bookSourceUrl"))
            if callable(health_check) and health_check(src_url):
                continue
            tried += 1
            try:
                found = await self.search_in_source(src, keyword, limit=min(5, limit - len(results)))
                if callable(record_health):
                    record_health(src_url, True, "")
                results.extend(found)
            except Exception as exc:
                if callable(record_health):
                    record_health(src_url, False, type(exc).__name__)
                logger.debug("Static source search failed (%s): %s", src_url, type(exc).__name__)
        return results[:limit]

    @staticmethod
    def _source_request_options(source: dict[str, Any]) -> tuple[dict[str, str], str]:
        headers: dict[str, str] = {}
        raw_hdr = source.get("header")
        if isinstance(raw_hdr, dict):
            headers.update(_strip_sensitive_headers(raw_hdr))
        elif isinstance(raw_hdr, str) and raw_hdr.strip():
            assert_static_rule(raw_hdr)
            try:
                parsed_hdr = json.loads(raw_hdr)
                if isinstance(parsed_hdr, dict):
                    headers.update(_strip_sensitive_headers(parsed_hdr))
            except ValueError:
                pass
        charset = _norm_str(source.get("charset"))
        if not charset:
            raw_search = _norm_str(source.get("searchUrl"))
            if ",{" in raw_search:
                cfg_str = raw_search[raw_search.find(",{") + 1 :].strip()
                try:
                    loaded = json.loads(cfg_str)
                    if isinstance(loaded, dict):
                        charset = _norm_str(loaded.get("charset"))
                except ValueError:
                    pass
        return headers, charset

    async def get_chapters(self, source: dict[str, Any], book_url: str) -> list[dict[str, Any]]:
        if has_dynamic_js(source):
            raise UnsupportedDynamicRuleError("source uses dynamic JS")
        headers, charset = self._source_request_options(source)
        page, final_url = await safe_fetch_text(
            book_url,
            headers=headers or None,
            charset=charset,
            timeout=self.timeout,
            transport=self._transport,
            resolver=self._resolver,
        )
        rinfo = source.get("ruleBookInfo") or {}
        toc_url_rule = _norm_str(rinfo.get("tocUrl"))
        toc_page, toc_base = page, final_url
        if toc_url_rule:
            toc_url = eval_static_text(page, toc_url_rule, base_url=final_url, resolve_url=True)
            if toc_url and toc_url != final_url:
                toc_page, toc_base = await safe_fetch_text(
                    toc_url,
                    headers=headers or None,
                    charset=charset,
                    timeout=self.timeout,
                    transport=self._transport,
                    resolver=self._resolver,
                )
        rt = source.get("ruleToc") or {}

        def _parse_toc() -> list[dict[str, Any]]:
            nodes = eval_static_list(toc_page, _norm_str(rt.get("chapterList")))
            chapters: list[dict[str, Any]] = []
            for idx, node in enumerate(nodes, 1):
                title = eval_static_text(node, _norm_str(rt.get("chapterName"))) or f"第{idx}章"
                ch_url = eval_static_text(node, _norm_str(rt.get("chapterUrl")), base_url=toc_base, resolve_url=True)
                if ch_url:
                    chapters.append({"chapter_idx": idx, "title": title[:160], "url": ch_url})
            return chapters

        async with asyncio.timeout(5.0):
            return await asyncio.to_thread(_parse_toc)

    async def get_chapter_content(self, source: dict[str, Any], chapter_url: str) -> str:
        if has_dynamic_js(source):
            raise UnsupportedDynamicRuleError("source uses dynamic JS")
        headers, charset = self._source_request_options(source)
        page, _ = await safe_fetch_text(
            chapter_url,
            headers=headers or None,
            charset=charset,
            timeout=self.timeout,
            transport=self._transport,
            resolver=self._resolver,
        )
        rc = source.get("ruleContent") or {}

        def _parse_content() -> str:
            raw = eval_static_text(page, _norm_str(rc.get("content")))
            return _clean_chapter_text(raw)

        async with asyncio.timeout(5.0):
            return await asyncio.to_thread(_parse_content)


# ─────────────────────────── hectorqin/reader HTTP API client ───────────────────────────


def validate_reader_base_url(base_url: str) -> str:
    """Strictly restrict ReaderClient to localhost / 127.0.0.1 to prevent SSRF (empty disables)."""
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or host not in {"127.0.0.1", "localhost"}:
        raise UnsafeSourceUrlError("reader_base_url must point to 127.0.0.1 or localhost")
    if parts.username is not None or parts.password is not None:
        raise UnsafeSourceUrlError("reader_base_url must not contain credentials")
    return raw


def _is_reader_auth_error(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict) or payload.get("isSuccess") is not False:
        return False
    msg = _norm_str(payload.get("errorMsg"))
    return msg == "NEED_LOGIN" or "请登录" in msg or "请重新登录" in msg


class ReaderClient:
    """Local `hectorqin/reader` (/reader3/*) HTTP API client with silent degradation."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        access_token: str = "",
        auth_file: Path | str | None = None,
        timeout: float = 15.0,
        toc_timeout: float = READER_TOC_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if base_url is None:
            raw = os.getenv("MEDIA_SURF_READER_BASE_URL", "").strip()
        else:
            raw = base_url.strip()
        self.base_url = validate_reader_base_url(raw)
        self._explicit_token = (access_token or "").strip()
        self.access_token = self._explicit_token
        self.auth_file = Path(auth_file) if auth_file else None
        self.timeout = timeout
        self.toc_timeout = float(toc_timeout or READER_TOC_TIMEOUT)
        self._transport = transport
        self._auth_lock = asyncio.Lock()

    def _params(self, extra: dict[str, Any] | None = None, *, include_token: bool = True) -> dict[str, Any]:
        params = dict(extra or {})
        if include_token and self.access_token:
            params["accessToken"] = self.access_token
        return params

    def _resolve_auth_file(self) -> Path | None:
        if self.auth_file is None:
            return None
        if self.auth_file.is_file():
            return self.auth_file
        if self.auth_file.parent.name == "secrets":
            alt = self.auth_file.parent.parent / self.auth_file.name
        else:
            alt = self.auth_file.parent / "secrets" / self.auth_file.name
        return alt if alt.is_file() else None

    def _load_auth_credentials(self) -> dict[str, str] | None:
        target = self._resolve_auth_file()
        if target is None:
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        username = _norm_str(raw.get("username"))
        password = _norm_str(raw.get("password"))
        invite_code = _norm_str(raw.get("inviteCode"))
        if not username or not password:
            return None
        return {"username": username, "password": password, "inviteCode": invite_code}

    async def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
        include_token: bool = True,
        max_bytes: int = MAX_READER_CONTENT_BYTES,
    ) -> tuple[int, bytes] | None:
        if not self.base_url:
            return None
        url = f"{self.base_url}{path}"
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=self.timeout if timeout is None else timeout,
                trust_env=False,
                transport=self._transport,
            ) as client:
                async with client.stream(
                    method,
                    url,
                    params=self._params(params, include_token=include_token),
                    json=json_body,
                ) as resp:
                    cl_header = resp.headers.get("content-length")
                    if cl_header and cl_header.isdigit() and int(cl_header) > max_bytes:
                        raise ResponseTooLargeError(f"reader response exceeds limit ({max_bytes} bytes)")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(65536):
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise ResponseTooLargeError(f"reader response exceeds limit ({max_bytes} bytes)")
                    return resp.status_code, bytes(buf)
        except ResponseTooLargeError:
            raise
        except Exception as exc:
            logger.debug("ReaderClient %s failed (%s)", path, type(exc).__name__)
            return None

    async def _login_with_credentials(self, creds: dict[str, str]) -> str:
        # Try existing local account login first; if not yet registered, bootstrap once via inviteCode.
        login_resp = await self._raw_request(
            "POST",
            "/reader3/login",
            json_body={
                "username": creds["username"],
                "password": creds["password"],
                "isLogin": True,
            },
            timeout=min(self.timeout, 8.0),
            include_token=False,
            max_bytes=MAX_READER_CONTENT_BYTES,
        )
        if login_resp is not None and login_resp[0] == 200:
            try:
                data = json.loads(login_resp[1].decode("utf-8", errors="replace"))
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("isSuccess") is True:
                tok = _norm_str((data.get("data") or {}).get("accessToken")) if isinstance(data.get("data"), dict) else ""
                if tok:
                    return tok

        invite_code = creds.get("inviteCode", "")
        if not invite_code:
            return ""
        reg_resp = await self._raw_request(
            "POST",
            "/reader3/login",
            json_body={
                "username": creds["username"],
                "password": creds["password"],
                "isLogin": False,
                "code": invite_code,
            },
            timeout=min(self.timeout, 8.0),
            include_token=False,
            max_bytes=MAX_READER_CONTENT_BYTES,
        )
        if reg_resp is not None and reg_resp[0] == 200:
            try:
                data = json.loads(reg_resp[1].decode("utf-8", errors="replace"))
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("isSuccess") is True:
                tok = _norm_str((data.get("data") or {}).get("accessToken")) if isinstance(data.get("data"), dict) else ""
                if tok:
                    return tok
        return ""

    async def ensure_auth(self, *, force: bool = False) -> str:
        """Ensure an accessToken is available when a local credential file is configured."""
        if self._explicit_token:
            self.access_token = self._explicit_token
            return self.access_token
        if self.access_token and not force:
            return self.access_token
        if self.auth_file is None:
            return ""
        async with self._auth_lock:
            if self.access_token and not force:
                return self.access_token
            creds = self._load_auth_credentials()
            if not creds:
                return ""
            tok = await self._login_with_credentials(creds)
            if tok:
                self.access_token = tok
            return self.access_token

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
        require_auth: bool = True,
        max_bytes: int = MAX_READER_CONTENT_BYTES,
    ) -> dict[str, Any] | None:
        if require_auth and not self.access_token and self.auth_file is not None:
            await self.ensure_auth()
        resp = await self._raw_request(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
            include_token=require_auth,
            max_bytes=max_bytes,
        )
        if resp is None or resp[0] != 200:
            return None
        try:
            payload = json.loads(resp[1].decode("utf-8", errors="replace"))
        except ValueError:
            return None
        result = payload if isinstance(payload, dict) else {"isSuccess": True, "data": payload}
        if require_auth and _is_reader_auth_error(result) and not self._explicit_token and self.auth_file is not None:
            refreshed = await self.ensure_auth(force=True)
            if refreshed:
                retry_resp = await self._raw_request(
                    method,
                    path,
                    params=params,
                    json_body=json_body,
                    timeout=timeout,
                    include_token=True,
                    max_bytes=max_bytes,
                )
                if retry_resp is not None and retry_resp[0] == 200:
                    try:
                        retry_payload = json.loads(retry_resp[1].decode("utf-8", errors="replace"))
                        result = (
                            retry_payload
                            if isinstance(retry_payload, dict)
                            else {"isSuccess": True, "data": retry_payload}
                        )
                    except ValueError:
                        return None
        return result

    async def health(self) -> dict[str, Any]:
        """Probe local hectorqin/reader service without raising."""
        if not self.base_url:
            return {"ok": False, "base_url": "", "status": "unconfigured"}
        probe_timeout = min(self.timeout, 5.0)
        if not self.access_token and self.auth_file is not None:
            await self.ensure_auth()
        resp = await self._raw_request(
            "GET",
            "/reader3/getBookSources",
            params={"simple": 1},
            timeout=probe_timeout,
            include_token=True,
            max_bytes=MAX_READER_LIST_BYTES,
        )
        if resp is None:
            return {"ok": False, "base_url": self.base_url, "status": "offline"}
        if resp[0] == 200:
            try:
                payload = json.loads(resp[1].decode("utf-8", errors="replace"))
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                if _is_reader_auth_error(payload) and not self._explicit_token and self.auth_file is not None:
                    if await self.ensure_auth(force=True):
                        retry = await self._raw_request(
                            "GET",
                            "/reader3/getBookSources",
                            params={"simple": 1},
                            timeout=probe_timeout,
                            include_token=True,
                            max_bytes=MAX_READER_LIST_BYTES,
                        )
                        if retry is not None and retry[0] == 200:
                            try:
                                payload = json.loads(retry[1].decode("utf-8", errors="replace"))
                            except ValueError:
                                payload = None
                if isinstance(payload, dict):
                    ok = bool(payload.get("isSuccess", True))
                    data = payload.get("data")
                    return {
                        "ok": ok,
                        "base_url": self.base_url,
                        "status": "online" if ok else "error",
                        "source_count": len(data) if isinstance(data, list) else 0,
                        "authenticated": bool(self.access_token),
                    }
        # Fallback health probe: GET / (200 HTML)
        root_resp = await self._raw_request("GET", "/", timeout=probe_timeout, include_token=False, max_bytes=MAX_READER_CONTENT_BYTES)
        if root_resp is not None and root_resp[0] == 200:
            return {
                "ok": True,
                "base_url": self.base_url,
                "status": "online",
                "authenticated": bool(self.access_token),
            }
        return {"ok": False, "base_url": self.base_url, "status": "error"}

    async def get_book_sources(self, *, simple: bool = True) -> list[dict[str, Any]]:
        params = {"simple": 1} if simple else None
        payload = await self._request_json(
            "GET", "/reader3/getBookSources", params=params, max_bytes=MAX_READER_LIST_BYTES
        )
        if not payload or payload.get("isSuccess") is False:
            return []
        data = payload.get("data")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    @staticmethod
    def _parse_search_rows(
        raw_items: list[Any],
        *,
        cap: int,
        seen_keys: set[tuple[str, str]],
        per_source_counts: dict[str, int],
        max_per_source: int = 0,
    ) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for row in raw_items:
            if len(parsed) >= cap:
                break
            if not isinstance(row, dict):
                continue
            title = _norm_str(row.get("name") or row.get("title"))
            book_url = _norm_str(row.get("bookUrl"))
            if not title or not book_url:
                continue
            source_url = _norm_str(row.get("origin") or row.get("bookSourceUrl") or row.get("sourceUrl"))
            source_name = _norm_str(row.get("originName") or row.get("bookSourceName") or row.get("sourceName"))
            source_group = _norm_str(row.get("bookSourceGroup") or row.get("originGroup"))
            if is_non_novel_source(source_name, source_group):
                continue
            src_key = source_url.rstrip("/").casefold()
            dedup_key = (src_key, book_url.casefold())
            if dedup_key in seen_keys:
                continue
            if max_per_source > 0 and src_key:
                if per_source_counts.get(src_key, 0) >= max_per_source:
                    continue
                per_source_counts[src_key] = per_source_counts.get(src_key, 0) + 1
            seen_keys.add(dedup_key)
            parsed.append(
                {
                    "title": title[:160],
                    "author": clean_author_name(row.get("author")),
                    "book_url": book_url,
                    "source_url": source_url,
                    "source_name": source_name,
                    "intro": _norm_str(row.get("intro"))[:300],
                    "last_chapter": _norm_str(row.get("latestChapterTitle") or row.get("lastChapter"))[:120],
                    "toc_url": _norm_str(row.get("tocUrl")),
                    "engine": "reader",
                }
            )
        return parsed

    async def search_book(
        self,
        keyword: str,
        limit: int = 10,
        *,
        book_source_url: str = "",
        page: int = 1,
        max_batches: int = READER_MULTI_SEARCH_MAX_BATCHES,
        max_elapsed: float = READER_MULTI_SEARCH_MAX_ELAPSED,
    ) -> list[dict[str, Any]]:
        kw = (keyword or "").strip()
        if not kw:
            return []
        cap = max(1, min(100, int(limit or 10)))
        src_url = (book_source_url or "").strip()
        seen_keys: set[tuple[str, str]] = set()
        per_source_counts: dict[str, int] = {}

        if src_url:
            payload = await self._request_json(
                "GET",
                "/reader3/searchBook",
                params={"key": kw, "page": max(1, int(page or 1)), "bookSourceUrl": src_url},
                max_bytes=MAX_READER_LIST_BYTES,
            )
            if not payload or payload.get("isSuccess") is False:
                return []
            data = payload.get("data")
            raw_items = data.get("list") if isinstance(data, dict) else (data if isinstance(data, list) else None)
            if not isinstance(raw_items, list):
                return []
            return self._parse_search_rows(
                raw_items, cap=cap, seen_keys=seen_keys, per_source_counts=per_source_counts, max_per_source=0
            )

        # Multi-source search: widen searchSize and optionally continue with `lastIndex` for 1-2 extra batches
        # within the time budget so scanning does not stop prematurely after the first ~16% of sources.
        results: list[dict[str, Any]] = []
        batch_limit = max(1, min(3, int(max_batches or 1)))
        budget_sec = max(1.0, float(max_elapsed or READER_MULTI_SEARCH_MAX_ELAPSED))
        batch_size = min(60, max(28, cap))
        last_index = -1
        started = time.monotonic()

        for batch_idx in range(batch_limit):
            if len(results) >= cap:
                break
            elapsed = time.monotonic() - started
            if batch_idx > 0:
                remaining = budget_sec - elapsed
                if remaining < 1.0:
                    break
                req_timeout = min(self.timeout, remaining)
            else:
                req_timeout = min(self.timeout, max(10.0, budget_sec))

            payload = await self._request_json(
                "GET",
                "/reader3/searchBookMulti",
                params={"key": kw, "lastIndex": last_index, "searchSize": batch_size},
                timeout=req_timeout,
                max_bytes=MAX_READER_LIST_BYTES,
            )
            if not payload or payload.get("isSuccess") is False:
                break
            data = payload.get("data")
            next_last_index: int | None = None
            if isinstance(data, dict):
                raw_items = data.get("list")
                raw_li = data.get("lastIndex")
                if isinstance(raw_li, int):
                    next_last_index = raw_li
                elif isinstance(raw_li, str) and raw_li.lstrip("-").isdigit():
                    next_last_index = int(raw_li)
            elif isinstance(data, list):
                raw_items = data
            else:
                raw_items = None

            if isinstance(raw_items, list) and raw_items:
                batch_rows = self._parse_search_rows(
                    raw_items,
                    cap=cap - len(results),
                    seen_keys=seen_keys,
                    per_source_counts=per_source_counts,
                    max_per_source=READER_MULTI_MAX_PER_SOURCE,
                )
                results.extend(batch_rows)

            if next_last_index is None or next_last_index < 0 or next_last_index <= last_index:
                break
            last_index = next_last_index

        return results[:cap]

    async def get_chapter_list(
        self,
        book_url: str,
        source_url: str = "",
        *,
        refresh: bool = True,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "url": book_url,
            "refresh": 1 if refresh else 0,
        }
        src_url = (source_url or "").strip()
        if src_url:
            params["bookSourceUrl"] = src_url
        payload = await self._request_json(
            "GET",
            "/reader3/getChapterList",
            params=params,
            timeout=self.toc_timeout,
            max_bytes=MAX_READER_LIST_BYTES,
        )
        if not payload or payload.get("isSuccess") is False:
            return []
        rows = payload.get("data")
        if not isinstance(rows, list):
            return []
        dict_rows = [r for r in rows if isinstance(r, dict)]
        non_volume = [r for r in dict_rows if not r.get("isVolume")]
        chosen = non_volume if non_volume else dict_rows
        chapters: list[dict[str, Any]] = []
        for idx, row in enumerate(chosen, 1):
            raw_idx = row.get("index")
            if isinstance(raw_idx, int):
                reader_idx = raw_idx
            elif isinstance(raw_idx, str) and raw_idx.lstrip("-").isdigit():
                reader_idx = int(raw_idx)
            else:
                reader_idx = idx - 1
            chapters.append(
                {
                    "chapter_idx": idx,
                    "reader_index": reader_idx,
                    "title": (_norm_str(row.get("title")) or f"第{idx}章")[:160],
                    "url": _norm_str(row.get("url")),
                    "is_volume": bool(row.get("isVolume", False)),
                }
            )
        return chapters

    async def get_book_content(self, book_url: str, chapter_index: int, source_url: str = "") -> str:
        payload = await self._request_json(
            "POST",
            "/reader3/getBookContent",
            json_body={
                "url": book_url,
                "index": int(chapter_index),
                "bookSourceUrl": (source_url or "").strip(),
            },
            max_bytes=MAX_READER_CONTENT_BYTES,
        )
        if not payload or payload.get("isSuccess") is False:
            return ""
        data = payload.get("data")
        if isinstance(data, str):
            return _clean_chapter_text(data)
        if isinstance(data, dict):
            return _clean_chapter_text(_norm_str(data.get("content") or data.get("text")))
        return ""

    async def import_sources(self, sources: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(sources, list):
            return {"ok": False, "imported": 0}
        payload = await self._request_json("POST", "/reader3/saveBookSources", json_body=sources)
        if not payload or payload.get("isSuccess") is False:
            return {"ok": False, "imported": 0}
        return {"ok": True, "imported": len(sources)}


# ─────────────────────────── Chinese Wikisource public-domain client ───────────────────────────

WIKISOURCE_HOST = "zh.wikisource.org"
WIKISOURCE_API_URL = f"https://{WIKISOURCE_HOST}/w/api.php"
WIKISOURCE_BASE_URL = f"https://{WIKISOURCE_HOST}"
WIKISOURCE_MAX_BYTES = 1 * 1024 * 1024
WIKISOURCE_TIMEOUT = 10.0
WIKISOURCE_UA = "MediaSurfNovelReader/1.0 (public-domain-readonly)"
_LOOPBACK_PROXY_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_loopback_proxy_url(proxy_url: str) -> str:
    """Allow only clean loopback HTTP/HTTPS proxy URLs (e.g. http://127.0.0.1:7897); pin localhost -> 127.0.0.1."""
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in raw):
        raise UnsafeSourceUrlError("invalid loopback proxy url")
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeSourceUrlError("invalid loopback proxy port") from exc
    if (
        parts.scheme not in {"http", "https"}
        or host not in _LOOPBACK_PROXY_HOSTS
        or port is None
        or not (1 <= port <= 65535)
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise UnsafeSourceUrlError("proxy must be a clean loopback http/https URL")
    pinned_host = "127.0.0.1" if host == "localhost" else (f"[{host}]" if ":" in host else host)
    return f"{parts.scheme}://{pinned_host}:{port}"


def parse_wikisource_page_title(target: str) -> str:
    """Extract a Wikisource page title from a raw title or strictly validated zh.wikisource.org URL."""
    raw = (target or "").strip()
    if not raw:
        raise ValueError("empty wikisource target")
    if "://" in raw or raw.startswith("//"):
        checked = checked_https_url(raw, (WIKISOURCE_HOST,), error_type=UnsafeSourceUrlError)
        parts = urlsplit(checked)
        if (parts.hostname or "").lower() != WIKISOURCE_HOST:
            raise UnsafeSourceUrlError("unsupported wikisource host")
        if parts.path.startswith("/wiki/"):
            page = unquote(parts.path[len("/wiki/") :]).strip().replace("_", " ")
            if page:
                return page
        raise UnsafeSourceUrlError("unsupported wikisource path")
    if any(ch in raw for ch in ("\r", "\n", "\x00")) or len(raw) > 200:
        raise ValueError("invalid wikisource page title")
    return raw.replace("_", " ")


def _extract_wikisource_html_text(html_body: str) -> str:
    if not html_body:
        return ""
    soup = BeautifulSoup(html_body, "lxml")
    for sel in (
        "script",
        "style",
        "noscript",
        "table",
        "sup.reference",
        ".ws-noexport",
        ".mw-editsection",
        ".navbox",
        ".header_notes",
        ".licenseContainer",
        "#headertemplate",
        "#footertemplate",
    ):
        for el in soup.select(sel):
            el.decompose()
    root = soup.select_one(".mw-parser-output") or soup.body or soup
    return _clean_chapter_text(str(root))


class WikisourceClient:
    """Read-only Chinese Wikisource public-domain fetcher strictly backed by PublicResolver or explicit loopback proxy."""

    def __init__(
        self,
        *,
        timeout: float = WIKISOURCE_TIMEOUT,
        max_bytes: int = WIKISOURCE_MAX_BYTES,
        proxy: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        resolver=None,
    ) -> None:
        self.timeout = min(float(timeout or WIKISOURCE_TIMEOUT), WIKISOURCE_TIMEOUT)
        self.max_bytes = min(int(max_bytes or WIKISOURCE_MAX_BYTES), WIKISOURCE_MAX_BYTES)
        self.proxy = validate_loopback_proxy_url(proxy) if proxy else ""
        self._transport = transport
        self._resolver = resolver

    @staticmethod
    def page_url(page_title: str) -> str:
        clean = parse_wikisource_page_title(page_title)
        return f"{WIKISOURCE_BASE_URL}/wiki/{quote(clean, safe='/')}"

    async def _fetch_api_via_loopback_proxy(self, api_url: str, headers: dict[str, str]) -> str:
        """Fetch strictly locked zh.wikisource.org API via an explicitly validated loopback proxy."""
        if self._transport is not None:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=self.timeout,
                trust_env=False,
                transport=self._transport,
            ) as client:
                async with client.stream("GET", api_url, headers=headers) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        raise ValueError("too many redirects or missing Location")
                    if resp.status_code >= 400:
                        raise NetworkSourceError(f"维基文库返回 HTTP {resp.status_code}")
                    cl_header = resp.headers.get("content-length")
                    if cl_header and cl_header.isdigit() and int(cl_header) > self.max_bytes:
                        raise ResponseTooLargeError("response exceeds max_bytes")
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(65536):
                        buf.extend(chunk)
                        if len(buf) > self.max_bytes:
                            raise ResponseTooLargeError("response exceeds max_bytes")
                    return decode_html_bytes(
                        bytes(buf),
                        content_type=resp.headers.get("content-type", ""),
                    )

        client_timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(
            timeout=client_timeout,
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.get(
                api_url,
                headers=headers,
                proxy=self.proxy,
                allow_redirects=False,
            ) as resp:
                if resp.status in {301, 302, 303, 307, 308}:
                    raise ValueError("too many redirects or missing Location")
                if resp.status >= 400:
                    raise NetworkSourceError(f"维基文库返回 HTTP {resp.status}")
                cl_header = resp.headers.get("Content-Length")
                if cl_header and cl_header.isdigit() and int(cl_header) > self.max_bytes:
                    raise ResponseTooLargeError("response exceeds max_bytes")
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > self.max_bytes:
                        raise ResponseTooLargeError("response exceeds max_bytes")
                return decode_html_bytes(
                    bytes(buf),
                    content_type=resp.headers.get("Content-Type", ""),
                )

    async def fetch_page_text(self, target: str) -> dict[str, str] | None:
        """Fetch a public-domain page from zh.wikisource.org via MediaWiki API (no HTTP redirects)."""
        page_title = parse_wikisource_page_title(target)
        query = urlencode(
            {
                "action": "parse",
                "page": page_title,
                "prop": "text|displaytitle",
                "format": "json",
                "formatversion": "2",
                "redirects": "1",
            }
        )
        api_url = checked_https_url(
            f"{WIKISOURCE_API_URL}?{query}",
            (WIKISOURCE_HOST,),
            error_type=UnsafeSourceUrlError,
        )
        parsed_api = urlsplit(api_url)
        if (parsed_api.hostname or "").lower() != WIKISOURCE_HOST or parsed_api.path != "/w/api.php":
            raise UnsafeSourceUrlError("unsupported wikisource host or path")

        req_headers = {"User-Agent": WIKISOURCE_UA, "Accept": "application/json"}
        try:
            if self.proxy:
                raw_text = await self._fetch_api_via_loopback_proxy(api_url, req_headers)
            else:
                raw_text, _ = await safe_fetch_text(
                    api_url,
                    method="GET",
                    headers=req_headers,
                    timeout=self.timeout,
                    max_bytes=self.max_bytes,
                    max_redirects=0,
                    transport=self._transport,
                    resolver=self._resolver,
                )
        except (UnsafeSourceUrlError, ResponseTooLargeError, NetworkSourceError, ValueError):
            raise
        except (aiohttp.ClientError, httpx.HTTPError, TimeoutError, ConnectionError, socket.gaierror) as exc:
            raise NetworkSourceError(f"网络或维基文库暂不可达，已降级（{type(exc).__name__}）") from exc
        try:
            payload = json.loads(raw_text)
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("error"):
            return None

        display_title = page_title
        content = ""
        parse_obj = payload.get("parse")
        if isinstance(parse_obj, dict):
            raw_title = _norm_str(parse_obj.get("displaytitle") or parse_obj.get("title"))
            if raw_title:
                display_title = BeautifulSoup(raw_title, "lxml").get_text("", strip=True)[:160] or page_title
            raw_html = parse_obj.get("text")
            if isinstance(raw_html, dict):
                raw_html = raw_html.get("*")
            if isinstance(raw_html, str) and raw_html.strip():
                content = _extract_wikisource_html_text(raw_html)
        elif isinstance(payload.get("query"), dict):
            pages = payload["query"].get("pages")
            page_list = list(pages.values()) if isinstance(pages, dict) else (pages if isinstance(pages, list) else [])
            for p in page_list:
                if not isinstance(p, dict) or p.get("missing"):
                    continue
                if _norm_str(p.get("title")):
                    display_title = _norm_str(p.get("title"))[:160]
                ext = p.get("extract")
                if isinstance(ext, str) and ext.strip():
                    content = _clean_chapter_text(ext)
                    break

        if not content:
            return None
        return {
            "title": display_title,
            "page_title": page_title,
            "url": self.page_url(page_title),
            "content": content,
        }
