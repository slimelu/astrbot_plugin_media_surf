"""Anonymous HTTPS only. Reuse the brief reader's DNS pinning and proxy discovery."""
import asyncio
from contextvars import ContextVar
import os
from urllib.parse import urljoin

import aiohttp
import httpx

from . import daily_brief_web as web
from .public_http import checked_https_url

MIB = 1024 ** 2
REDIRECTS = {301, 302, 303, 307, 308}
NETWORK = (aiohttp.ClientError, httpx.HTTPError, OSError, TimeoutError)
ERRORS = (*NETWORK, ValueError, RecursionError)


class Restricted(ValueError):
    """No alternate endpoint after an access challenge."""


def target(url, domains):
    if not isinstance(url, str) or len(url) > 16384 or any(ord(c) < 32 for c in url):
        raise ValueError("invalid URL")
    item = web.article_url(checked_https_url(url, domains))
    if not item.raw_host.isascii() or item.raw_host.lower() != item.host:
        raise ValueError("invalid host")
    return item


configured_proxy = ContextVar("media_overseas_proxy", default="")


def proxy():
    value = configured_proxy.get() or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
    value = value or os.getenv("HTTP_PROXY") or os.getenv("http_proxy")
    return web.fallback_proxy(value) if value and value.strip() else None


async def get(url, domains, limit=2*MIB, *, output=None, redirect=False, with_url=False):
    """Stream to a local file, read a small body, or inspect one short-link hop."""
    async with asyncio.timeout(25 if output else 9):
        route = proxy()
        for _ in range(5):
            item = target(url, domains)
            size = 0
            try:
                async with web._web_response(item, route) as response:
                    status, headers, mime, _, chunks = response
                    if status in REDIRECTS and headers.get("Location"):
                        url = urljoin(str(item), headers["Location"])
                        if redirect:
                            return url
                        continue
                    if (status in (401, 403, 429) or headers.get("cf-mitigated") == "challenge"
                            or (status == 200 and mime == "text/html")):
                        raise Restricted("access restricted")
                    if (redirect or status != 200
                            or headers.get("Content-Encoding", "identity").lower() != "identity"):
                        raise ValueError("unexpected response")
                    data = bytearray()
                    async for chunk in chunks:
                        size += len(chunk)
                        if size > limit:
                            raise ValueError("size limit")
                        if output:
                            output.write(chunk)
                        else:
                            data.extend(chunk)
                    if not size:
                        raise ValueError("empty response")
                    if output:
                        return size
                    return (bytes(data), str(item)) if with_url else bytes(data)
            except (aiohttp.ClientProxyConnectionError, httpx.ProxyError, httpx.ConnectError, ConnectionRefusedError):
                if route is None or size:
                    raise
                route = None
        raise ValueError("too many redirects")
