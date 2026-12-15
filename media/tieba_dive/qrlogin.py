"""Passport QR login for an explicitly authorized private chat."""

import asyncio
import json
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from .tieba import AuthError, ProtocolError, RiskError

_PASSPORT = "https://passport.baidu.com"
_TIEBA_HOME = "https://c.tieba.baidu.com/index.html"
_PNG = b"\x89PNG\r\n\x1a\n"
_QR_TTL = 120.0
_REPLY_LIMIT = 1024 * 1024
_SAFE_VALUE = re.compile(r"[A-Za-z0-9._~+/%=-]{1,4096}\Z")


@dataclass
class Response:
    status: int
    headers: object
    cookies: dict
    body: bytes


def _value(value):
    return value if isinstance(value, str) and _SAFE_VALUE.fullmatch(value) else ""


def _object(raw):
    try:
        info = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return info if isinstance(info, dict) else {}


def _poll_result(raw):
    envelope = _object(raw)
    if str(envelope.get("errno")) == "1":
        return "waiting", ""
    if str(envelope.get("errno", 0)) != "0":
        raise AuthError()
    data = envelope.get("channel_v")
    if isinstance(data, str):
        data = _object(data)
    if isinstance(data, dict):
        status = str(data.get("status"))
        if status in {"0", "2"} and (token := _value(data.get("v"))):
            return "confirmed", token
        if status == "1":
            return "scanned", ""
        if status == "3":
            return "expired", ""
    return "waiting", ""


def _field(text, key):
    match = re.search(r"""["']""" + re.escape(key) + r"""["']\s*:\s*["']([^"']+)["']""", text, re.I)
    return _value(match[1]) if match else ""


def _exchange_values(reply, *, tieba_response=False):
    text = reply.body.decode("utf-8", errors="replace")
    listed = re.search(r"""["']stokenList["']\s*:\s*\{([^{}]*)\}""", text, re.I)
    specific_stoken = ""
    if listed:
        specific_stoken = _field(listed[1], "tb") or _field(listed[1], "tieba")
    if tieba_response and not specific_stoken:
        specific_stoken = _value(reply.cookies.get("STOKEN")) or _field(text, "STOKEN")
    return (
        _value(reply.cookies.get("BDUSS")) or _field(text, "BDUSS"),
        specific_stoken,
        _value(reply.cookies.get("PTOKEN")) or _field(text, "PTOKEN"),
    )


class QRLogin:
    def __init__(self, temp_dir):
        self.temp_dir = Path(temp_dir)
        self._session = None
        self._png = None
        self._sign = ""
        self._gid = uuid.uuid4().hex
        self._deadline = 0.0
        self._closed = False

    async def _get(self, path, *, params=None, cookies=None, timeout=15.0):
        async def run():
            url = path if path.startswith("https://") else _PASSPORT + path
            async with self._session.get(url, params=params, cookies=cookies, allow_redirects=False) as result:
                raw = bytearray()
                async for chunk in result.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > _REPLY_LIMIT:
                        raise ProtocolError("扫码登录响应超出长度限制")
                location = result.headers.get("Location", "")
                if (result.status in (403, 429) or "wappass.baidu.com" in location
                        or bytes(raw).lstrip().startswith(b"<") and "百度安全验证".encode() in raw):
                    raise RiskError()
                if result.status >= 400:
                    raise ProtocolError("扫码登录接口暂时不可用")
                data = {name.upper(): item.value for name, item in result.cookies.items()}
                return Response(result.status, result.headers, data, bytes(raw))

        try:
            return await asyncio.wait_for(run(), timeout)
        except aiohttp.ClientError:
            raise ProtocolError("扫码登录请求未完成") from None

    async def start(self):
        if self._closed or self._sign:
            raise ProtocolError("扫码登录会话已使用")
        try:
            self._session = aiohttp.ClientSession(
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                headers={"User-Agent": "Mozilla/5.0", "Referer": _PASSPORT + "/"},
            )
            params = dict(lp="pc", qrloginfrom="pc", tpl="tb", gid=self._gid)
            response = await self._get("/v2/api/getqrcode", params=params)
            self._sign = _value(_object(response.body).get("sign"))
            if not self._sign:
                raise ProtocolError("扫码登录未获取到二维码")
            response = await self._get("/v2/api/qrcode", params={**params, "sign": self._sign})
            if not response.body.startswith(_PNG):
                raise ProtocolError("扫码登录未获取到 PNG")
            self.temp_dir.mkdir(parents=True, exist_ok=True)
            descriptor, path = tempfile.mkstemp(prefix="tieba-dive-", suffix=".png", dir=self.temp_dir)
            self._png = Path(path)
            with os.fdopen(descriptor, "wb") as output:
                output.write(response.body)
            self._deadline = asyncio.get_running_loop().time() + _QR_TTL
            return self._png
        except BaseException:
            await self.close()
            raise

    async def _authorize_tieba(self, bduss, ptoken):
        try:
            cookies = {"BDUSS": bduss}
            if ptoken:
                cookies["PTOKEN"] = ptoken
            reply = await self._get("/v3/login/api/auth/", params={
                "tpl": "tb", "jump": "", "return_type": "3", "u": _TIEBA_HOME,
            }, cookies=cookies)
            if stoken := _exchange_values(reply)[1]:
                return stoken
            if not 300 <= reply.status < 400:
                return ""
            redirect = urljoin(_PASSPORT, reply.headers.get("Location", ""))
            parsed = urlsplit(redirect)
            if parsed.scheme != "https" or parsed.netloc not in {"c.tieba.baidu.com", "tieba.baidu.com"}:
                return ""
            return _exchange_values(await self._get(redirect, cookies=cookies), tieba_response=True)[1]
        except Exception:
            return ""

    async def _exchange(self, token):
        now = str(int(time.time() * 1000))
        params = dict(u=_TIEBA_HOME, startTime=now, channel_id=self._sign, tpl="tb")
        response = await self._get("/v3/login/main/qrbdusslogin", params=dict(
            params, bduss=token, loginVersion="v4", qrcode="1", apiver="v3", tt=now,
        ))
        bduss, stoken, ptoken = _exchange_values(response)
        if not bduss:
            response = await self._get("/v2/api/bdusslogin", params=dict(params, bdusstoken=token, v=token))
            bduss, stoken, ptoken = _exchange_values(response)
        if bduss and not stoken:
            stoken = await self._authorize_tieba(bduss, ptoken)
        if not bduss:
            raise AuthError()
        return {"BDUSS": bduss, "STOKEN": stoken}

    async def wait(self, on_scanned=None):
        if self._closed or not self._sign:
            raise ProtocolError("扫码登录会话未开始")
        try:
            async with asyncio.timeout_at(self._deadline):
                while True:
                    params = dict(channel_id=self._sign, tpl="tb", gid=self._gid,
                                  _=str(int(time.time() * 1000)))
                    try:
                        reply = await self._get("/channel/unicast", params=params, timeout=35.0)
                    except TimeoutError:
                        continue
                    phase, token = _poll_result(reply.body)
                    if phase == "expired":
                        raise TimeoutError
                    if phase in {"scanned", "confirmed"} and on_scanned is not None:
                        on_scanned()
                    if token:
                        return await self._exchange(token)
                    await asyncio.sleep(1.0)
        finally:
            await self.close()

    async def close(self):
        self._closed = True
        try:
            if self._session is not None:
                await self._session.close()
                self._session = None
        finally:
            if self._png is not None:
                self._png.unlink(missing_ok=True)
                self._png = None

