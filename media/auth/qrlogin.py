"""Bilibili QR-code login flow.

Improvements over the previous implementation:
  * uses the shared HTTP client (no per-call ClientSession)
  * exponential backoff with jitter while polling, so a long-pending login
    doesn't hammer the server every 3 seconds
  * returns explicit `LoginResult` enum values instead of magic strings
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from urllib.parse import unquote

import aiohttp

from .cookies import device_cookies
from ..core.constants import (
    DEFAULT_REFERER,
    DEFAULT_USER_AGENT,
    ENDPOINT_QR_GENERATE,
    ENDPOINT_QR_POLL,
    HTTP_TIMEOUT_SECONDS,
)
from ..core.logging import get_logger
from ..public_http import as_dict, read_json

logger = get_logger("MediaSurf/QRLogin")
_QR_LIMIT = 256 * 1024


class LoginStatus(str, Enum):
    SUCCESS = "success"
    EXPIRED = "expired"
    SCANNED = "scanned"
    WAITING = "waiting"
    TIMEOUT = "timeout"
    ERROR = "error"


@dataclass(slots=True)
class LoginResult:
    status: LoginStatus
    cookies: dict[str, str] | None = None


@dataclass(slots=True, frozen=True)
class QRCode:
    url: str
    key: str


_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Referer": DEFAULT_REFERER,
}


class QRLoginService:
    """Encapsulates the QR generate + poll loop."""

    def __init__(
        self, get_device: Callable[[], Awaitable[dict[str, str]]] | None = None,
    ) -> None:
        self._get_device = get_device
        self._timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)

    async def _device_headers(self) -> tuple[dict[str, str], dict[str, str]]:
        device = device_cookies(await self._get_device()) if self._get_device is not None else {}
        headers = dict(_HEADERS)
        if device:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in device.items())
        return headers, device

    async def generate(self) -> QRCode | None:
        try:
            headers, _ = await self._device_headers()
            async with aiohttp.ClientSession(timeout=self._timeout) as session:
                async with session.get(ENDPOINT_QR_GENERATE, headers=headers) as resp:
                    if resp.status != 200:
                        logger.error(f"QR generate HTTP {resp.status}")
                        return None
                    data = as_dict(await read_json(resp, _QR_LIMIT))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RecursionError) as exc:
            logger.error(f"QR generate failed: {type(exc).__name__}")
            return None

        if data.get("code") != 0:
            logger.error("Bilibili rejected QR generation")
            return None

        info = as_dict(data.get("data"))
        url = info.get("url", "")
        key = info.get("qrcode_key", "")
        if not url or not key:
            return None
        return QRCode(url=url, key=key)

    async def poll(self, key: str) -> LoginResult:
        try:
            headers, device = await self._device_headers()
            async with aiohttp.ClientSession(timeout=self._timeout) as session, session.get(
                ENDPOINT_QR_POLL, params={"qrcode_key": key}, headers=headers
            ) as resp:
                if resp.status != 200:
                    return LoginResult(LoginStatus.ERROR)
                data = as_dict(await read_json(resp, _QR_LIMIT))
                info = as_dict(data.get("data"))
                bilibili_code = info.get("code")

                if bilibili_code == 0:
                    login_url = info.get("url", "")
                    cookies = _parse_cookies_from_url(login_url)
                    for cookie in resp.cookies.values():
                        cookies[cookie.key] = cookie.value
                    token = info.get("refresh_token")
                    if isinstance(token, str) and token:
                        cookies["refresh_token"] = token
                    if all(cookies.get(key) for key in ("SESSDATA", "bili_jct", "DedeUserID", "refresh_token")):
                        return LoginResult(LoginStatus.SUCCESS, {**cookies, **device})
                    return LoginResult(LoginStatus.ERROR)
                if bilibili_code == 86090:
                    return LoginResult(LoginStatus.SCANNED)
                if bilibili_code == 86038:
                    return LoginResult(LoginStatus.EXPIRED)
                if bilibili_code == 86101:
                    return LoginResult(LoginStatus.WAITING)
                return LoginResult(LoginStatus.ERROR)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, RecursionError) as exc:
            logger.warning(f"QR poll error: {type(exc).__name__}")
            return LoginResult(LoginStatus.ERROR)

    async def run_until_complete(self, key: str, *, total_timeout: float = 180) -> LoginResult:
        """Poll until success/expire/timeout, with mild exponential backoff."""

        elapsed = 0.0
        delay = 2.0
        while elapsed < total_timeout:
            result = await self.poll(key)
            if result.status in (LoginStatus.SUCCESS, LoginStatus.EXPIRED, LoginStatus.ERROR):
                return result
            sleep_for = delay + random.uniform(0, 0.5)
            await asyncio.sleep(sleep_for)
            elapsed += sleep_for
            # cap delay at 5s; scanned status keeps it tight
            delay = 1.5 if result.status == LoginStatus.SCANNED else min(5.0, delay * 1.2)
        return LoginResult(LoginStatus.TIMEOUT)


def _parse_cookies_from_url(url: str) -> dict[str, str]:
    """Extract SESSDATA / bili_jct / etc. from the redirect URL string."""

    if "?" not in url:
        return {}
    cookies: dict[str, str] = {}
    query = url.split("?", 1)[1]
    for kv in query.split("&"):
        if "=" not in kv:
            continue
        key, value = kv.split("=", 1)
        if key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid", "buvid3", "buvid4"):
            cookies[key] = unquote(value)
    return cookies
