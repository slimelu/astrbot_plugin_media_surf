"""Acquire exact Xiaohongshu notes and keep browser credentials local."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import html
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import aiohttp

from .xhs_comments import CommentReader, comments, count, interactions
from .video_evidence import MAX_SPARSE_SECONDS
from .core.logging import get_logger
from .core.owner import is_owner_private
from .media_io import VisualReadError, download_image
from .weibo import media_url
from .public_http import PublicResolver, anonymous_session, as_dict, as_list, bounded_chunks, public_target

_HOSTS = {"www.xiaohongshu.com", "xiaohongshu.com"}
_SHORT_HOSTS = {"xhslink.com", "www.xhslink.com", "xhslink.cn", "www.xhslink.cn"}
_NOTE_PATH = re.compile(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?")
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"
_MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
_HEADERS = {"User-Agent": _UA, "Referer": "https://www.xiaohongshu.com/"}
_IMAGE_LIMIT = 6
_IMAGE_BYTES = 12 * 1024 * 1024
_STATE_TOKEN = re.compile(
    r'''"(?:[^"\\]++|\\.)*+"|'(?:[^'\\]++|\\.)*+'|,(?=\s*[\]}])'''
    r'|(?<=[{,])\s*(?P<key>[A-Za-z_$][\w$]*)\s*(?=:)'
    r'|(?<![\w$])(?:new\s+(?P<kind>Map|Set)\s*\('
    r'|(?:undefined|void\s+0|[+-]?(?:NaN|Infinity))(?![\w$]))|[);]'
)


def _decode_initial_state(source):
    """Accept JSON and the site's data-only constructors. Never evaluate page code."""
    pieces, stack = [], []
    start = 0
    for match in _STATE_TOKEN.finditer(source):
        token = match[0]
        if token.startswith('"'):
            continue  # Skip complete strings, including escapes and literal JS examples.
        pieces.append(source[start:match.start()])
        start = match.end()
        if token == ";":
            break  # Ignore any subsequent script statements.
        if token.startswith("'"):
            # Preserve JS escapes while quoting literal double quotes for JSON.
            escaped = re.sub(r'\\.|"', lambda m: {r"\'": "'", '"': r'\"'}.get(m[0], m[0]), token[1:-1])
            pieces.append('"' + escaped + '"')
        elif token == ",":
            continue  # Trailing comma before a closing bracket.
        elif match["key"]:
            pieces.append(json.dumps(match["key"]))
        elif match["kind"]:
            if len(stack) >= 32:
                raise ValueError("state_depth")
            stack.append((match["kind"], pieces))
            pieces = []
        elif token == ")":
            if not stack:
                raise ValueError("state_constructor")
            kind, parent = stack.pop()
            body = "".join(pieces).strip() or "[]"
            items = json.loads(body)
            if not isinstance(items, list):
                raise ValueError("state_collection")
            if kind == "Map":
                if any(not isinstance(pair, list) or len(pair) != 2 for pair in items):
                    raise ValueError("state_map")
                # Non-string object keys have no JSON equivalent. Keep such auxiliary maps as pairs.
                if all(isinstance(key, str) for key, _ in items):
                    body = json.dumps(dict(items), ensure_ascii=False, separators=(",", ":"))
            parent.append(body)
            pieces = parent
        else:
            pieces.append("null")
    else:
        pieces.append(source[start:])
    if stack:
        raise ValueError("state_constructor")
    return json.loads("".join(pieces))


def video_allowed(note: dict, umo: str, config=None) -> bool:
    """Keep authenticated media confined to a configured owner private session."""
    if note.get("used_login"):
        return note["used_login"] is True and is_owner_private(umo, config)
    return note.get("public_video") is True


def _note_text(value):
    return re.sub(r"[\ud800-\udfff]", "\ufffd", value).strip() if isinstance(value, str) else ""


def _image_url(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        parsed = urlsplit("https:" + value if value.startswith("//") else value)
        if (
            parsed.scheme not in {"http", "https"}
            or not (parsed.hostname or "").endswith(".xhscdn.com")
            or parsed.port not in {None, 80 if parsed.scheme == "http" else 443}
            or parsed.username is not None
            or parsed.password is not None
        ):
            return ""
        return urlunsplit(("https", parsed.hostname, parsed.path, parsed.query, ""))
    except ValueError:
        return ""


def _gallery(note: dict) -> list[str]:
    rows = note.get("imageList")
    if not isinstance(rows, list):
        return []
    images = []
    for row in rows:
        if not isinstance(row, dict):
            images.append("")
            continue
        info = row.get("infoList")
        options = [row.get("urlDefault"), row.get("urlPre"), row.get("url")]
        if isinstance(info, list):
            options.extend(item.get("url") for item in info if isinstance(item, dict))
        url = next(filter(None, map(_image_url, options)), "")
        images.append(url)
    return images


async def _download_image(session: aiohttp.ClientSession, url: str) -> str:
    return await download_image(session, url, _IMAGE_BYTES)


async def download_images(urls: list[str], referer: str = "", domains: tuple[str, ...] = (), *, ordered=False) -> list[str]:
    """Return bounded assets in memory for current request parts."""
    safe_urls = [media_url(value, domains) if domains else _image_url(value)
                 for value in urls[:_IMAGE_LIMIT]]
    unique = dict.fromkeys(filter(None, safe_urls))
    if not unique:
        return safe_urls if ordered else []
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=PublicResolver(VisualReadError)),
        timeout=aiohttp.ClientTimeout(total=10),
        headers={**_HEADERS, **({"Referer": referer} if referer else {})},
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
    ) as session:
        data = await asyncio.gather(*(_download_image(session, url) for url in unique))
    by_url = dict(zip(unique, data, strict=True))
    images = [by_url.get(url, "") for url in safe_urls]
    return images if ordered else [image for image in images if image]


class XhsSourceError(RuntimeError):
    """Expose stable codes without signed URLs or credential-bearing errors."""


logger = get_logger("MediaSurf/XHS")
_REASONS = {
    "unsupported_note_url", "unsupported_note_path", "short_link_unresolved",
    "too_many_note_redirects", "cookie_destination_rejected", "note_page_too_large",
    "note_request_failed", "note_identity_mismatch", "note_not_public", "empty_note_content",
    "http_error", "redirect_login", "captcha_or_risk", "missing_state", "invalid_state",
    "note_not_found", "timeout", "read_failed",
}


def log_xhs_failure(url, exc, *, authenticated=False, status=None, found=False, reason="read_failed"):
    if getattr(exc, "_xhs_logged", False):
        return
    try:
        signed = bool(parse_qs(urlsplit(url).query).get("xsec_token"))
    except (ValueError, TypeError, AttributeError):
        signed = False
    if reason == "read_failed" and isinstance(exc, XhsSourceError) and str(exc) in _REASONS:
        reason = str(exc)
    elif isinstance(exc, TimeoutError):
        reason = "timeout"
    logger.warning(
        "XHS has_xsec_token=%s auth_mode=%s http_status=%s state_found=%s reason=%s",
        signed, "logged_in" if authenticated else "anonymous",
        status if type(status) is int and 100 <= status <= 599 else "unknown",
        bool(found), reason if reason in _REASONS else "read_failed",
    )
    exc._xhs_logged = True


def _visible_gate(body):
    visible = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)\s*>", "", body, flags=re.S | re.I)
    if re.search(r"安全验证|访问频繁|滑块验证|请完成验证|拖动滑块|(?:id|class|src)=['\"][^'\"]*(?:captcha|verify-container)", visible, re.I):
        return "captcha_blocked"
    if re.search(r"请先登录|扫码登录|登录后继续|登录后查看|(?:id|class)=['\"]login-(?:container|modal)", visible, re.I):
        return "login_required"
    return ""


_STATE_SCRIPT = re.compile(
    r"window\.(?:__INITIAL_STATE__|__SETUP_SERVER_STATE__)\s*=\s*(\{.*?)</script\s*>",
    re.S,
)


def _has_note_content(note):
    return bool(_note_text(note.get("title")) or _note_text(note.get("desc")) or any(_gallery(note)))


def _extract_note_row(state, note_id):
    if not isinstance(state, dict):
        return None, None, False
    row = as_dict(as_dict(state.get("note")).get("noteDetailMap")).get(note_id)
    if isinstance(row, dict) and isinstance(row.get("note"), dict):
        return row["note"], row.get("comments"), False
    for container in (
        as_dict(as_dict(state.get("noteData")).get("data")),
        as_dict(state.get("LAUNCHER_SSR_STORE_PAGE_DATA")),
    ):
        cand = container.get("noteData")
        if isinstance(cand, dict) and cand:
            thread = as_dict(container.get("commentData")).get("comments")
            return cand, thread, True
    return None, None, False


def _page_reason(status, headers, body):
    location = headers.get("Location") or headers.get("location") or ""
    path = location.split("?")[0].lower()
    if status in (406, 429) or any(k in path for k in ("captcha", "verify", "risk")):
        return "captcha_or_risk"
    if 300 <= status < 400 and "login" in path:
        return "redirect_login"
    if status != 200:
        return "http_error"
    if any(k in body.lower() for k in ("captcha", "安全验证", "访问频繁", "滑块验证")):
        return "captcha_or_risk"
    return "missing_state"


def _protect(data: bytes) -> bytes:
    """Encrypt a local login backup for the current Windows account."""
    if sys.platform != "win32":
        raise OSError("credential_vault_requires_windows")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    target = Blob()
    if not ctypes.WinDLL("crypt32").CryptProtectData(
        ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)
    ):
        raise OSError("credential_protection_failed")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(target.data)


def _unprotect(data: bytes) -> bytes:
    """Decrypt this account's Xiaohongshu-only login backup."""
    if sys.platform != "win32":
        raise OSError("credential_vault_requires_windows")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    target = Blob()
    if not ctypes.WinDLL("crypt32").CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)
    ):
        raise OSError("credential_decryption_failed")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(target.data)


class XhsSource:
    """Use a signed public share first and the user's local login if needed."""

    def __init__(self, data_dir: str | Path, get_config=lambda: None) -> None:
        """Load a bounded encrypted cookie vault without opening a browser."""
        self.get_config = get_config
        self.comments = CommentReader()
        self.cookie_path = Path(data_dir) / "xhs_login.dpapi"
        self._cookies: list[dict] = []
        self._qr_saved = False
        if sys.platform != "win32":
            return
        try:
            if self.cookie_path.is_file() and self.cookie_path.stat().st_size <= 128_000:
                rows = json.loads(_unprotect(self.cookie_path.read_bytes()))
                if isinstance(rows, dict) and rows.get("source") == "qr":
                    self._qr_saved = True
                    rows = rows.get("cookies")
                if isinstance(rows, list):
                    self._cookies = rows[:100]
        except (OSError, ValueError, TypeError):
            pass

    async def refresh_cookies(self) -> int:
        """Read only Xiaohongshu cookies from the already-running bot browser."""
        if self._qr_saved and self.logged_in():
            return len(self._cookies)
        module = sys.modules.get("browser_agent_tools")
        manager = getattr(module, "_browser", None)
        context = getattr(manager, "_context", None)
        if context is not None:
            try:
                rows = await context.cookies(["https://www.xiaohongshu.com/"])
            except Exception:  # Browser shutdown may race an extraction.
                rows = None
            if isinstance(rows, list):
                # A separate browser logging out must not erase a WebUI login.
                if not (self._qr_saved and self.logged_in()):
                    self.save_cookies(rows)
        return len(self._cookies)

    @staticmethod
    def _validated(rows):
        retained = []
        for row in rows[:100]:
            if not isinstance(row, dict):
                continue
            domain = str(row.get("domain") or "").lower()
            name, value = row.get("name"), row.get("value")
            try:
                expiry = float(row.get("expires", -1))
            except (TypeError, ValueError):
                continue
            if (
                domain.lstrip(".") not in _HOSTS
                or not isinstance(name, str)
                or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or not isinstance(value, str)
                or not value
                or len(value) > 12000
                or any(c in value for c in "\r\n;")
                or not math.isfinite(expiry)
                or (expiry > 0 and expiry <= time.time())
            ):
                continue
            retained.append(
                {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": str(row.get("path") or "/"),
                    "expires": expiry,
                }
            )
        return retained

    def _auth_credentials(self, rows=None):
        header = self._cookie_header("https://www.xiaohongshu.com/explore", rows=rows)
        pairs = []
        for part in header.split("; "):
            name, sep, value = part.partition("=")
            if sep and value and name in ("web_session", "a1"):
                pairs.append((name, value))
        return tuple(pairs)

    def logged_in(self, rows=None):
        header = self._cookie_header("https://www.xiaohongshu.com/explore", rows=rows)
        names = {part.partition("=")[0] for part in header.split("; ") if part.partition("=")[2]}
        return {"web_session", "a1"} <= names

    def save_cookies(self, rows, *, qr=False):
        retained = self._validated(rows)
        if qr:
            if not self.logged_in(retained):
                raise ValueError("invalid login")
        elif not any(row["name"] == "web_session" for row in retained):
            retained = []  # Explicit logout in the original browser.
        if sys.platform == "win32":
            data = {"source": "qr", "cookies": retained} if qr else retained
            payload = _protect(json.dumps(data).encode("utf-8"))
            if len(payload) > 128_000:
                raise ValueError("credential vault too large")
            self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.cookie_path.with_suffix(".tmp")
            temporary.write_bytes(payload)
            os.replace(temporary, self.cookie_path)
        old_cookies = self._cookies
        auth_changed = self._auth_credentials(retained) != self._auth_credentials(old_cookies)
        self._cookies, self._qr_saved = retained, qr
        if old_cookies != retained or qr:
            self.comments.cache.clear()
        captcha_active = (
            self.comments.cooldown[1] == "captcha_blocked"
            and self.comments.cooldown[0] > time.monotonic()
        )
        if qr or (self.logged_in(retained) and auth_changed and not captcha_active):
            self.comments.clear_cooldown()

    def _cookie_header(self, url: str, *, rows=None) -> str:
        """Build credentials only for the exact HTTPS Xiaohongshu destination."""
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname not in _HOSTS
                or parsed.port not in {None, 443}
                or parsed.username
                or parsed.password
            ):
                return ""
        except ValueError:
            return ""
        values = []
        for row in self._cookies if rows is None else rows:
            try:
                domain = str(row["domain"]).lower()
                matches = parsed.hostname == domain or (
                    domain.startswith(".")
                    and (parsed.hostname == domain[1:] or parsed.hostname.endswith(domain))
                )
                expiry = float(row.get("expires", -1))
                name, value = str(row["name"]), str(row["value"])
                path = str(row.get("path") or "/")
                if (
                    not matches
                    or domain.lstrip(".") not in _HOSTS
                    or not parsed.path.startswith(path)
                    or not math.isfinite(expiry)
                    or (expiry > 0 and expiry <= time.time())
                    or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                    or any(c in value for c in "\r\n;")
                    or len(value) > 12000
                ):
                    continue
                values.append(f"{name}={value}")
            except (KeyError, TypeError, ValueError):
                continue
        return "; ".join(values)

    async def _fetch(self, url: str, *, cookie: str = "", mobile=False) -> tuple[int, dict, str]:
        """Fetch a bounded page without automatic redirects or proxy credentials."""
        headers = dict(_HEADERS)
        if mobile:
            headers["User-Agent"] = _MOBILE_UA
        elif cookie:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname not in _HOSTS or parsed.port not in {None, 443}:
                raise XhsSourceError("cookie_destination_rejected")
            headers["Cookie"] = cookie
        try:
            async with anonymous_session().get(public_target(url), headers=headers, allow_redirects=False,
                                               timeout=aiohttp.ClientTimeout(total=15)) as response:
                body = bytearray()
                if response.status in (200, 403):
                    async for chunk in bounded_chunks(response, 2_000_000, error_type=XhsSourceError,
                                                      error_message="note_page_too_large"):
                        body.extend(chunk)
                return response.status, dict(response.headers), body.decode("utf-8", "replace")
        except XhsSourceError:
            raise
        except Exception:
            raise XhsSourceError("note_request_failed") from None

    async def mobile_comments(self, url):
        """Read only the public H5 snapshot of the same note, without cookies or redirects."""
        parsed = urlsplit(url)
        match = _NOTE_PATH.fullmatch(parsed.path)
        if not match or parsed.hostname not in _HOSTS or parsed.scheme != "https":
            return "no_link", []
        note_id = match[1].lower()
        query = "&".join(part for part in parsed.query.split("&")
                         if part.partition("=")[0] in {"xsec_token", "xsec_source"})
        target = urlunsplit(("https", "www.xiaohongshu.com", "/discovery/item/" + note_id, query, ""))
        status, headers, body = await self._fetch(target, mobile=True)
        gate = _visible_gate(body)
        reason = _page_reason(status, headers, "")  # Script bundles can mention captcha even on an open page.
        if gate == "captcha_blocked" or reason == "captcha_or_risk":
            return "captcha_blocked", []
        if gate or status == 401 or reason == "redirect_login":
            return "login_required", []
        if status != 200:
            return ("not_found" if status in (404, 410) else "unavailable"), []
        for name in ("__INITIAL_STATE__", "__SETUP_SERVER_STATE__"):
            match = re.search(r"window\." + name + r"\s*=\s*(\{.*?)</script\s*>", body, re.S)
            if not match:
                continue
            try:
                state = as_dict(_decode_initial_state(match[1]))
            except (ValueError, TypeError, RecursionError):
                continue
            data = as_dict(as_dict(state.get("noteData")).get("data") if name == "__INITIAL_STATE__"
                           else state.get("LAUNCHER_SSR_STORE_PAGE_DATA"))
            if "commentData" not in data:
                continue
            note = as_dict(data.get("noteData"))
            if note.get("noteId") != note_id:
                return "not_found", []
            thread = as_dict(data["commentData"])
            rows = comments(thread.get("comments"), as_dict(note.get("user")).get("userId"), mobile_note=note_id)
            if rows:
                return "preview", rows[:5]
            if thread.get("comments") == [] and count(thread.get("commentCount")) == "0":
                return "empty", []
            break
        return "unavailable", []

    async def read(self, url: str, *, umo: str = "", allow_auth: bool | None = None) -> dict:
        """Read one exact note; descriptions never count as a video transcript."""
        diag = {}
        owner_private = is_owner_private(umo, self.get_config())
        can_auth = owner_private if allow_auth is None else (bool(allow_auth) and owner_private)
        try:
            return await self._read(html.unescape(str(url).strip()), umo, diag, allow_auth=can_auth)
        except Exception as exc:
            log_xhs_failure(diag.pop("url", url), exc, **diag)
            raise

    async def _read(self, current, umo, diag, *, allow_auth: bool = False):
        diag["url"] = current
        for _ in range(4):
            try:
                parsed = urlsplit(current)
                if (
                    parsed.scheme == "http"
                    and parsed.hostname in _SHORT_HOSTS
                    and parsed.port in {None, 80}
                    and not parsed.username
                    and not parsed.password
                ):
                    current = urlunsplit(("https", parsed.hostname, parsed.path, parsed.query, ""))
                    parsed = urlsplit(current)
                if (
                    parsed.scheme != "https"
                    or parsed.hostname not in _HOSTS | _SHORT_HOSTS
                    or parsed.port not in {None, 443}
                    or parsed.username
                    or parsed.password
                ):
                    raise XhsSourceError("unsupported_note_url")
            except ValueError:
                raise XhsSourceError("unsupported_note_url") from None
            if parsed.hostname in _SHORT_HOSTS:
                diag.update(status=None, reason="read_failed")
                req_epoch = self.comments.epoch
                status, headers, _body = await self._fetch(current)
                diag["status"] = status
                location = headers.get("Location") or headers.get("location")
                reason = _page_reason(status, headers, _body)
                if reason in {"redirect_login", "captcha_or_risk"}:
                    if reason == "captcha_or_risk":
                        self.comments.block("captcha_blocked", epoch=req_epoch)
                    raise XhsSourceError(reason)
                if status not in {301, 302, 303, 307, 308} or not location:
                    if status >= 400 or reason == "captcha_or_risk":
                        diag["reason"] = reason
                    raise XhsSourceError("short_link_unresolved")
                current = urljoin(current, location)
                diag["url"] = current
                continue
            match = _NOTE_PATH.fullmatch(parsed.path)
            if not match:
                raise XhsSourceError("unsupported_note_path")
            note_id = match[1].lower()
            break
        else:
            raise XhsSourceError("too_many_note_redirects")
        note = None
        thread = None
        is_mobile = False
        chosen_state = None
        gate = ""
        req_epoch = self.comments.epoch
        used_login = False
        saw_empty_note = False
        saw_identity_mismatch = False
        for authenticated in ((False, True) if allow_auth else (False,)):
            cookie = ""
            if authenticated:
                await self.refresh_cookies()
                cookie = self._cookie_header(current)
                if not cookie:
                    break
            diag.update(authenticated=bool(cookie), status=None, found=False, reason="read_failed")
            req_epoch = self.comments.epoch
            status, headers, body = await self._fetch(current, cookie=cookie)
            diag["status"] = status
            gate = _visible_gate(body)
            if gate:
                if gate == "captcha_blocked" or authenticated:
                    self.comments.block(gate, epoch=req_epoch)
                diag["reason"] = "redirect_login" if gate == "login_required" else "captcha_or_risk"
                if status != 200:
                    if gate == "captcha_blocked" or authenticated:
                        break
                    continue
            if status != 200:
                reason = diag["reason"] = _page_reason(status, headers, body)
                if reason == "captcha_or_risk":
                    self.comments.block("captcha_blocked", epoch=req_epoch)
                    break
                if status in (404, 410):
                    break
                if reason == "redirect_login" or status == 401:
                    if authenticated:
                        self.comments.block("login_required", epoch=req_epoch)
                        break
                    continue
                continue
            state_matches = list(_STATE_SCRIPT.finditer(body))
            if not state_matches:
                if gate:
                    if gate == "captcha_blocked" or authenticated:
                        break
                    continue
                diag["reason"] = _page_reason(status, headers, body)
                if diag["reason"] == "captcha_or_risk":
                    self.comments.block("captcha_blocked", epoch=req_epoch)
                    break
                continue
            found_valid = False
            saw_invalid = False
            round_empty = False
            round_mismatch = False
            for state_match in state_matches:
                try:
                    state = _decode_initial_state(state_match[1])
                except (ValueError, TypeError, AttributeError, RecursionError):
                    saw_invalid = True
                    continue
                diag["found"] = True
                candidate, candidate_thread, candidate_mobile = _extract_note_row(state, note_id)
                if not isinstance(candidate, dict):
                    continue
                cand_id = str(candidate.get("noteId") or "").lower()
                if cand_id and cand_id != note_id:
                    round_mismatch = True
                    continue
                if not _has_note_content(candidate):
                    round_empty = True
                    continue
                if cand_id != note_id:
                    round_mismatch = True
                    continue
                note = candidate
                thread = candidate_thread
                is_mobile = candidate_mobile
                chosen_state = state
                used_login = authenticated
                found_valid = True
                break
            if found_valid:
                diag["reason"] = "read_failed"
                break
            if round_empty:
                saw_empty_note = True
            if round_mismatch:
                saw_identity_mismatch = True
            if gate:
                if gate == "captcha_blocked" or authenticated:
                    break
                continue
            if not diag["found"] and saw_invalid:
                diag["reason"] = "invalid_state"
            elif round_mismatch:
                diag["reason"] = "note_identity_mismatch"
            elif round_empty:
                diag["reason"] = "empty_note_content"
            else:
                diag["reason"] = "note_not_found"
        if note is None:
            if saw_identity_mismatch and not gate:
                raise XhsSourceError("note_identity_mismatch")
            if saw_empty_note and not gate:
                raise XhsSourceError("empty_note_content")
            raise XhsSourceError("note_login_or_access_required")
        if any(
            note.get(key) for key in ("private", "isPrivate", "is_private", "deleted", "isDeleted")
        ) or str(note.get("privacy") or "").lower() in {"private", "friends", "self"}:
            raise XhsSourceError("note_not_public")
        title, body = _note_text(note.get("title")), _note_text(note.get("desc"))
        images = _gallery(note)
        if not title and not body and not any(images):
            raise XhsSourceError("empty_note_content")
        user = note.get("user")
        if not isinstance(user, dict):
            user = {}
        author = _note_text(user.get("nickname") or user.get("nickName") or user.get("name"))[:120]
        if not gate and used_login and as_dict((chosen_state or {}).get("user")).get("loggedIn") is False:
            gate = "login_required"
            self.comments.block(gate, epoch=req_epoch)
        initial = comments(
            thread.get("list") if isinstance(thread, dict) else thread,
            user.get("userId"),
            mobile_note=note_id if is_mobile else "",
        )
        result = {
            "platform": "xiaohongshu",
            "interactions": interactions(note),
            "comments": initial,
            "_comment_url": current,
            "_comment_gate": gate,
            "note_id": note_id,
            "url": f"https://www.xiaohongshu.com/explore/{note_id}",
            "title": title[:300],
            "note_body": body[:20000],
            "author": author,
            "note_type": str(note.get("type") or ""),
            "duration": 0.0,
            "media_url": "",
            "media_size": 0,
            "images": images[:_IMAGE_LIMIT],
            "gallery_urls": images,
            "used_login": used_login,
            "authenticated": used_login,
            "public_video": not used_login,
        }
        media = {}
        if result["note_type"] == "video" and video_allowed(result, umo, self.get_config()):
            media = as_dict(as_dict(note.get("video")).get("media"))
        streams = as_dict(media.get("stream"))
        tracks = []
        for track in as_list(streams.get("h264")) + as_list(streams.get("h265")):
            if not isinstance(track, dict):
                continue
            try:
                duration = float(track.get("duration") or track.get("videoDuration") or 0) / 1000
                size = int(track.get("size") or 0)
                location = urlsplit(str(track.get("masterUrl") or ""))
                if (
                    location.scheme not in {"https", "http"}
                    or not (location.hostname or "").endswith(".xhscdn.com")
                    or location.port not in {None, 443, 80}
                    or location.username
                    or location.password
                    or not math.isfinite(duration)
                    or not 0 < duration <= MAX_SPARSE_SECONDS
                    or not 0 < size <= 80 * 1024 * 1024
                    or str(track.get("format") or "mp4") != "mp4"
                ):
                    continue
                height = int(track.get("height") or track.get("videoHeight") or 0)
                tracks.append(
                    (
                        -height if 0 < height <= 720 else height,
                        size,
                        duration,
                        urlunsplit(
                            (
                                "https",
                                location.hostname,
                                location.path,
                                location.query,
                                "",
                            )
                        ),
                    )
                )
            except (ValueError, TypeError, OverflowError):
                continue
        if result["note_type"] == "video" and tracks:
            _, size, duration, location = min(tracks)
            result.update(media_size=size, duration=duration, media_url=location)
        revision = json.dumps(
            [
                note_id,
                note.get("lastUpdateTime"),
                title,
                body,
                author,
                [urlsplit(image).path for image in images],
                media.get("videoId"),
                urlsplit(result["media_url"]).path,
                result["duration"],
                result["media_size"],
            ],
            ensure_ascii=False,
        )
        result["source_key"] = f"xiaohongshu:{note_id}:" + hashlib.sha256(revision.encode()).hexdigest()[:16]
        return result
