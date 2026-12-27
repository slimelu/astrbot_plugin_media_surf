"""Bounded group image captions, scoped to the selected media plugin groups."""

import asyncio
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import url2pathname

from PIL import Image as PILImage, ImageOps
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from openai import AsyncOpenAI

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Image
from astrbot.api.provider import Provider
from astrbot.core.platform.astr_message_event import current_message_event
from .core.llm_client import is_codex_gateway
from .core.llm_usage import record_usage

_CAPTION_CACHE_TTL = 3600
_CAPTION_CACHE_SIZE = 512
_CAPTION_MAX_LENGTH = 1024
_CAPTION_IMAGES_PER_MESSAGE = 2
_CAPTION_CONCURRENCY = 2
_CAPTION_TIMEOUT = 40
_CAPTION_WINDOW_SECONDS = 60
_CAPTION_TOTAL_STARTS = 12
_CAPTION_GROUP_STARTS = 6
_QQ_IMAGE_FILE = re.compile(r"([0-9a-fA-F]{32})\.[a-zA-Z0-9]{1,8}")
_QQ_IMAGE_HOSTS = {"multimedia.nt.qq.com.cn", "gchat.qpic.cn"}
_CaptionKey = tuple[str, str, str, str, str]
_GroupKey = tuple[str, str]


@dataclass
class _CaptionFlight:
    task: asyncio.Task[str | None]
    group: _GroupKey
    deadline: float
    lane: asyncio.Lock
    waiters: int = 0


@dataclass
class GroupMessageRecord:
    text: str
    caption_task: asyncio.Task[list[str]] | None = None
    caption_count: int = 0

    def __str__(self):
        return self.text


_CAPTION_BYTES = 25 * 1024 * 1024
_WECHAT_BRIDGE_STRONG_KEYS = frozenset({"xwechat_files_dir", "bot_wxid", "owner_wxids", "astrbot_ws"})
_WECHAT_BRIDGE_PAIR_KEYS = frozenset({"ws_url", "media_root", "bot_self_id", "allowed_groups"})


def _is_wechat_bridge_config(cfg_path: Path) -> bool:
    try:
        if not cfg_path.is_file() or cfg_path.is_symlink() or cfg_path.stat().st_size > 262_144:
            return False
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    keys = data.keys()
    return bool(_WECHAT_BRIDGE_STRONG_KEYS & keys) or len(_WECHAT_BRIDGE_PAIR_KEYS & keys) >= 2


def _caption_input(value: str) -> str:
    """Downsample only the caption copy. Never fetch a URL or open arbitrary paths."""
    try:
        if value.startswith(("data:image/", "base64://")):
            if len(value) > 4 * ((_CAPTION_BYTES + 2) // 3) + 128:
                return ""
            encoded = value.split(",", 1)[-1] if value.startswith("data:") else value[9:]
            raw = base64.b64decode(encoded, validate=True)
            size = len(raw)
            if size > _CAPTION_BYTES:
                return ""
            source = BytesIO(raw)
        else:
            if value.startswith(("https://", "http://")):
                return value
            local = value
            if value.lower().startswith("file://"):
                uri = urlsplit(value)
                if uri.netloc.lower() not in ("", "localhost") or uri.path.startswith("//"):
                    return ""
                local = url2pathname(uri.path)
            path = Path(local)
            if (not path.is_absolute() or local.replace("\\", "/").startswith("//")
                    or ".." in path.parts or ":" in local[len(path.drive):]):
                return ""
            root = Path(get_astrbot_temp_path()).resolve()
            roots = [root]
            if env_bridge := os.getenv("WECHAT_BRIDGE_DATA_DIR", "").strip():
                tmp = Path(env_bridge).resolve() / "tmp"
                roots.extend(tmp / name for name in ("inbound_media", "emoticons", "outbound_media"))
            if len(root.parents) >= 3 and (sibling_root := root.parents[2]).is_dir():
                for child in sibling_root.iterdir():
                    if child.is_dir() and _is_wechat_bridge_config(child / "config.json") and (tmp := child / "data" / "tmp").is_dir():
                        roots.extend(tmp / name for name in ("inbound_media", "emoticons", "outbound_media"))
            # AstrBot may redirect TEMP while external chat bridges still use the system cache.
            local_app_data = os.environ.get("LOCALAPPDATA")
            system_tmp = (Path(local_app_data).resolve() / "Temp" if local_app_data
                          else Path(tempfile.gettempdir()).resolve())
            roots.extend(system_tmp / name for name in ("media-stage", "onebot-stream"))
            if not any(path.is_relative_to(base) and base.resolve() == base
                       and path.resolve(strict=True).is_relative_to(base) for base in roots):
                return ""
            size = path.stat().st_size
            if size > _CAPTION_BYTES:
                return ""
            source = path
        with PILImage.open(source, formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as image:
            # Pillow's JPEG opener also detects multi-picture (MPO) photographs.
            if image.width * image.height > 50_000_000:
                return ""
            image.seek(0)
            if image.format in ("JPEG", "PNG") and max(image.size) <= 1024 and size <= 10 * 1024**2:
                return value
            image.thumbnail((1024, 1024), PILImage.Resampling.LANCZOS)
            output = BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(output, "JPEG", quality=85)
            return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    except PILImage.UnidentifiedImageError:
        # Leave small provider-specific inline formats to the adapter.
        return value if value.startswith(("base64://", "data:image/")) and len(value) < 1024 * 1024 else ""
    except (OSError, ValueError, RuntimeError, PILImage.DecompressionBombError):
        return ""


class GroupCaptions:
    def __init__(self, context, config, *, usage_dir=None):
        self.context = context
        self.config = config
        self._usage_dir = usage_dir
        self._caption_cache: OrderedDict[_CaptionKey, tuple[float, str]] = OrderedDict()
        self._caption_flights: dict[object, _CaptionFlight] = {}
        self._slots = asyncio.Semaphore(_CAPTION_CONCURRENCY)
        self._closed = False
        self._caption_tasks: set[asyncio.Task[list[str]]] = set()
        self._caption_starts: deque[tuple[float, _GroupKey]] = deque()

    def prepare(self, event, cfg, parts, images):
        scope = (self.config.get("discussion") or {}).get("image_caption_group_ids", [])
        group_id = event.get_group_id()
        if self._closed or not isinstance(scope, list) or not (
            scope == ["*"]
            or event.unified_msg_origin in scope
            or (group_id and str(group_id) in scope)
        ):
            return GroupMessageRecord("".join(parts))
        record = GroupMessageRecord("".join(parts))
        task = asyncio.create_task(
            self._fill_captions(event, cfg, record, parts, images[:_CAPTION_IMAGES_PER_MESSAGE])
        )
        record.caption_task = task
        self._caption_tasks.add(task)
        def release(done):
            # The worker can be cancelled before its first instruction.
            record.caption_task = None
            self._caption_tasks.discard(done)
            if not done.cancelled() and (error := done.exception()):
                logger.warning("Group caption worker failed (%s)", type(error).__name__)

        task.add_done_callback(release)
        return record

    async def get_image_caption(
        self,
        event: AstrMessageEvent,
        image: Image,
        provider_id: str,
        prompt: str,
    ) -> str | None:
        """Reuse a scoped caption or admit one bounded provider request.

        Args:
            event: Group message containing the image.
            image: Incoming image component.
            provider_id: Configured group caption provider.
            prompt: Configured caption prompt.

        Returns:
            A successful caption, or None for unprocessed images.
        """
        if self._closed:
            return None
        image_url = image.url or image.file
        if not image_url:
            return None
        provider = self.context.get_provider_by_id(provider_id)
        if not isinstance(provider, Provider):
            return None

        model = provider.get_model()
        now = monotonic()
        identity = _caption_image_identity(event, image, image_url)
        key = None
        if identity is not None:
            key = (
                event.unified_msg_origin,
                provider_id,
                model,
                sha256(prompt.encode()).hexdigest(),
                identity,
            )
            cached = self._caption_cache.get(key)
            if cached is not None:
                expires, caption = cached
                if now < expires:
                    self._caption_cache.move_to_end(key)
                    return caption
                del self._caption_cache[key]

        flight_key = key if key is not None else object()
        flight = self._caption_flights.get(flight_key)
        if flight is not None and flight.waiters == 0:
            # A cancelled adapter may still be running. Keep its admission slot.
            if not flight.task.done():
                return None
            del self._caption_flights[flight_key]
            flight = None

        loop = asyncio.get_running_loop()
        if flight is None:
            # A platform group can have several UMOs when conversation isolation is on.
            group = (
                event.get_platform_id(),
                str(event.get_group_id() or event.unified_msg_origin),
            )
            flights = self._caption_flights.values()
            lanes = [item.lane for item in flights if item.group == group]
            if len(lanes) >= 3 or len(flights) >= 3 * _CAPTION_CONCURRENCY:
                return None
            while (
                self._caption_starts
                and self._caption_starts[0][0] <= now - _CAPTION_WINDOW_SECONDS
            ):
                self._caption_starts.popleft()
            if (
                len(self._caption_starts) >= _CAPTION_TOTAL_STARTS
                or sum(
                    group == started_group for _, started_group in self._caption_starts
                )
                >= _CAPTION_GROUP_STARTS
            ):
                return None

            self._caption_starts.append((now, group))
            lane = lanes[0] if lanes else asyncio.Lock()
            deadline = loop.time() + _CAPTION_TIMEOUT

            async def run():
                async with lane, self._slots:
                    if loop.time() < deadline:
                        return await self._request_caption(provider, model, image_url, prompt)
                return None

            task = asyncio.create_task(run())
            flight = self._caption_flights[flight_key] = _CaptionFlight(task, group, deadline, lane)

            def release(_task: asyncio.Task) -> None:
                # Release an orphan even if the task was cancelled before it ran.
                if (
                    flight.waiters == 0
                    and self._caption_flights.get(flight_key) is flight
                ):
                    del self._caption_flights[flight_key]

            task.add_done_callback(release)

        flight.waiters += 1
        try:
            # Waiting has a hard deadline even when an adapter ignores cancellation.
            done, _ = await asyncio.wait(
                {flight.task}, timeout=max(0, flight.deadline - loop.time())
            )
            if not done or loop.time() >= flight.deadline:
                logger.warning("Group image caption timed out after %ss", _CAPTION_TIMEOUT)
                return None
            caption = flight.task.result()
            if (
                caption is not None
                and key is not None
                and key not in self._caption_cache
            ):
                self._caption_cache[key] = (monotonic() + _CAPTION_CACHE_TTL, caption)
                while len(self._caption_cache) > _CAPTION_CACHE_SIZE:
                    self._caption_cache.popitem(last=False)
            return caption
        finally:
            flight.waiters -= 1
            if flight.waiters == 0:
                if flight.task.done():
                    del self._caption_flights[flight_key]
                elif not flight.task.cancelling():
                    flight.task.cancel()

    async def _request_caption(
        self,
        provider: Provider,
        model: str,
        image_url: str,
        prompt: str,
    ) -> str | None:
        """Validate one shared provider response."""
        options = {}
        if getattr(type(provider), "supports_required_image", False):
            options["require_image"] = True
        try:
            image_url = await asyncio.to_thread(_caption_input, image_url)
            if not image_url:
                return None
            if is_codex_gateway(provider) and getattr(provider, "client", None) is not None:
                prepare = getattr(provider, "_prepare_chat_payload", None)
                if callable(prepare):
                    payloads, context_query = await prepare(prompt, [image_url], model=model)
                    if options.get("require_image") and callable(getattr(provider, "_require_current_image", None)):
                        provider._require_current_image(context_query)
                    messages = payloads["messages"]
                    req_model = payloads.get("model") or model
                else:
                    messages = [{"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ]}]
                    req_model = model
                client = provider.client
                if isinstance(client, AsyncOpenAI) and client.max_retries:
                    client = client.with_options(max_retries=0)
                completion = await client.chat.completions.create(
                    model=req_model,
                    messages=messages,
                    timeout=_CAPTION_TIMEOUT,
                    extra_body={"codex_lane": "surf", "reasoning_effort": "low", "service_tier": "default"},
                )
                record_usage("GROUP_IMAGE_CAPTION", completion, provider=provider, model=req_model,
                             directory=self._usage_dir)
                choices = getattr(completion, "choices", None) or ()
                message = getattr(choices[0], "message", None) if isinstance(choices, (list, tuple)) and choices else None
                text = getattr(message, "content", None)
            else:
                response = await provider.text_chat(
                    prompt=prompt,
                    model=model,
                    session_id=uuid.uuid4().hex,
                    image_urls=[image_url],
                    persist=False,
                    request_max_retries=1,
                    **options,
                )
                if response.role != "assistant":
                    return None
                text = response.completion_text
        except Exception as exc:
            logger.warning("Group image caption failed: %s", type(exc).__name__)
            return None

        text = _extract_content_text(text).strip()
        if not text:
            return None
        return text[:_CAPTION_MAX_LENGTH]

    async def _fill_captions(self, event, cfg, record, parts, images) -> list[str]:
        """Backfill the record in component order."""
        # The main reply can share the caption provider's serialized lane.
        if current_message_event.get() is event:
            await event.wait_for_execution_end()
        captions = []
        for index, image in images:
            try:
                caption = await self.get_image_caption(
                    event,
                    image,
                    cfg["image_caption_provider_id"],
                    cfg["image_caption_prompt"],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Group image caption failed: %s", type(exc).__name__)
                continue
            if caption:
                parts[index] = f" [Image: {caption}]"
                captions.append(caption)
                record.caption_count = len(captions)
                record.text = "".join(parts)
        return captions

    async def terminate(self) -> None:
        """Cancel and reap caption workers and their provider requests."""
        self._closed = True
        tasks = {
            *self._caption_tasks,
            *(flight.task for flight in self._caption_flights.values()),
        }
        for grace in (0.35, 1.0):
            if not tasks:
                return
            for task in tasks:
                task.cancel()
            done, tasks = await asyncio.wait(tasks, timeout=grace)
            await asyncio.gather(*done, return_exceptions=True)
        if tasks:
            logger.warning("Group caption adapter ignored cancellation (%d)", len(tasks))


def _extract_content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            elif getattr(item, "type", None) == "text" and isinstance(getattr(item, "text", None), str):
                parts.append(item.text)
        return "".join(parts)
    return ""


def _caption_image_identity(
    event: AstrMessageEvent, image: Image, image_url: str
) -> str | None:
    """Identify image contents or an immutable incoming message attachment.

    Args:
        event: Incoming platform group event.
        image: Image component carrying the OneBot file name when available.
        image_url: Image reference passed to the provider.

    Returns:
        An image fingerprint, or None for mutable local and unidentified inputs.
    """
    if image_url.startswith(("base64://", "data:image/")):
        return "inline:" + sha256(image_url.encode()).hexdigest()
    if not image_url.startswith(("https://", "http://")):
        return None

    # OneBot's QQ CDN file name contains the content digest, while rkey can rotate.
    if (
        event.get_platform_name() == "aiocqhttp"
        and urlsplit(image_url).hostname in _QQ_IMAGE_HOSTS
        and (match := _QQ_IMAGE_FILE.fullmatch(image.file or ""))
    ):
        return "qq:" + match.group(1).lower()

    # Other URLs may change content, so only reuse them for this platform message.
    message_id = getattr(event.message_obj, "message_id", None)
    if isinstance(message_id, (str, int)) and message_id:
        return "message:" + sha256(f"{message_id}\n{image_url}".encode()).hexdigest()
    return None


