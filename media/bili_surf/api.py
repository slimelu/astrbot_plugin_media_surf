"""Bilibili web transport and the small set of operations used by surf."""

import asyncio
from contextlib import AsyncExitStack
import html
import json
import math
import re
from urllib.parse import urlsplit

import aiohttp

from ..api.client import BilibiliHTTPClient
from ..api.endpoints import search_videos
from ..api.wbi import sign_params
from ..auth.cookies import credential_key, http_cookies
from ..core.constants import DEFAULT_USER_AGENT
from ..core.logging import get_logger
from ..public_http import bounded_chunks
from ..parsing.message_router import _page_query


API = "https://api.bilibili.com"
VC = "https://api.vc.bilibili.com"
_HOSTS = {"api.bilibili.com", "api.vc.bilibili.com", "passport.bilibili.com", "www.bilibili.com", "b23.tv"}
_RESPONSE_LIMIT = 4 * 1024**2
_BVID = re.compile(r"BV[0-9A-Za-z]{10}\Z")
_PUBLIC_SOURCES = {"/x/web-interface/wbi/index/top/feed/rcmd", "/x/web-interface/popular",
                   "/x/space/wbi/arc/search"}
RISK_HTTP_CODES = frozenset((412, 429, 503))
RISK_BUSINESS_CODES = frozenset((-412, -352, -509, -799))
RISK_CODES = RISK_HTTP_CODES | RISK_BUSINESS_CODES
_RCMD_PAGES = 3
_RCMD_PAGE_SIZE = 25
_RCMD_PAGE_DELAY = 0.8
logger = get_logger("MediaSurf/BiliSurf")


def _duration_seconds(value):
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[0-9]+(?::[0-5]?[0-9]){1,2}", value):
            seconds = 0
            for part in value.split(":"):
                try:
                    seconds = 60 * seconds + int(part)
                except ValueError:
                    return None
            return seconds or None
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            return None
        try:
            value = float(value) if "." in value else int(value)
        except ValueError:
            return None
    if type(value) is int and value > 0:
        return value
    if type(value) is float and math.isfinite(value) and value > 0:
        return value
    return None


def _list_count(*values):
    for value in values:
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
            return int(value)
    return None


class APIError(Exception):
    def __init__(self, code, *, http_status=None, business_code=None):
        self.code = code
        self.http_status = http_status
        self.business_code = business_code
        super().__init__(code)


def is_risk_error(error):
    return isinstance(error, APIError) and any(
        value in RISK_CODES for value in (error.code, error.http_status, error.business_code)
    )


class CredentialsChanged(Exception):
    pass


class WriteCancelledBeforeDispatch(asyncio.CancelledError):
    pass


class LoginUnavailable(APIError):
    def __init__(self):
        super().__init__(-101)


class BiliAPI:
    def __init__(self, services, state=None):
        self.services = services
        self.session = None
        self._state = state
        self._expired = state.get("expired_credential", "") if state is not None else ""
        self.guest = getattr(services, "bili_guest", None)
        self._owns_guest = self.guest is None
        if self._owns_guest:
            self.guest = BilibiliHTTPClient()
        self._client = getattr(services, "http_client", None)
        if self._client is not None:
            self._client.on_login_expired = self._reject_login

    def login_expired(self, cookies=None):
        active = self.services.cookies.get() if cookies is None else cookies
        return bool(self._expired) and self._expired == credential_key(active)

    def _reject_login(self, cookies):
        identity = credential_key(cookies)
        if not identity or identity != credential_key(self.services.cookies.get()) or identity == self._expired:
            return
        self._expired = identity
        if self._state is not None:
            self._state.set("expired_credential", identity)
        logger.warning("B站账号登录态失效，已暂停账号写操作 (code=-101)")

    def _check_account(self, identity):
        if identity != credential_key(self.services.cookies.get()):
            raise CredentialsChanged
        if identity == self._expired:
            raise LoginUnavailable()

    async def close(self):
        if self._client is not None and self._client.on_login_expired == self._reject_login:
            self._client.on_login_expired = None
        try:
            if self.session is not None:
                await self.session.close()
                self.session = None
        finally:
            if self._owns_guest:
                await self.guest.close()

    def _session(self):
        if self.session is None:
            self.session = aiohttp.ClientSession(trust_env=False, 
                timeout=aiohttp.ClientTimeout(total=10), cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self.session

    async def request(self, method, url, *, params=None, data=None, cookies=None, as_text=False, pm=False):
        target = urlsplit(url)
        if target.scheme != "https" or target.netloc not in _HOSTS:
            raise ValueError("invalid_bilibili_host")
        active = self.services.cookies.get() if cookies is None else cookies
        identity = credential_key(active)
        if identity:
            self._check_account(identity)
            try:
                active = await self.services.prepare_account_cookies(active)
            except asyncio.CancelledError as error:
                if method == "POST":
                    raise WriteCancelledBeforeDispatch(*error.args) from error
                raise
            self._check_account(identity)
        elif cookies is None:
            active = await self.guest._guest_cookies()
        origin = "https://message.bilibili.com" if pm else "https://www.bilibili.com"
        headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": origin + "/", "Origin": origin}
        if active:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in http_cookies(active).items())
        options = dict(params=params, data=data, headers=headers, allow_redirects=False)
        async with AsyncExitStack() as stack:
            try:
                response = await stack.enter_async_context(self._session().request(method, url, **options))
            except (aiohttp.ClientConnectionError, TimeoutError) as error:
                if (method != "GET" or url != "https://passport.bilibili.com/x/passport-login/web/cookie/info"
                        or isinstance(error, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch))):
                    raise
                from ..daily_brief_web import fallback_proxy

                configured = getattr(getattr(self.services, "config", None), "fallback_proxy", "")
                if not isinstance(configured, str) or not configured.strip():
                    raise
                proxy = fallback_proxy(configured)
                if not proxy or urlsplit(proxy).scheme not in {"http", "https"}:
                    raise
                self._check_account(identity)
                response = await stack.enter_async_context(self._session().request(method, url, proxy=proxy, **options))
            status = response.status
            try:
                # Error responses may carry a login-expired business code too.
                raw = bytearray()
                async for chunk in bounded_chunks(response, _RESPONSE_LIMIT):
                    raw.extend(chunk)
                body = raw.decode("utf8") if as_text and status == 200 else json.loads(raw)
            except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
                raise APIError(status if status != 200 else -1, http_status=status) from None
            envelope = body
            if as_text and isinstance(body, str) and body.lstrip().startswith("{"):
                try:
                    envelope = json.loads(body)
                except (ValueError, RecursionError):
                    pass
            value = envelope.get("code") if isinstance(envelope, dict) else None
            code = value if type(value) is int else None
            if code == -101 and identity:
                self._reject_login(active)
            if status != 200 or (as_text and isinstance(envelope, dict)) or (not as_text and code != 0):
                if code in RISK_BUSINESS_CODES:
                    reason = code
                elif status in RISK_HTTP_CODES:
                    reason = status
                elif code == -101 or (status == 200 and code not in (None, 0)):
                    reason = code
                else:
                    reason = status
                raise APIError(reason if reason != 200 else -1, http_status=status, business_code=code)
            return body, {key: item.value for key, item in response.cookies.items()}

    async def read(self, path, params=None, *, vc=False, pm=False, wbi=False, anonymous=False, cookies=None):
        active = self.services.cookies.get() if cookies is None else cookies
        public = path in _PUBLIC_SOURCES
        if public and (not credential_key(active) or self.login_expired(active)):
            anonymous = True
        outgoing = await self.guest._guest_cookies() if anonymous else cookies
        if wbi:
            client = self.guest if anonymous else self.services.http_client
            signed = await sign_params(params or {}, client=client, retry=False)
        else:
            signed = params
        try:
            body, _ = await self.request("GET", (VC if vc else API) + path, params=signed, pm=pm, cookies=outgoing)
        except APIError as error:
            if public and not anonymous and error.code == -101 and self.login_expired(active):
                return await self.read(path, params, vc=vc, pm=pm, wbi=wbi, anonymous=True)
            raise
        return body.get("data") or {}

    async def write(self, path, data, *, vc=False, pm=False):
        cookies = self.services.cookies.get()
        csrf = cookies.get("bili_jct")
        if not csrf or not cookies.get("SESSDATA"):
            raise LoginUnavailable()
        self._check_account(credential_key(cookies))
        body, _ = await self.request("POST", (VC if vc else API) + path, pm=pm, cookies=cookies,
                                     data={**data, "csrf": csrf, "csrf_token": csrf})
        return body.get("data") or {}

    async def expand_short(self, value):
        source = urlsplit(value)
        if source.scheme != "https" or source.netloc != "b23.tv" or not re.fullmatch(r"/[A-Za-z0-9_-]{1,40}", source.path):
            return ""
        page = _page_query(source)
        async with self._session().get("https://b23.tv" + source.path, allow_redirects=False) as response:
            chosen = response.headers.get("Location", "")
            target = urlsplit(chosen)
            if target.scheme != "https" or target.netloc not in {"www.bilibili.com", "m.bilibili.com"}:
                return ""
            if page and _page_query(target) is None:
                return target._replace(query="&".join(filter(None, (target.query, f"p={page}")))).geturl()
            return chosen

    async def profile(self):
        data = await self.read("/x/web-interface/nav")
        if not data.get("isLogin"):
            return {}
        return {"logged_in": True, "name": str(data.get("uname") or "")[:40]}

    async def search(self, query):
        client = self.guest if self.login_expired() else self.services.http_client
        result = await search_videos(client, query, page_size=15)
        return [{
            "bvid": item.bvid, "title": item.title, "author": item.author if item.author != "None" else "",
            "mid": item.mid, "duration": item.duration,
            "favorite": item.favorites, "danmaku": item.danmaku, "pubdate": item.pubdate,
            "view": item.play, "like": item.like, "tname": getattr(item, "tname", ""),
            "desc": item.description if item.description != "None" else "",
        } for item in (result.results if result else [])]

    async def source(self, name, value=None):
        if name == "rcmd":
            items, seen = [], set()
            for page in range(1, _RCMD_PAGES + 1):
                if page > 1 and _RCMD_PAGE_DELAY > 0:
                    await asyncio.sleep(_RCMD_PAGE_DELAY)
                try:
                    data = await self.read(
                        "/x/web-interface/wbi/index/top/feed/rcmd",
                        {"fresh_type": 3, "ps": _RCMD_PAGE_SIZE, "fresh_idx": page, "fresh_idx_1h": page, "feed_version": "V8"},
                        wbi=True,
                    )
                except APIError as error:
                    if page == 1 or is_risk_error(error):
                        raise
                    break
                except Exception:
                    if page == 1:
                        raise
                    break
                rows = data.get("item") or []
                if not rows:
                    break
                for row in rows:
                    key = (row.get("bvid") or row.get("bv_id") or row.get("id")) if isinstance(row, dict) else None
                    if key and key in seen:
                        continue
                    if key:
                        seen.add(key)
                    items.append(row)
            return items
        if name == "popular":
            data = await self.read("/x/web-interface/popular", {"ps": 20, "pn": 1})
            return data.get("list") or []
        if name == "following":
            data = await self.read("/x/polymer/web-dynamic/v1/feed/all", {"type": "video"})
            rows = data.get("items") or []
            items = []
            for row in rows:
                modules = row.get("modules") if isinstance(row, dict) else None
                if not isinstance(modules, dict):
                    continue
                author = modules.get("module_author") or {}
                major = (modules.get("module_dynamic") or {}).get("major") or {}
                archive = major.get("archive")
                if isinstance(archive, dict) and isinstance(author, dict):
                    items.append({**archive, "mid": archive.get("mid") or author.get("mid"),
                                  "author": archive.get("author") or author.get("name"),
                                  "pubdate": archive.get("pubdate") or author.get("pub_ts")})
            return items
        if name == "favorite":
            data = await self.read("/x/v3/fav/resource/list", {"media_id": value, "pn": 1, "ps": 20})
            return data.get("medias") or []
        if name == "special":
            data = await self.read("/x/space/wbi/arc/search", {"mid": value, "ps": 6, "pn": 1, "order": "pubdate"}, wbi=True)
            return (data.get("list") or {}).get("vlist") or []
        return []

    @staticmethod
    def candidate(row, source=""):
        bvid = str(row.get("bvid") or row.get("bv_id") or "")
        if not _BVID.fullmatch(bvid):
            return None
        owner = row.get("owner") or row.get("upper")
        owner = owner if isinstance(owner, dict) else {}
        stat = row.get("stat")
        stat = stat if isinstance(stat, dict) else {}
        counts = row.get("cnt_info")
        counts = counts if isinstance(counts, dict) else {}
        title = re.sub(r"<[^>]+>", "", html.unescape(str(row.get("title") or "")))[:200]
        author = owner.get("name") or row.get("author")
        mid = str(owner.get("mid") or row.get("mid") or "").strip()
        tname = row.get("tname") or row.get("typename")
        desc = row.get("desc") or row.get("description") or row.get("intro")
        return {
            "bvid": bvid, "title": title,
            "author": author.strip()[:60] if isinstance(author, str) else "",
            "mid": mid if re.fullmatch(r"[1-9][0-9]*", mid) else "",
            "duration": (_duration_seconds(row.get("duration")) or _duration_seconds(row.get("length"))
                         or _duration_seconds(row.get("duration_text"))),
            "source": source or row.get("source") or "",
            "commerce": bool(row.get("goods") or row.get("goods_info") or row.get("ad_info")
                             or row.get("is_ad") in (1, "1") or row.get("commerce") in (1, "1")),
            "pubdate": _list_count(row.get("pubdate"), row.get("pubtime"), row.get("created")),
            "coin": _list_count(stat.get("coin"), row.get("coin"), counts.get("coin")),
            "favorite": _list_count(stat.get("favorite"), row.get("favorite"), row.get("favorites"), counts.get("collect")),
            "danmaku": _list_count(stat.get("danmaku"), row.get("danmaku"), row.get("video_review"), counts.get("danmaku")),
            "reply": _list_count(stat.get("reply"), row.get("reply"), row.get("comment"), counts.get("reply")),
            "view": _list_count(stat.get("view"), stat.get("play"), row.get("view"), row.get("play"), counts.get("play")),
            "like": _list_count(stat.get("like"), row.get("like"), counts.get("like")),
            "tname": tname.strip()[:40] if isinstance(tname, str) else "",
            "desc": " ".join(desc.split())[:60] if isinstance(desc, str) else "",
        }

    async def favorite_folder(self):
        uid = self.services.cookies.get().get("DedeUserID")
        if not uid:
            return ""
        folders = await self.read("/x/v3/fav/folder/created/list-all", {"up_mid": uid, "type": 2})
        return str(next((row.get("id") for row in folders.get("list") or [] if row.get("id")), "") or "")

    async def comment(self, oid, text, *, root="", parent=""):
        data = {"oid": oid, "type": 1, "message": text, "plat": 1}
        if root and parent:
            data.update(root=root, parent=parent)
        result = await self.write("/x/v2/reply/add", data)
        return {"rpid": str(result.get("rpid") or (result.get("reply") or {}).get("rpid") or ""),
                "text": text, "aid": str(oid)}

    async def verify(self, oid, rpid, root=""):
        params = {"oid": oid, "type": 1, "mode": 2, "seek_rpid": rpid,
                  "pagination_str": json.dumps({"offset": ""}, separators=(",", ":"))}
        credentials = self.services.cookies.get()

        def contains(rows):
            return any(str(row.get("rpid_str") or row.get("rpid")) == rpid
                       or contains(row.get("replies") or []) for row in rows if isinstance(row, dict))

        async def view(anonymous):
            if not anonymous and not credentials.get("SESSDATA"):
                return None
            try:
                if root:
                    for page in range(1, 6):
                        data = await self.read("/x/v2/reply/reply", {
                            "oid": oid, "type": 1, "root": root, "ps": 20, "pn": page,
                        }, anonymous=anonymous, cookies=credentials)
                        if not isinstance(data, dict) or "replies" not in data:
                            return None
                        replies = data["replies"] or []
                        if contains(replies):
                            return True
                        total = (data.get("page") or {}).get("count")
                        if (isinstance(total, int) and page * 20 >= total) or len(replies) < 20:
                            return False
                    return None
                data = await self.read("/x/v2/reply/wbi/main", params, wbi=True, anonymous=anonymous, cookies=credentials)
                if not isinstance(data, dict) or "replies" not in data:
                    return None
                if contains(data["replies"] or []):
                    return True
                return False if (data.get("cursor") or {}).get("is_end") is True else None
            except APIError as error:
                if is_risk_error(error):
                    raise
                return None
            except (aiohttp.ClientError, TimeoutError, TypeError, ValueError):
                return None

        # A risk response stops both probes before the scheduler starts cooldown.
        try:
            async with asyncio.TaskGroup() as group:
                anonymous = group.create_task(view(True))
                account = group.create_task(view(False))
        except ExceptionGroup as errors:
            risk = next((error for error in errors.exceptions if isinstance(error, APIError)), None)
            raise risk or errors.exceptions[0] from None
        anonymous, account = anonymous.result(), account.result()
        if anonymous:
            return "visible"
        if anonymous is False and account is True:
            return "account_only"
        if anonymous is False and account is False:
            return "not_found"
        return "unverified"
