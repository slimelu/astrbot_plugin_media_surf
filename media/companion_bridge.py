"""Adapt companion video attachments and forward records to Media Surf."""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname
from uuid import uuid4

from .access.control import is_auto_read_allowed
from .core.host_bridge import find_star
from .core.tasks import finish_thread
from .public_http import anonymous_session, bounded_chunks, public_target
from .video_routes import MAX_VIDEO_BYTES, VideoPipeline, render_evidence, strip_video_media

logger = logging.getLogger(__name__)
_services = None
_WECHAT_PLATFORMS = {"wechat", "wechat_lab"}
_RENDERED_VIDEO = {"native_summary", "sampled_frames", "native_and_sampled", "external_summary"}
_ANALYZER_EXTRA = "_companion_forward_video_analyzer"
_UPGRADE_ATTEMPTED_EXTRA = "_companion_forward_video_upgrade_attempted"
FORWARD_VIDEO_TIMEOUT_SECONDS = 150.0
VIDEO_PLACEHOLDER = "[视频]"


def bind_services(services):
    global _services
    _services = services


def unbind_services(services):
    global _services
    if _services is services:
        _services = None


def share_card_text(components):
    services = _services
    if services is None or not services.config.enable_card_unpacker:
        return ""
    try:
        from .parsing import card_unpacker
    except ImportError:
        return ""
    urls, titles = card_unpacker.filter_cards(*card_unpacker.collect_components(components), services.config)
    return card_unpacker.render(urls, titles, services.config) if urls else ""


def cached_forward_nodes(event, forward_id):
    if _services is None or not _services.config.enable_card_unpacker:
        return None
    try:
        from .parsing import card_unpacker
    except ImportError:
        return None
    return card_unpacker.forward_nodes(event, forward_id)


def _platform(event):
    getter = getattr(event, "get_platform_id", None)
    platform = getter() if callable(getter) else getattr(getattr(event, "platform_meta", None), "id", "")
    return str(platform or "").lower()


def _video_enabled(services):
    return (services is not None and getattr(services.config, "enable_native_video_read", True)
            and (services.config.enable_video_visual_understanding or services.config.discussion_allow_audio_asr))


def wechat_video_path(event, value, *, quoted=False):
    """Check a direct or quoted attachment attested by this bridge event."""
    if _platform(event) not in _WECHAT_PLATFORMS:
        return None
    envelope = getattr(getattr(event, "message_obj", None), "raw_message", None)
    key = "wx_reply_video" if quoted else "wx_video"
    proof = envelope.get(key) if isinstance(envelope, Mapping) else None
    paths = proof.get("paths") if isinstance(proof, Mapping) else None
    if not isinstance(paths, (tuple, list)):
        return None
    raw = str(value)
    try:
        if raw.lower().startswith("file:"):
            parsed = urlsplit(raw)
            if parsed.netloc or parsed.query or parsed.fragment:
                return None
            raw = url2pathname(parsed.path)
            # Python 3.12's Windows URL converter expects a drive without a leading slash.
            if re.match(r"^[/\\\\][a-zA-Z]:", raw):
                raw = raw[1:]
        source = Path(raw)
        if (not source.is_absolute() or source.drive.startswith(("\\\\", "//")) or ".." in source.parts
                or source not in [Path(item) for item in paths if isinstance(item, str)]):
            return None
        path = source.resolve(strict=True)
        if (source != path or not path.is_file() or path.suffix.lower() != ".mp4"
                or len(path.parts) < 6
                or tuple(part.lower() for part in path.parts[-4:-2]) != ("msg", "video")
                or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", path.parent.name)):
            return None
        account = path.parents[3]
        home = Path.home()
        roots = (home / "Documents/xwechat_files", home / "xwechat_files")
        if (account.name.startswith("wxid_") and (account / "db_storage").is_dir()
                and any(account.parent == root.resolve() for root in roots)):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


async def _read_wechat_video(path, maximum_bytes):
    def read():
        with path.open("rb") as handle:
            return handle.read(maximum_bytes + 1)

    from companion_v2.execution.models import TaskError

    try:
        content = await asyncio.to_thread(read)
    except OSError:
        raise TaskError("host_video_fetch_failed", "video attachment could not be read") from None
    if not 0 < len(content) <= maximum_bytes:
        raise TaskError("host_video_limit", "video exceeds its intake byte budget")
    return content


def _video_pipeline(services):
    return VideoPipeline(services.astrbot_context, cache=services.video_cache, config=lambda: services.config)


def _host_locator(part, *, forwarded):
    """Forward nodes may only supply public URLs. Limit local files to host-owned attachments."""
    from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

    for field in ("url", "path", "file"):
        value = part.get(field) if isinstance(part, Mapping) else getattr(part, field, None)
        if not isinstance(value, str) or not value or len(value) > 16384:
            continue
        try:
            if value.startswith(("https://", "http://")):
                public_target(value)
                return value
            if forwarded or isinstance(part, Mapping) or field == "url":
                continue
            path = Path(value)
            if (path.is_absolute() and not value.startswith(("\\", "//"))
                    and path.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi"}
                    and path.parent == Path(get_astrbot_temp_path()).resolve()
                    and path.resolve(strict=True) == path and path.is_file()
                    and 0 < path.stat().st_size <= MAX_VIDEO_BYTES):
                return path
        except (OSError, ValueError, RuntimeError):
            continue
    return None


async def _fetch_public_video(locator, *, maximum_bytes):
    async with anonymous_session().get(public_target(locator), allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError("video unavailable")
        data = bytearray()
        async for chunk in bounded_chunks(response, maximum_bytes):
            data.extend(chunk)
        return data


def _host_allowed(services, event):
    origin = getattr(event, "unified_msg_origin", "")
    return (origin and _video_enabled(services) and is_auto_read_allowed(origin, config=services.config)
            and not getattr(event, "_media_surf_companion_video", False))


async def prepare_host_videos(services, event):
    """Let stock AstrBot see forward-only turns before its empty-message check."""
    from .parsing.card_unpacker import event_videos

    if not _host_allowed(services, event):
        return
    direct, forwarded = await event_videos(event, services.config)
    if not (direct or forwarded) or await find_star(services.astrbot_context, "astrbot_plugin_private_companion"):
        return
    sources = {}
    for is_forward, parts, limit in ((False, direct, 2), (True, forwarded, services.config.forward_video_limit)):
        count = 0
        for part in parts:
            locator = _host_locator(part, forwarded=is_forward)
            if locator and locator not in sources:
                sources[locator] = is_forward
                count += 1
                if count >= limit:
                    break
    if not sources:
        return
    event._media_surf_host_videos = sources
    if not str(getattr(event, "message_str", "") or "").strip():
        event.message_str = VIDEO_PLACEHOLDER
        event.message_obj.message_str = VIDEO_PLACEHOLDER


async def attach_host_videos(services, event, request):
    """Run the existing evidence pipeline only for an awakened, allowed host request."""
    from astrbot.core.agent.message import TextPart

    sources = getattr(event, "_media_surf_host_videos", None)
    if not sources or not _host_allowed(services, event):
        return
    event._media_surf_host_videos = None
    origin = event.unified_msg_origin
    parts = request.extra_user_content_parts
    if False in sources.values():
        parts[:] = [p for p in parts if not getattr(p, "text", "").startswith("[Video Attachment: ")]
    async with asyncio.timeout(services.config.processing_timeout):
        for locator, forwarded in sources.items():
            if not _host_allowed(services, event) or origin != event.unified_msg_origin:
                break
            if forwarded and not services.config.enable_forward_video:
                continue
            title = "合并转发视频" if forwarded else "聊天视频"
            try:
                if isinstance(locator, Path):
                    started = time.monotonic()
                    result = await _video_pipeline(services).describe(
                        locator, event=event, allow_visual=services.config.enable_video_visual_understanding,
                        allow_audio=services.config.discussion_allow_audio_asr, max_chars=2400,
                    )
                    _record_media(services, event, title, result, started)
                    evidence = render_evidence(result)
                else:
                    evidence = await _read_forward_video(services, event, locator, _fetch_public_video,
                                                         forwarded=forwarded)
            except Exception as error:
                logger.info("Host video unavailable (%s)", type(error).__name__)
                continue
            if evidence and _host_allowed(services, event) and origin == event.unified_msg_origin:
                parts.append(TextPart(text=f"[{title}资料]\n{evidence}").mark_as_temp())


def _record_media(services, event, title, result, started_at, *, detail=False):
    recorder = getattr(services, "record_media", None)
    if callable(recorder) and (result.get("text") or result.get("transcript")):
        route = result.get("route", "metadata")
        recorder("video", "wechat" if _platform(event) in _WECHAT_PLATFORMS else "qq", title,
                 route, started_at, reference=result.get("ref") or "", cache_hit=result.get("cache_hit", False))


async def _describe_forward_video(event, locator):
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.loader import (
        fetch_placeholder_ref_video_bytes,
    )

    services = _services
    if not _video_enabled(services) or not services.config.enable_forward_video:
        return ""
    tracked = getattr(services, "run_foreground", None)
    if tracked is not None:
        return await tracked(_read_forward_video, services, event, locator, fetch_placeholder_ref_video_bytes, default="")
    return await _read_forward_video(services, event, locator, fetch_placeholder_ref_video_bytes)


async def _read_forward_video(services, event, locator, fetch, *, forwarded=True):
    started_at = time.monotonic()
    pipeline = _video_pipeline(services)
    options = {"event": event, "allow_visual": services.config.enable_video_visual_understanding,
               "allow_audio": services.config.discussion_allow_audio_asr}
    parsed = urlsplit(locator)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        return ""

    @asynccontextmanager
    async def load():
        content = await fetch(locator, maximum_bytes=MAX_VIDEO_BYTES)
        if not 0 < len(content) <= MAX_VIDEO_BYTES:
            yield None, None, None
            return
        with tempfile.TemporaryDirectory(prefix="astrbot-forward-video-") as work:
            path = Path(work) / "video.mp4"
            await finish_thread(path.write_bytes, content)
            yield path, None, None

    # Keep the full verified locator distinct from public platform aliases.
    key = "forward:" + sha256(locator.encode()).hexdigest()
    result = await pipeline.describe(None, source_key=key, load=load, **options)
    if not (result.get("text") or result.get("transcript")):
        return ""
    _record_media(services, event, "合并转发视频" if forwarded else "聊天视频", result, started_at)
    if not forwarded:
        return render_evidence(result)[:2400]
    return render_evidence({**result, "text": result.get("text", "")[:135],
                            "transcript": result.get("transcript", "")[:76]})


def set_forward_video_analyzer(event, analyzer):
    setter = getattr(event, "set_extra", None)
    if callable(setter):
        setter(_ANALYZER_EXTRA, analyzer)


def enable_forward_media(event):
    if _video_enabled(_services) and _services.config.enable_forward_video and _services.config.forward_video_limit:
        async def analyze(locator):
            return await _describe_forward_video(event, locator)

        set_forward_video_analyzer(event, analyze)


def needs_forward_video_upgrade(event, cached):
    if cached is None or cached.get("source") == "private_companion":
        return False
    getter = getattr(event, "get_extra", None)
    if not callable(getter) or not callable(getter(_ANALYZER_EXTRA)) or getter(_UPGRADE_ATTEMPTED_EXTRA):
        return False
    return VIDEO_PLACEHOLDER in str(cached.get("combined_text") or "") or any(
        isinstance(card, Mapping) and VIDEO_PLACEHOLDER in str(card.get("summary_text") or "")
        for card in cached.get("cards", ())
    )


def mark_forward_video_upgrade(event):
    event.set_extra(_UPGRADE_ATTEMPTED_EXTRA, True)


def _forward_video_locator(value):
    from companion_v2.execution.models import TaskError
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.media import public_url

    try:
        return public_url(value)
    except TaskError:
        return ""


class ForwardVideos:
    """Collect per-record video locations and resolve them within a bounded time."""

    def __init__(self, event):
        getter = getattr(event, "get_extra", None)
        self.analyzer = getter(_ANALYZER_EXTRA) if callable(getter) else None
        self.limit = _services.config.forward_video_limit if _services is not None else 2
        self.markers = {}
        self.descriptions = {}

    def record(self, *candidates):
        if callable(self.analyzer) and len(self.markers) < self.limit:
            for value in candidates:
                if isinstance(value, str) and (locator := _forward_video_locator(value)):
                    marker = f"<video-{uuid4().hex}>"
                    self.markers[marker] = locator
                    return marker
        return VIDEO_PLACEHOLDER

    def has_marker(self, text):
        return any(marker in text for marker in self.markers)

    async def describe(self):
        if not self.markers:
            return False

        async def describe_one(locator):
            try:
                response = await asyncio.wait_for(self.analyzer(locator), FORWARD_VIDEO_TIMEOUT_SECONDS)
                summary = " ".join(str(response or "").split())[:260]
            except Exception:
                summary = ""
            return f"[视频：{summary}]" if summary else VIDEO_PLACEHOLDER

        values = await asyncio.gather(*(describe_one(locator) for locator in self.markers.values()))
        self.descriptions = dict(zip(self.markers, values))
        return any(description != VIDEO_PLACEHOLDER for description in values)

    def render(self, text):
        for marker, description in self.descriptions.items():
            text = text.replace(marker, description)
        return text


def _video_settings(staging, context):
    application = getattr(getattr(staging, "session", None), "application", None)
    reader = getattr(application, "reply_settings", None)
    if reader is None:
        return {}
    try:
        return dict(reader.capture(context, staging.now())["settings"])
    except Exception as error:
        logger.warning("Companion video settings unavailable (%s)", type(error).__name__)
        return {}


async def _attach_evidence(services, event, request, originals, settings, question, fetch_errors):
    from astrbot.core.agent.message import TextPart
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_perception import (
        neutralize_video_placeholder,
    )

    parts = getattr(request, "extra_user_content_parts", None)
    if not isinstance(parts, list):
        return
    pipeline = _video_pipeline(services)
    message_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
    for number, content, suffix, placeholder in originals:
        started_at = time.monotonic()
        detail = bool(getattr(placeholder, "quoted", False))
        try:
            result = await pipeline.from_bytes(
                content, suffix, event=event, allow_visual=services.config.enable_video_visual_understanding,
                question=question, detail=detail, alias=message_id if len(originals) == 1 and not fetch_errors else "",
                allow_audio=services.config.discussion_allow_audio_asr,
                max_duration=settings.get("video_understanding_max_duration_seconds", 120),
                allow_truncate=settings.get("video_understanding_oversize_action") != "reject",
                max_chars=settings.get("video_understanding_max_chars", 2400),
            )
        except Exception as error:
            logger.info("Companion video analysis unavailable (%s)", type(error).__name__)
            result = {}
        if result.get("text") or result.get("transcript"):
            evidence = render_evidence(result)
            parts.append(TextPart(text=(
                f"<companion_video_native_summary>视频 {number} 的音画资料\n"
                f"{evidence}\n</companion_video_native_summary>"
            )).mark_as_temp())
            if placeholder is not None:
                neutralize_video_placeholder(placeholder.part, "[视频内容已由陪伴提取，请参考音画资料。]")
            _record_media(services, event, "引用视频" if detail else "来聊视频", result, started_at, detail=detail)
        else:
            fetch_errors.append((number, placeholder, "未能识别可用音画。"))
    for number, placeholder, reason in fetch_errors:
        parts.append(TextPart(text=f"<companion_video_notice>视频 {number}：{reason}</companion_video_notice>").mark_as_temp())
        if placeholder is not None:
            neutralize_video_placeholder(placeholder.part, f"[视频暂无法读取：{reason}]")


async def _request_video_sources(event, placeholders):
    from companion_v2.conversation.media.video.models import MAX_VIDEOS
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.fusion import MAX_CORE_VIDEO_DOWNLOAD_BYTES
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.loader import (
        fetch_placeholder_ref_video_bytes, read_host_resolved_video_bytes,
    )
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.openai_compat_video import sanitize_video_error

    budget = MAX_CORE_VIDEO_DOWNLOAD_BYTES
    originals, failures = [], []
    for number, item in enumerate(placeholders[:MAX_VIDEOS], 1):
        try:
            parsed_name = item.name or (urlsplit(item.value).path if "://" in item.value else item.value)
            suffix = (Path(parsed_name).suffix or ".mp4").lower()
            is_file_uri = item.value.lower().startswith("file:")
            path = wechat_video_path(event, item.value, quoted=item.quoted) if (
                item.location == "path" or is_file_uri
            ) else None
            if path is not None:
                raw = await _read_wechat_video(path, budget)
            elif is_file_uri:
                raise ValueError("unverified local video attachment")
            elif item.location == "path":
                raw = await read_host_resolved_video_bytes(item.value, maximum_bytes=budget)
            else:
                raw = await fetch_placeholder_ref_video_bytes(item.value, maximum_bytes=budget)
            originals.append((number, raw, suffix, item))
        except Exception as error:
            logger.warning("Companion video attachment unavailable (%s)", type(error).__name__)
            failures.append((number, item, sanitize_video_error(error)))
    return originals, failures


async def _carried_video_sources(context):
    from companion_v2.conversation.media.video.models import MAX_VIDEOS
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_video_sources import key_from_context, take
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.fusion import MAX_CORE_VIDEO_DOWNLOAD_BYTES
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.loader import fetch_native_video_bytes
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.video.openai_compat_video import sanitize_video_error

    originals, failures = [], []
    for number, locator in enumerate(take(key_from_context(context))[:MAX_VIDEOS], 1):
        try:
            content = await fetch_native_video_bytes(locator, maximum_bytes=MAX_CORE_VIDEO_DOWNLOAD_BYTES)
            originals.append((number, content, ".mp4", None))
        except Exception as error:
            logger.warning("Companion carried video unavailable (%s)", type(error).__name__)
            failures.append((number, None, sanitize_video_error(error)))
    return originals, failures


async def attach_request_videos(staging, event, request, *, extra_key):
    event._media_surf_companion_video = True
    strip_video_media(request)
    services = _services
    tracked = getattr(services, "run_foreground", None)
    if tracked is not None:
        return await tracked(_attach_request_videos, services, staging, event, request, extra_key)
    return await _attach_request_videos(services, staging, event, request, extra_key)


async def _attach_request_videos(services, staging, event, request, extra_key):
    from companion_v2.conversation.media.understanding import media_scope_enabled
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_perception import (
        extract_video_question, neutralize_video_placeholder, video_placeholders, video_request_state,
    )

    placeholders = video_placeholders(request)
    for item in placeholders:
        neutralize_video_placeholder(item.part, VIDEO_PLACEHOLDER)
    if not _video_enabled(services):
        return

    state = event.get_extra(extra_key)
    prepared = state.get("prepared") if isinstance(state, Mapping) else None
    context = prepared.get("context") if isinstance(prepared, Mapping) else None
    scope = getattr(context, "scope", None)
    kind = getattr(getattr(scope, "kind", None), "value", None)
    if kind not in ("private", "group"):
        return

    settings = _video_settings(staging, context)
    if settings.get("video_understanding_enabled") is not True or not media_scope_enabled(
            settings, "video_understanding", scope):
        return

    if not settings.get("video_understanding_quoted_enabled", True):
        placeholders = tuple(item for item in placeholders if not item.quoted)
    question = extract_video_question(event, request, prepared)
    if video_request_state(request) not in _RENDERED_VIDEO:
        try:
            originals, failures = await _request_video_sources(event, placeholders)
            if originals or failures:
                await _attach_evidence(services, event, request, originals, settings, question, failures)
        except Exception as error:
            logger.warning("Companion current video unavailable (%s)", type(error).__name__)

    if kind != "group":
        return
    if video_request_state(request) in _RENDERED_VIDEO:
        from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_video_sources import (
            key_from_context, take,
        )

        take(key_from_context(context))
        return
    try:
        originals, failures = await _carried_video_sources(context)
        if originals or failures:
            await _attach_evidence(services, event, request, originals, settings, question, failures)
    except Exception as error:
        logger.warning("Companion carried video unavailable (%s)", type(error).__name__)
