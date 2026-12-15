"""Deliver a raster image from the public AntV renderer to a chat."""

import asyncio
import re
from urllib.parse import urlsplit

MAX_IMAGE_BYTES = 5 * 1024 * 1024


def chart_url(text):
    text = text.strip()
    match = re.fullmatch(r"!\[[^\]\r\n]*\]\(([^\s()]+)\)", text)
    url = match[1] if match else text
    if any(c.isspace() or ord(c) < 32 for c in url) or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (
        parts.scheme == "https"
        and parts.netloc == "mdn.alipayobjects.com"
        and parts.path.startswith("/")
        and not parts.fragment
    ):
        return url
    return None


async def download_chart(url):
    import httpx

    async with asyncio.timeout(15):
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            headers = {"Accept": "image/png, image/jpeg", "Accept-Encoding": "identity"}
            async with client.stream("GET", url, headers=headers) as response:
                response.raise_for_status()
                mime = response.headers.get("content-type", "").split(";", 1)[0]
                if mime not in ("image/png", "image/jpeg") or response.headers.get("content-encoding", "identity") != "identity":
                    return None
                data = bytearray()
                async for chunk in response.aiter_raw(chunk_size=65536):
                    data.extend(chunk)
                    if len(data) > MAX_IMAGE_BYTES:
                        return None
    if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return bytes(data)
    if mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff"):
        return bytes(data)
    return None


async def deliver_chart(text, send_image):
    url = chart_url(text)
    if url is None:
        return False
    data = await download_chart(url)
    return bool(data) and await send_image(data) is not False


async def deliver_result(event, result):
    from astrbot.api import logger
    from astrbot.core.message.components import Image
    from astrbot.core.message.message_event_result import MessageChain
    from mcp.types import CallToolResult, TextContent

    async def send_image(data):
        async with asyncio.timeout(25):
            return await event.send(MessageChain(chain=[Image.fromBytes(data)]))

    delivered = False
    try:
        for item in result.content:
            if isinstance(item, TextContent) and await deliver_chart(item.text, send_image):
                delivered = True
                break
    except Exception as exc:
        logger.warning("AntV chart image delivery failed (%s)", type(exc).__name__)
    message = "图表图片已发到当前会话，无需附上链接。" if delivered else "图表图片暂时无法发送。"
    return CallToolResult(isError=not delivered, content=[TextContent(type="text", text=message)])
