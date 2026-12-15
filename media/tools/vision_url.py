"""Read image URLs through an AstrBot vision-capable provider."""

from __future__ import annotations

import asyncio
import io
import re
from time import monotonic
from urllib.parse import urljoin

import aiohttp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
from .native_tool_image import (
    MAX_IMAGE_PIXELS,
    image_content,
    supports_tool_images,
)
from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image
from ..access.control import is_allowed
from ..core.llm_client import chat_with_fallback, vision_providers
from ..core.tasks import finish_thread
from ..media_io import image_data_url
from ..public_http import PublicResolver, public_target

MAX_BYTES = 20 * 1024 * 1024  # 单图上限
DEFAULT_QUESTION = (
    "用中文说明这张图：先一句话概括画面内容，"
    "如果图里有文字（长图、截图、海报、聊天记录），把关键文字也读出来。"
)

LONG_IMAGE_MIN_HEIGHT = 2400  # 高度超过这个值就开始切
SLICE_HEIGHT = 2000  # 每块高度
SLICE_OVERLAP = 120  # 相邻块重叠，避免切断行文字
MAX_SLICES = 10  # 最多切几块（再多就浪费钱了）
SLICE_MAX_WIDTH = 1200  # 每块最宽，太宽也影响识别
VISION_MAX_TOKENS = 1000
MAX_IMAGES_PER_CALL = 12
MAX_CONCURRENT_IMAGES = 3

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

URL_RE = re.compile(r"https?://[^\s,，;；\"'）)】\]]+")


def _display_url(url):
    # Never echo credentials or signed queries on failure or overflow.
    try:
        target = public_target(url)
    except ValueError:
        return "…"
    return "…" if target.query_string or target.fragment else url


def _referer_for(url: str) -> str:
    m = re.match(r"(https?://([a-zA-Z0-9.-]+)(?::\d+)?)(?=[/?#]|$)", url)
    host = m.group(1) if m else ""
    # 微博图床有防盗链，Referer 给主站
    if "sinaimg" in host or "weibo" in host:
        return "https://weibo.com/"
    domain = m[2].lower() if m else ""
    for domains, site in (
        (("qpic.cn",), "mp.weixin.qq.com"),
        (("xhscdn.com",), "www.xiaohongshu.com"),
        (("hdslb.com",), "www.bilibili.com"),
        (("zhimg.com",), "www.zhihu.com"),
        (("byteimg.com", "douyinpic.com"), "www.douyin.com"),
        (("tiebapic.baidu.com", "imgsrc.baidu.com"), "tieba.baidu.com"),
    ):
        if any(domain == tail or domain.endswith("." + tail) for tail in domains):
            return f"https://{site}/"
    return host + "/" if host else ""


_PublicImageResolver = PublicResolver


async def download_image(
    client: aiohttp.ClientSession, url: str
) -> tuple[bytes, str] | None:
    """Return bounded, verified bytes and their MIME using the public-only connector."""
    try:
        async with asyncio.timeout(90):
            for _ in range(6):
                target = public_target(url)
                headers = {"User-Agent": UA, "Accept-Encoding": "identity"}
                referer = _referer_for(url)
                if referer:
                    headers["Referer"] = referer
                async with client.get(target, headers=headers, allow_redirects=False) as resp:
                    if resp.status in {301, 302, 303, 307, 308} and resp.headers.get("Location"):
                        url = urljoin(url, resp.headers["Location"])
                        continue
                    encoding = resp.headers.get("Content-Encoding", "identity").lower()
                    if resp.status != 200 or encoding != "identity":
                        return None
                    length = resp.headers.get("Content-Length", "")
                    if length.isascii() and length.isdecimal() and int(length) > MAX_BYTES:
                        return None
                    data = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        if len(data) + len(chunk) > MAX_BYTES:
                            return None
                        data.extend(chunk)
                    declared = resp.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                    break
            else:
                return None
        if not data:
            return None
        raw = bytes(data)

        def validated_mime():
            with Image.open(io.BytesIO(raw)) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    return None
                mime = Image.MIME.get(image.format)
                image.verify()
                return mime

        mime = await finish_thread(validated_mime)
        if not mime:
            return None
        if declared == "image/jpg":
            declared = "image/jpeg"
        if declared.startswith("image/") and declared != mime:
            return None
        if not declared.startswith("image/") and not target.path.lower().endswith(
            (".jpg", ".jpeg", ".png", ".webp", ".gif")
        ):
            return None
        return raw, mime
    except (
        aiohttp.ClientError,
        OSError,
        ValueError,
        SyntaxError,
        TimeoutError,
        Image.DecompressionBombError,
    ) as exc:
        logger.warning("[vision_url] Image download rejected (%s)", type(exc).__name__)
        return None


def slice_image(
    data: bytes, max_slices: int = MAX_SLICES, *, slice_height: int = SLICE_HEIGHT
) -> list[bytes]:
    """把超长图切成若干块（PNG bytes）。不需要切就返回 []。

    默认阈值见 LONG_IMAGE_MIN_HEIGHT；相邻图块重叠 SLICE_OVERLAP，
    最多 MAX_SLICES 块，过宽的分块缩到 SLICE_MAX_WIDTH。
    """
    try:
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
            if height <= slice_height + LONG_IMAGE_MIN_HEIGHT - SLICE_HEIGHT or max_slices < 2:
                return []
            if width * height > MAX_IMAGE_PIXELS:
                return []
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            chunks = []
            # Expand the stride only if ordinary slices would miss the tail.
            step = max(slice_height - SLICE_OVERLAP, (height - SLICE_OVERLAP + max_slices - 1) // max_slices)
            for y in range(0, height, step):
                bottom = min(height, y + step + SLICE_OVERLAP)
                piece = img.crop((0, y, width, bottom))
                if width > SLICE_MAX_WIDTH:
                    piece = piece.resize((SLICE_MAX_WIDTH, max(1, piece.height * SLICE_MAX_WIDTH // width)))
                with io.BytesIO() as buf:
                    piece.save(buf, "PNG", optimize=True)
                    chunks.append(buf.getvalue())
                if bottom >= height:
                    break
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        logger.debug(f"[vision_url] 打不开图片，跳过切块: {type(exc).__name__}")
        return []
    logger.info("[vision_url] 长图切块: %dx%d → %d 块", width, height, len(chunks))
    return chunks if len(chunks) > 1 else []


def _attachments(data, panels_per_image, slice_height):
    panels = slice_image(data, panels_per_image, slice_height=slice_height) if panels_per_image > 1 else []
    return [item for panel in panels or [data] if (item := image_content(panel)) is not None], bool(panels)


def _jpeg_bytes(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as image, io.BytesIO() as buffer:
        image.thumbnail((2048, 2048))
        image.convert("RGB").save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()


async def describe_image(provider, data: bytes, mime: str, question: str) -> str:
    if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
        data = await finish_thread(_jpeg_bytes, data)
        mime = "image/jpeg"
    return await chat_with_fallback(
        provider, question, purpose="MEDIA_IMAGE_URL", max_tokens=VISION_MAX_TOKENS,
        images=[await finish_thread(image_data_url, data, mime)],
    )


_DISABLED = "读图功能已关闭。"


class ImageUrlReader:
    def __init__(self, context: Context, get_config, record_media=None):
        self.context = context
        self._get_config = get_config
        self._record_media = record_media
        self._image_semaphore = asyncio.Semaphore(MAX_CONCURRENT_IMAGES)
        self._vision_semaphore = asyncio.Semaphore(MAX_CONCURRENT_IMAGES)

    async def read_image_url(
        self,
        event: AstrMessageEvent,
        urls: str = "",
        question: str = "",
        *,
        native: bool | None = None,
    ) -> str | CallToolResult:
        """Read images from a webpage or shared post, preserving their input order.

        Pass all image URLs from the same post in ONE call, copied exactly from
        the page. Images are processed with bounded concurrency; do not split
        them into small batches or guess, rewrite or reconstruct their URLs.
        If remaining URLs are listed, copy those exact URLs for the next call.
        Do not reread images that already succeeded. Images attached directly
        to a chat message are handled automatically and do not need this tool.

        Args:
            urls (str): Image URLs separated by commas, spaces or newlines.
            question (str): What to extract; leave empty for a description and text.

        Returns:
            The images or ordered descriptions, with any remaining URLs.
        """
        origin = getattr(event, "unified_msg_origin", "")

        def allowed():
            current = self._get_config()
            return (current.enable_read_image_url and origin == getattr(event, "unified_msg_origin", "")
                    and is_allowed(origin, config=current))

        config = self._get_config()
        if not allowed():
            return _DISABLED
        providers = vision_providers(self.context, config, origin)
        if str(getattr(config, "vision_provider_id", "") or "").strip():
            native = False
        elif native is None:
            current = getattr(self.context, "get_using_provider", None)
            provider = current(origin) if callable(current) else None
            native = bool(providers and providers[0] is provider and supports_tool_images(provider))
        max_images = max(
            1, min(MAX_IMAGES_PER_CALL, getattr(config, "vision_max_images", MAX_IMAGES_PER_CALL))
        )
        default_question = getattr(config, "vision_question", "") or DEFAULT_QUESTION
        slice_height = config.long_image_slice_height
        seen = list(dict.fromkeys(URL_RE.findall(urls or "")))
        if not seen:
            return "没有识别到图片地址。请把 http/https 开头的图片链接传进来。"
        targets = seen[:max_images]
        panels_per_image = min(MAX_SLICES, MAX_IMAGES_PER_CALL // len(targets))

        if not native and not providers:
            return "当前模型不支持读图，请在 AstrBot 中选择支持图片的模型。"

        ask = (question or default_question).strip() or DEFAULT_QUESTION
        started = asyncio.get_running_loop().time()
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=_PublicImageResolver()),
            timeout=aiohttp.ClientTimeout(total=90),
            trust_env=False,
            auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as client:

            async def read_one(index: int, url: str) -> str | list[ImageContent]:
                """Read one image while sharing the plugin-wide concurrency limit."""
                async with self._image_semaphore:
                    if not allowed():
                        return _DISABLED
                    item_started = monotonic()
                    try:
                        got = await download_image(client, url)
                        if not allowed():
                            return _DISABLED
                        if not got:
                            return f"【图{index}】下载失败：{_display_url(url)}"
                        data, mime = got
                        if native:
                            attachments, panels = await finish_thread(
                                _attachments, data, panels_per_image, slice_height,
                            )
                            if attachments and self._record_media:
                                self._record_media(
                                    "image_doc", "image", "长图" if panels else "图片",
                                    "native", item_started,
                                )
                            return attachments or f"【图{index}】不支持此图片：{_display_url(url)}"
                        chunks = await finish_thread(slice_image, data, slice_height=slice_height)
                        if chunks:
                            parts = await asyncio.gather(
                                *(
                                    self._describe(
                                        providers,
                                        chunk,
                                        "image/png",
                                        f"（这是长图的第 {si}/{len(chunks)} 段）{ask}",
                                    )
                                    for si, chunk in enumerate(chunks, start=1)
                                ),
                                return_exceptions=True,
                            )
                            if any(isinstance(part, str) and part for part in parts):
                                text = "\n".join(
                                    part
                                    if isinstance(part, str) and part
                                    else f"（第 {si} 段识别失败）"
                                    for si, part in enumerate(parts, start=1)
                                )
                            else:
                                text = ""
                        else:
                            text = await self._describe(providers, data, mime, ask)
                        if text:
                            if self._record_media:
                                self._record_media(
                                    "image_doc", "image", "长图" if chunks else "图片",
                                    "vision", item_started,
                                )
                            return f"【图{index}】{text}"
                        return f"【图{index}】识别失败：{_display_url(url)}"
                    except Exception as error:  # noqa: BLE001
                        logger.warning(
                            "[vision_url] Image %s failed (%s)",
                            index,
                            type(error).__name__,
                        )
                        return f"【图{index}】识别失败（{type(error).__name__}）：{_display_url(url)}"

            blocks = await asyncio.gather(
                *(read_one(index, url) for index, url in enumerate(targets, start=1))
            )
        if not allowed():
            return _DISABLED
        logger.info(
            "[vision_url] Batch completed: images=%s elapsed=%.3fs concurrency_limit=%s provider=%s",
            len(targets),
            asyncio.get_running_loop().time() - started,
            MAX_CONCURRENT_IMAGES,
            "native" if native else "vision",
        )

        if len(seen) > len(targets):
            remaining = [_display_url(url) for url in seen[len(targets):]]
            blocks.append(
                f"（另有 {len(remaining)} 张图未处理。需要继续时仅复制以下原始链接，"
                "不要改写链接或重复读取已成功图片。）\n" + "\n".join(remaining)
            )
        attached_images = sum(isinstance(block, list) for block in blocks)
        if attached_images:
            captions = [
                f"关注点：{ask}。已附 {attached_images}/{len(targets)} 张，按原顺序排列。"
            ]
            attachments = []
            for index, block in enumerate(blocks, start=1):
                if isinstance(block, list):
                    attachments.extend(block)
                    detail = (
                        f"分 {len(block)} 段，从上到下"
                        if len(block) > 1
                        else block[0].mimeType
                    )
                    captions.append(f"【图{index}】{detail}")
                else:
                    captions.append(block)
            return CallToolResult(
                content=[
                    TextContent(type="text", text="\n".join(captions)),
                    *attachments,
                ]
            )
        return (
            "\n\n".join(block for block in blocks if isinstance(block, str))
            or "没有可读的图片。"
        )

    async def _describe(self, providers, data, mime, question):
        async with self._vision_semaphore:
            if not self._get_config().enable_read_image_url:
                return ""
            return await describe_image(providers, data, mime, question)

