"""Shared Bilibili session with bounded JSON reads and guest fallback."""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

import aiohttp

from ..auth.cookies import device_cookies, http_cookies
from ..core.constants import (
    API_BASE,
    ENDPOINT_NAV,
    ENDPOINT_SEARCH_TYPE,
    ENDPOINT_SEARCH_TYPE_WBI,
    DEFAULT_REFERER,
    DEFAULT_USER_AGENT,
    HTTP_BACKOFF_BASE,
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
)
from ..core.exceptions import BilibiliAPIError, NetworkError, RiskControlError
from ..core.logging import get_logger
from ..public_http import as_dict, follow_public_redirect, read_json

logger = get_logger("MediaSurf/HTTP")
_SPI = f"{API_BASE}/x/frontend/finger/spi"
_PUBLIC_RETRY = {
    f"{API_BASE}/x/web-interface/view",
    ENDPOINT_NAV,
    ENDPOINT_SEARCH_TYPE,
    ENDPOINT_SEARCH_TYPE_WBI,
    f"{API_BASE}/x/v2/reply/wbi/main",
    f"{API_BASE}/x/player/playurl",
    f"{API_BASE}/x/player/wbi/playurl",
}
_EXPIRED_CODES = {-101, -111, -352, -403, -412, 403, 412}


def _build_cookie_header(cookies: Mapping[str, str] | None) -> dict[str, str]:
    parts = [f"{key}={value}" for key, value in http_cookies(cookies or {}).items()]
    return {"Cookie": "; ".join(parts)} if parts else {}


class _Device:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pair: dict[str, str] = {}
        self._fallback = f"{uuid.uuid4()}infoc"
        self._retry_at = 0.0

    def with_fallback(self, cookies: Mapping[str, str]) -> dict[str, str]:
        return {**cookies, "buvid3": device_cookies(cookies).get("buvid3", self._fallback)}

    async def official(self, cookies: Mapping[str, str], fetch) -> dict[str, str]:
        known = device_cookies(cookies)
        if len(known) == 2:
            return known
        async with self._lock:
            if not self._pair and time.monotonic() >= self._retry_at:
                self._retry_at = time.monotonic() + 60
                try:
                    async with asyncio.timeout(1.2):
                        payload = await fetch()
                    data = as_dict(payload.get("data"))
                    pair = device_cookies({"buvid3": data.get("b_3"), "buvid4": data.get("b_4")})
                    if payload.get("code") == 0 and len(pair) == 2:
                        self._pair = pair
                except (NetworkError, aiohttp.ClientError, TimeoutError, ValueError):
                    pass
            return dict(self._pair)


def _base_headers(cookies: Mapping[str, str] | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": DEFAULT_REFERER,
    }
    headers.update(_build_cookie_header(cookies))
    return headers


class BilibiliHTTPClient:
    def __init__(
        self,
        cookies: Mapping[str, str] | None = None,
        *,
        prepare_account: Callable[[], Awaitable[Mapping[str, str]]] | None = None,
        guest: BilibiliHTTPClient | None = None,
    ) -> None:
        self._cookies: dict[str, str] = dict(cookies) if cookies else {}
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._prepare_account = prepare_account
        self.on_login_expired: Callable[[Mapping[str, str]], None] | None = None
        self._account_device = _Device()
        self._guest_device = _Device()
        self._guest_client = guest
        self._guest_seed = device_cookies(self._cookies) if not self._cookies.get("SESSDATA") else {}

    async def _ensure_session(self) -> aiohttp.ClientSession:
        async with self._lock:
            if self._closed:
                raise NetworkError("Bilibili HTTP client is closed")
            if self._session is None or self._session.closed:
                timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
                connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300)
                self._session = aiohttp.ClientSession(
                    timeout=timeout, connector=connector, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                )
            return self._session

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            if self._session and not self._session.closed:
                await self._session.close()
            self._session = None

    def update_cookies(self, cookies: Mapping[str, str] | None) -> None:
        self._cookies = dict(cookies) if cookies else {}

    @property
    def cookies(self) -> Mapping[str, str]:
        return self._cookies

    async def _fetch_device(self) -> dict[str, object]:
        return await self._do_request("GET", _SPI, params=None, json_body=None, headers=_base_headers())

    async def official_device(self, cookies: Mapping[str, str]) -> dict[str, str]:
        return await self._account_device.official(cookies, self._fetch_device)

    def with_account_fallback(self, cookies: Mapping[str, str]) -> dict[str, str]:
        return self._account_device.with_fallback(cookies)

    async def _guest_cookies(self) -> Mapping[str, str]:
        if self._guest_client is not None:
            return await self._guest_client._guest_cookies()
        pair = await self._guest_device.official(self._guest_seed, self._fetch_device)
        return pair or self._guest_device.with_fallback(self._guest_seed)

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, object] | None = None,
        json_body: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        expect_code_zero: bool = True,
        retry: bool = True,
    ) -> dict[str, object]:
        if self._closed:
            raise NetworkError("Bilibili HTTP client is closed")
        cookies = self._cookies if url.startswith(API_BASE + "/") else {}
        if url.startswith(API_BASE + "/") and url != _SPI:
            if self._prepare_account is not None:
                cookies = await self._prepare_account()
            elif cookies.get("SESSDATA"):
                pair = await self.official_device(cookies)
                cookies = self.with_account_fallback({**cookies, **pair})
            if not cookies.get("SESSDATA"):
                cookies = {**cookies, **await self._guest_cookies()}
        merged_headers = {**_base_headers(cookies), **(headers or {})}
        sent_account = bool(cookies.get("SESSDATA")) and not any(key.lower() == "cookie" for key in (headers or {}))
        can_fallback = method == "GET" and url in _PUBLIC_RETRY and bool(cookies.get("SESSDATA"))

        async def guest_request():
            logger.warning("B站登录态不可用，公开接口切换访客重试 (%s)", url)
            clean_headers = {key: value for key, value in (headers or {}).items() if key.lower() != "cookie"}
            return await self._do_request(
                method, url, params=params, json_body=json_body,
                headers={**_base_headers(await self._guest_cookies()), **clean_headers},
            )

        attempts = HTTP_MAX_RETRIES if retry and method == "GET" else 1
        for attempt in range(1, attempts + 1):
            try:
                try:
                    payload = await self._do_request(
                        method, url, params=params, json_body=json_body, headers=merged_headers
                    )
                except aiohttp.ClientResponseError as exc:
                    if not can_fallback or exc.status not in {400, 401, 403, 412}:
                        raise
                    can_fallback = False
                    attempts = attempt
                    sent_account = False
                    payload = await guest_request()
                wbi = as_dict(as_dict(payload.get("data")).get("wbi_img")) if url == ENDPOINT_NAV else {}
                has_wbi_keys = wbi.get("img_url") and wbi.get("sub_url")
                code = payload.get("code")
                if code == -101 and sent_account and self.on_login_expired is not None:
                    self.on_login_expired(cookies)
                if can_fallback and not has_wbi_keys and isinstance(code, int) and code in _EXPIRED_CODES:
                    can_fallback = False
                    attempts = attempt
                    payload = await guest_request()
                if expect_code_zero:
                    code = payload.get("code")
                    if isinstance(code, int) and code != 0:
                        if code in (-412, 412, -352):
                            raise RiskControlError(
                                f"Bilibili risk control (code={code}): {payload.get('message', '')}"
                            )
                        raise BilibiliAPIError(code, str(payload.get("message", "")))
                return payload
            except (TimeoutError, aiohttp.ClientError) as exc:
                permanent = isinstance(exc, aiohttp.ClientResponseError) and 400 <= exc.status < 500 and exc.status != 408
                if self._closed or permanent or attempt >= attempts:
                    raise NetworkError(f"{method} request failed: {type(exc).__name__}") from exc
                delay = HTTP_BACKOFF_BASE * (2 ** (attempt - 1)) + random.uniform(0, 0.2)
                logger.warning("HTTP %s attempt %d failed (%s), retry in %.2fs", method, attempt, type(exc).__name__, delay)
                await asyncio.sleep(delay)

    async def follow_redirect(self, url: str) -> str | None:
        """Resolve a Bilibili short URL through a direct, anonymous connection."""
        return await follow_public_redirect(url, _base_headers(self._guest_device.with_fallback(self._guest_seed)))

    async def _do_request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, object] | None,
        json_body: Mapping[str, object] | None,
        headers: Mapping[str, str],
    ) -> dict[str, object]:
        session = await self._ensure_session()
        async with session.request(
            method,
            url,
            params=dict(params) if params else None,
            json=dict(json_body) if json_body else None,
            headers=dict(headers), allow_redirects=False,
        ) as resp:
            try:
                payload = await read_json(resp, 4 * 1024**2)
            except (ValueError, RecursionError) as exc:
                raise NetworkError("Invalid or oversized Bilibili API response") from exc
            if not isinstance(payload, dict):
                raise NetworkError("Bilibili API returned a non-object JSON response")
            return payload

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[BilibiliHTTPClient]:
        try:
            await self._ensure_session()
            yield self
        finally:
            await self.close()
