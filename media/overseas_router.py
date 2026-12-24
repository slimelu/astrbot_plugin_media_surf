"""Public link routing and a single opt-in AstrBot tool entry point."""
import asyncio
import re
from urllib.parse import parse_qs, urlsplit

from . import overseas_posts as posts, overseas_video as video
from .activity import observed
from .access.control import is_allowed
from .core.config import platform_enabled
from .core.tasks import finish_thread
from .daily_brief_web import compact
from .parsing.message_router import event_sources
from .overseas_http import ERRORS, MIB, Restricted, configured_proxy, get, target

HOSTS = ("youtube.com", "youtu.be", "x.com", "twitter.com", "t.co", "tiktok.com", "reddit.com", "redd.it")


def identify(url):
    """Return platform, canonical URL, content ID. Empty ID means a short link."""
    try:
        if not isinstance(url, str) or len(url) > 2048:
            return None
        target(url, HOSTS)
        parts = urlsplit(url)
        host, path = parts.hostname, parts.path.rstrip("/")
        if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
            if host == "youtu.be":
                code = path[1:]
            elif path == "/watch":
                code, = parse_qs(parts.query, max_num_fields=40).get("v", [])
            elif path.startswith("/shorts/"):
                code = path[8:]
            else:
                return None
            if re.fullmatch(r"[\w-]{11}", code, re.ASCII):
                return "youtube", "https://www.youtube.com/watch?v=" + code, code
        if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}:
            match = re.fullmatch(r"/(\w{1,15}|i/web)/status/([0-9]{1,20})(?:/(?:photo|video)/[1-4])?", path, re.ASCII)
            if match:
                user, code = match.groups()
                return "x", f"https://x.com/{user}/status/{code}", code
        if host in {"reddit.com", "www.reddit.com", "old.reddit.com", "m.reddit.com", "redd.it"}:
            prefix = "/" if host == "redd.it" else r"/(?:r/\w{1,32}/)?comments/"
            match = re.fullmatch(prefix + r"([a-z0-9]{3,12})(?:/[^/]+)?", path, re.ASCII)
            if match:
                code = match[1]
                return "reddit", f"https://www.reddit.com/comments/{code}/", code
        if host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
            if match := re.fullmatch(r"/@[\w.]{1,32}/video/([0-9]{10,22})", path, re.ASCII):
                return "tiktok", "https://www.tiktok.com" + path, match[1]
            if re.fullmatch(r"/t/[\w-]{3,40}", path, re.ASCII):
                return "tiktok", "https://www.tiktok.com" + path + "/", ""
        if host in {"t.co", "vt.tiktok.com", "vm.tiktok.com"} and re.fullmatch(r"/[\w-]{1,40}", path, re.ASCII):
            if host == "t.co":
                return "x", "https://t.co" + path, ""
            return "tiktok", "https://" + host + path + "/", ""
    except ValueError:
        pass
    return None


def shares(sources):
    return {link for source in sources if (link := identify(source))}


async def resolve(url):
    link = identify(url)
    for _ in range(4):
        if not link:
            break
        platform, url, code = link
        if code:
            return link
        dest = await get(url, (urlsplit(url).hostname,), redirect=True)
        link = identify(dest)
        if link and link[0] != platform:
            break
    raise ValueError("unsupported link")


async def read(url, *, force_visual=False, pipeline=None, event=None, audio=True, visual=True, native=False, direct=True):
    record = dict(platform="", basis="unavailable", url="", text="", images=[], metadata=[])
    try:
        from .native_video import NATIVE_TIMEOUT
        async with asyncio.timeout(240 + (NATIVE_TIMEOUT if native else 0)) as deadline:
            platform, url, code = await resolve(url)
            record.update(platform=platform, url=url, source_key=f"{platform}:{code}")
            if platform in ("x", "reddit"):
                if platform == "x":
                    user = urlsplit(url).path.split("/")[1]
                    post = await posts.x_post(user, code)
                else:
                    post = await posts.reddit_post(code)
                stream = post.pop("video")
                record.update(post)
                if not stream:
                    return record
                record["video_post"] = True
                selected = [(stream, False)]
            else:
                info = await video.metadata(platform, url)
                if str(info.get("id")) != code:
                    raise ValueError("video mismatch")
                record.update(title=compact(info.get("title"), 300), author=compact(info.get("uploader"), 100),
                              note_body=compact(info.get("description"), 1500), basis="note_only", duration=info.get("duration"))
                if platform == "youtube":
                    text, source = await video.captions(info)
                    if text:
                        record.update(basis="platform_subtitle", text=text, metadata=[source],
                                      duration=info.get("duration"), segments=info.get("_timed_captions", []))
                        if not native and (not visual or (not force_visual and source.startswith("官方字幕"))):
                            return record
                        audio = audio and native
                selected = video.streams(info, platform)
            from .video_routes import joint_deadline
            from .video_ack import video_metadata
            token = joint_deadline.set(deadline.when())
            try:
                with video_metadata(title=record.get("title"), author=record.get("author"),
                                    description=record.get("note_body"), duration=record.get("duration")):
                    result = await video.evidence(platform, selected, pipeline, event, source_key=url,
                                                  audio=audio, visual=visual, native=native, direct=direct)
            finally:
                joint_deadline.reset(token)
            if board := result.get("board"):
                record["board"] = board
            if speech := result.get("transcript"):
                if record["basis"] == "note_only":
                    record.update(basis="video_asr", text=speech[:10000])
                else:
                    record["text"] += "\n音轨转写\n" + speech[:6000]
            if joint := result.get("text"):
                record["metadata"].append("音画解读\n" + joint[:3000])
            if result.get("transcript") and not record.get("segments") and result.get("duration"):
                from .video_routes import timed_segments
                record.update(duration=result["duration"], segments=timed_segments(result["transcript"], result["duration"]))
            if result.get("ref"):
                record["video_ref"] = result["ref"]
            if result.get("route") == "native_inspect":
                record.update(sender_only=True, native_summary=joint)
            if joint:
                record.update(video_observation=joint, video_post=True)
                if record["basis"] == "note_only":
                    record.update(basis="visual_only", text=joint)
            if not (board or speech or joint):
                record["metadata"].append("未取得视频音画")
            elif not (board or joint):
                record["metadata"].append("未取得视频画面")
    except Exception as exc:
        record["metadata"].append("访问受限" if isinstance(exc, Restricted) else "未取得完整公开资料")
    return record


async def read_overseas(services, event, url, force_visual=False):
    if not platform_enabled(services.config, (identify(url) or ("",))[0]):
        return "该平台已在解析设置中停用。"
    token = configured_proxy.set(getattr(services.config, "fallback_proxy", ""))
    try:
        return await _read_overseas(services, event, url, force_visual)
    finally:
        configured_proxy.reset(token)


async def _read_overseas(services, event, url, force_visual):
    umo = getattr(event, "unified_msg_origin", "")
    if not umo or not is_allowed(umo, config=services.config):
        return "当前会话没有访问权限。"
    from mcp.types import CallToolResult, TextContent
    from .tools.native_tool_image import image_content, supports_tool_images
    from .video_routes import VideoPipeline, mark_video_turn, protect_video_reply

    current = shares(event_sources(event, include_reply=False))
    if not current:
        current = shares(event_sources(event))
    if current and identify(url) not in current:
        return "未取得公开内容。请检查链接或访问限制。"
    scope = await services.discussion.scope_for_event(event)
    if not scope:
        return "当前会话尚未就绪。"
    context = services.astrbot_context
    current = getattr(context, "get_using_provider", None)
    provider = current(umo) if callable(current) else None
    from .native_video import requested
    native = bool(requested(event, services.config) and url in event_sources(event))
    images = not native and supports_tool_images(provider)
    pipeline = VideoPipeline(context, cache=services.video_cache, config=lambda: services.config)
    site = (identify(url) or ("",))[0]
    record = await observed(services, site, "overseas_read", read(url, force_visual=force_visual, pipeline=pipeline, event=event,
                        audio=services.config.discussion_allow_audio_asr,
                        visual=services.config.enable_video_visual_understanding,
                        native=native, direct=images))
    if record["basis"] == "unavailable":
        return "未取得公开内容。请检查链接或访问限制。"
    attachments = []
    board = record.pop("board", b"")
    if board and images:
        if part := await finish_thread(image_content, board):
            attachments.append(part)
            record["metadata"].append("附视频故事板")
        else:
            record["metadata"].append("故事板无法附加")
    board_count = len(attachments)
    if images:
        for link in record["images"]:
            try:
                data = await get(link, posts.PHOTOS, 5*MIB)
                if part := await finish_thread(image_content, data):
                    attachments.append(part)
            except Restricted:
                break
            except ERRORS:
                continue
    if record["images"]:
        record["metadata"].append(f"本次附配图 {len(attachments) - board_count} 张")
    if not await services.discussion.still_current(event, scope, umo, [record], is_allowed):
        return "会话已切换，请重新读取。"
    if board or record.get("video_post") or record["platform"] in ("youtube", "tiktok"):
        mark_video_turn(event)
        protect_video_reply(event)
    if record.get("text") and (record.get("video_post") or record["platform"] in ("youtube", "tiktok")):
        record["validation_version"] = 1
        await services.discussion.remember(scope, dict(record, images=[]), sender_id=services.discussion.sender_id(event),
                                           turn_order=services.discussion.turn_order(event))
        if not await services.discussion.still_current(event, scope, umo, [record], is_allowed):
            return "会话已切换，请重新读取。"
    text = services.discussion.render_records([record], umo=umo)
    if attachments:
        return CallToolResult(content=[TextContent(type="text", text=text), *attachments])
    return text
