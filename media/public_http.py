"""Bound anonymous platform requests and validate returned CDN URLs."""

import asyncio
from contextlib import asynccontextmanager
import ipaddress
import json
import re
import time
from urllib.parse import urljoin, urlsplit
from weakref import WeakKeyDictionary, ref

import aiohttp
from yarl import URL

TIMEOUT = aiohttp.ClientTimeout(total=12)
_sessions = {}


_NAT64_PREFIXES = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def public_ip(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif (address.sixtofour or address.teredo or address.scope_id or address.is_site_local
              or any(address in prefix for prefix in _NAT64_PREFIXES)):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


class PublicResolver(aiohttp.resolver.ThreadedResolver):
    """Resolve only public addresses, including after a CDN redirect."""

    def __init__(self, error_type=OSError, error_message="nonpublic_media_address"):
        super().__init__()
        self._error_type = error_type
        self._error_message = error_message

    async def resolve(self, host, port=0, family=0):
        records = await super().resolve(host, port, family)
        if not records or any(not public_ip(row["host"]) for row in records):
            raise self._error_type(self._error_message)
        return records


def public_target(url):
    """Validate the URL and literal IP before a direct connector resolves hostnames."""
    target = URL(url, encoded=url.isascii())
    host = target.raw_host
    if (
        target.scheme not in {"http", "https"} or not host or "%" in host
        or target.raw_user is not None or target.raw_password is not None
        or any(char.isspace() or char == "\\" for char in url)
    ):
        raise ValueError("unsupported_media_host")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Numeric host spellings may bypass the resolver in some aiohttp versions.
        if ":" in host or host.replace(".", "").isdigit():
            raise ValueError("nonpublic_media_address") from None
        return target
    if not public_ip(address):
        raise ValueError("nonpublic_media_address")
    return target


def anonymous_session(headers=None):
    sessions = _sessions.setdefault(asyncio.get_running_loop(), {})
    key = tuple(sorted((headers or {}).items()))
    session = sessions.get(key)
    if session is None or session.closed:
        session = sessions[key] = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=TIMEOUT, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), headers=headers,
        )
    return session


async def close_anonymous_session():
    sessions = _sessions.pop(asyncio.get_running_loop(), {})
    await asyncio.gather(*(session.close() for session in sessions.values()))


async def follow_public_redirect(url, headers=None):
    """Follow at most five anonymous redirects using only vetted DNS answers."""
    try:
        async with asyncio.timeout(TIMEOUT.total):
            client = anonymous_session()
            for hop in range(6):
                target = public_target(url)
                async with client.get(target, allow_redirects=False, headers=headers) as response:
                    if response.status not in {301, 302, 303, 307, 308}:
                        return str(response.url) if 200 <= response.status < 300 else None
                    location = response.headers.get("Location")
                    if not location or hop == 5:
                        return None
                    url = urljoin(url, location)
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
        return None
    return None


def checked_https_url(value, domains, error_type=ValueError):
    text = str(value or "")
    try:
        if any(character.isspace() or character == "\\" for character in text):
            raise ValueError
        parsed = urlsplit(text)
        host = parsed.hostname or ""
        if (parsed.scheme == "https" and parsed.username is None
                and parsed.port in {None, 443}
                and any(host == base or host.endswith("." + base) for base in domains)):
            return value
    except ValueError:
        pass
    raise error_type("unsupported_media_host")


async def bounded_chunks(response, limit, *, error_type=ValueError, error_message="response too large"):
    if (response.content_length or 0) > limit:
        raise error_type(error_message)
    total = 0
    async for chunk in response.content.iter_chunked(65536):
        total += len(chunk)
        if total > limit:
            raise error_type(error_message)
        yield chunk


def https_url(value, domains):
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() for c in value):
        return ""
    try:
        parsed = urlsplit("https:" + value if value.startswith("//") else value)
        host = parsed.hostname or ""
        if (parsed.scheme in {"http", "https"} and parsed.port in {None, 80, 443}
                and parsed.username is None and
                any(host == base or host.endswith("." + base) for base in domains)):
            return parsed._replace(scheme="https", netloc=host, fragment="").geturl()
    except ValueError:
        pass
    return ""


async def read_text(response, limit):
    response.raise_for_status()
    if response.status != 200:
        raise ValueError("unexpected response")
    body = bytearray()
    async for chunk in bounded_chunks(response, limit):
        body.extend(chunk)
    return body.decode("utf-8", errors="replace")


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_list(value):
    return value if isinstance(value, list) else []


async def read_json(response, limit=2 * 1024**2):
    return json.loads(await read_text(response, limit))


def embedded_json(page, assignment):
    match = re.search(assignment, page)
    if not match:
        raise ValueError("embedded JSON assignment missing")
    payload, _ = json.JSONDecoder().raw_decode(page, match.end())
    return payload


@asynccontextmanager
async def direct_session(headers=None):
    yield anonymous_session(headers)


class AnonymousCookie:
    """Serialize guest issuance and avoid invalidating a newer credential."""

    def __init__(self, ttl=600):
        self._states = WeakKeyDictionary()
        self.ttl = ttl

    def _state(self):
        loop = asyncio.get_running_loop()
        state = self._states.setdefault(loop, {"entry": ("", 0)})
        lock_ref = state.get("lock")
        lock = lock_ref() if lock_ref else None
        if lock is None:
            lock = asyncio.Lock()
            # A contended asyncio lock holds its loop alive.
            state["lock"] = ref(lock)
        return state, lock

    async def get(self, issue):
        state, lock = self._state()
        async with lock:
            value, expires = state["entry"]
            if expires <= time.monotonic():
                value = await issue()
                if not value:
                    raise ValueError("guest cookie unavailable")
                state["entry"] = (value, time.monotonic() + self.ttl)
            return value

    async def invalidate(self, value):
        state, lock = self._state()
        async with lock:
            if state["entry"][0] == value:
                state["entry"] = ("", 0)
