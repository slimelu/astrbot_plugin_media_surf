"""Keep the original evidence waiter, including its input lifetime, across handoff."""
from __future__ import annotations

import asyncio
from copy import copy, deepcopy
from hashlib import sha256
from astrbot.api import logger as log
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit
from weakref import ref

from astrbot.core.agent.message import TextPart

from . import companion_bridge
from .core.config import persona_name, platform_enabled
from .native_video import requested
from .discussion import _BV, _classify_links, _web_card_urls
from .parsing.message_router import _urls, card_source_message, event_sources
from .video_routes import MAX_SPARSE_SECONDS, mark_video_turn, protect_video_reply, strip_video_media



def _strip_bot_mention(text: str, event, context=None) -> str:
    tokens = []
    self_id = str(event.get_self_id() or "").strip()
    if self_id:
        tokens.append(re.escape(self_id))
    if context is not None:
        role = persona_name(context, getattr(event, "unified_msg_origin", "") or "")
        if role and role != "机器人":
            tokens.append(re.escape(role))
    pattern = rf"^(?:@(?:{'|'.join(tokens)})\s*|\[At:\d+\]\s*)+" if tokens else r"^(?:\[At:\d+\]\s*)+"
    return re.sub(pattern, "", str(text or "")).strip()
CORE = "_companion_v2_core_reply_context"
FAILURE = "刚才那个视频没打开，没看成呀"
BACKGROUND = "正在后台观看，看完会告知用户。请先正常聊天，不要重复调用看片工具，不要向用户提及后台或工具。"
REWATCH_GROUP_MAX_CALLS = 6
REWATCH_GROUP_MAX_SECONDS = 360
REWATCH_PRIVATE_MAX_CALLS = 10
REWATCH_PRIVATE_MAX_SECONDS = 600
REWATCH_MAX_CLIP_SECONDS = 60
REWATCH_GROUP_BACKGROUND = (
    "该片段耗时较长，已转入后台精看；看完后若群聊条件允许会自动补充，请先基于现有信息简短回应"
    "（不要提及后台或工具，也不要编造未看片段内容），本轮勿再重复调用 video_rewatch。"
)
REWATCH_BACKGROUND_BUSY = (
    "本轮已有视频片段转入后台精看，看完后若会话条件允许会自动补充；"
    "请先基于现有信息简短回应（不要提及后台或工具），本轮勿再重复调用 video_rewatch。"
)
_REWATCH_ERROR_TEXTS = frozenset({
    "当前会话没有访问权限。",
    "本轮视频未能读取。",
    "视频重看暂不可用。",
    "请选择有效的视频区间，单次最多 60 秒。",
    "该视频仅共享文字资料。",
    "本轮视频引用不匹配。",
    "未取得本轮视频原片。",
    "没有该序号的近期视频，请确认序号。",
    "当前会话没有找到该视频。",
    "该区间没有可读取的视频画面。",
    "未能识别该区间的音画。",
    companion_bridge._WX_WAIT,
    companion_bridge._WX_UNAVAILABLE,
})
WATCH_TOOLS = {"video_native_inspect", "video_rewatch", "video_send_frame",
               "bilibili_search_download", "overseas_read", "xiaohongshu_read"}


def _clip(parts):
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_video_sources import file_is_video
    return any(type(p).__name__ == "Video" or (type(p).__name__ == "File" and file_is_video(p))
               for p in parts or ())


def _source(plugin, event, native):
    config = plugin._services.config
    parts = event.get_messages()
    reply = next((p for p in parts if type(p).__name__ == "Reply"), None)
    direct, quoted = plugin._channels.targets(event)
    wx = companion_bridge._wx_key(event)
    if _clip(parts):
        return "attachment"
    if wx == "wx_video" or direct:
        return wx or "channels"
    if config.auto_read_video_links:
        cards = _web_card_urls(event)
        for quoted_only in (False, True):
            sources = event_sources(event, include_reply=quoted_only)
            for url in reversed(sources):
                try:
                    xhs, bili, public = _classify_links([url], cards, "")
                    if bili and platform_enabled(config, "bilibili"):
                        return url
                    if any(k in {"douyin", "kuaishou"} and platform_enabled(config, k) for k, _ in public):
                        return url
                    if xhs and "/video/" in url and platform_enabled(config, "xiaohongshu"):
                        return url
                    if (config.enable_generic_web_video and platform_enabled(config, "web")
                            and urlsplit(url).path.lower().endswith((".mp4", ".webm", ".mov", ".m3u8"))):
                        return url
                except ValueError:
                    continue
            if not quoted_only and platform_enabled(config, "bilibili") and (match := _BV.search(card_source_message(event))):
                return match[0]
            if quoted_only and reply and platform_enabled(config, "bilibili"):
                text = " ".join([reply.message_str or "", *(getattr(p, "text", "") or "" for p in reply.chain or ())])
                if match := _BV.search(text):
                    return match[0]
            if not reply and not quoted and not event.get_extra("card_reader_quoted_urls"):
                break
    if wx or quoted or _clip(getattr(reply, "chain", None)):
        return wx or ("channels" if quoted else "attachment")
    return "recent" if native else ""


def _origin(chat, event, source):
    mid = chat.host._event_platform_message_id(event)
    for part in event.get_messages():
        if type(part).__name__ == "Reply" and getattr(part, "id", None):
            if ((source.startswith("BV") and source not in card_source_message(event))
                    or (source == "channels" and not getattr(event, "_video_chat_channels", False))
                    or (source == "attachment" and _clip(part.chain) and not _clip(event.get_messages()))
                    or source == "wx_reply_video" or (source in event_sources(event)
                    and source not in event_sources(event, include_reply=False))):
                return str(part.id)
    entries = getattr(event, "_video_chat_entries", ())
    for item in reversed(entries):
        msg, text = item[:2]
        if ((source == "attachment" and _clip(getattr(msg, "_video_chat_parts", ())))
                or source == companion_bridge._wx_key(msg)
                or (source == "channels" and getattr(msg, "_video_chat_channels", False))):
            return chat.host._event_platform_message_id(msg) or mid
        if source in str(text) or (msg is not event and (
                source in event_sources(msg, include_reply=False)
                or (source == "attachment" and _clip(msg.get_messages())))):
            return chat.host._event_platform_message_id(msg) or mid
    prepared = event.get_extra(CORE)["prepared"]
    ids, inputs = prepared.get("merged_event_ids") or (), prepared.get("debounced_inputs") or ()
    if not entries and len(ids) == len(inputs):
        for eid, item in reversed(list(zip(ids, inputs))):
            if source in item.get("text", ""):
                return str(eid)
    return mid


def _question(event):
    text = card_source_message(event)
    prepared = event.get_extra(CORE)["prepared"]
    if prepared.get("debounced_message_count", 0) > 1:
        text = prepared.get("text") or text
    for url in _urls(text):
        text = text.replace(url, "")
    text = re.sub(r"\[(?:视频|微信视频|视频号|视频消息|分享卡片|Video Attachment)[^\]]*\]", "", text)
    text = re.sub(r"(?:请|帮我|给我)?(?:精看|逐秒看|原生视频看|用(?:视频)?api看)(?:一下|这个视频)?", "", text, flags=re.I)
    text = _BV.sub("", text).strip(" \r\n\t，。！？,.!?")
    if re.fullmatch(r"(?:[\d.]+\s*)?复制打开抖音[，, ]*看看【[^\n]*】[ \t\dA-Za-z./:@：_-]*"
                    r"|【[^\n]+(?:】\s*[-_—]*\s*|[-_—])(?:哔哩哔哩|bilibili|B站)】?[ \t]*", text, re.I):
        return ""
    return text


def note(request, text):
    request.extra_user_content_parts = [*(request.extra_user_content_parts or []),
                                        TextPart(text=text).mark_as_temp()]
    if tools := request.func_tool:
        request.func_tool = copy(tools)
        request.func_tool.tools = [tool for tool in tools.tools if tool.name not in WATCH_TOOLS]


async def _watch(plugin, host, event, request, start, native):
    try:
        await plugin._inject_media(event, request)
        await companion_bridge.attach_request_videos(host.staging, event, request, extra_key=CORE)
        if native:
            await plugin._inject_native(event, request)
        extra = request.extra_user_content_parts[start:]
        texts = [getattr(part, "text", "") for part in extra]
        for value in texts:
            if value.startswith("<wx_video_notice>"):
                return value, False
        text = "\n".join(texts).strip()
        if (getattr(event, "_media_surf_current_failed", False) or not text
                or any(t.startswith("<companion_video_notice>") or t == companion_bridge._WX_UNAVAILABLE
                       for t in texts)):
            log.warning("Private video evidence unavailable")
            return FAILURE, True
        text = "\n".join(line for line in text.splitlines()
                         if not line.startswith("附图为按时间顺序抽取的多帧拼图")).strip()
        return (text[:16000], False) if text else (FAILURE, True)
    except Exception as exc:
        log.warning("Private video load failed (%s)", type(exc).__name__)
        return FAILURE, True


def _worker(event):
    worker = copy(event)
    worker._extras = dict(event.get_extra())
    worker._result = None
    worker._force_stopped = False
    worker._video_chat_worker = True
    worker.set_extra("media_surf_video_ack", True)
    return worker


async def close_media(services):
    services._video_chat_closed = True
    cancelled = None
    group = getattr(services, "_group_video_ref", None)
    if group and (owner := group()):
        try:
            await owner.close(services)
        except asyncio.CancelledError as exc:
            cancelled = exc
            log.warning("Group video close cancelled")
        except Exception as exc:
            log.warning("Group video close failed (%s)", type(exc).__name__)
        else:
            if getattr(services, "_group_video_ref", None) is group:
                services._group_video_ref = None
    elif getattr(services, "_group_video_ref", None) is group:
        services._group_video_ref = None
    bound = getattr(services, "_video_chat_ref", None)
    if bound and (chat := bound()):
        try:
            await chat.close(services)
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
            log.warning("Private video close cancelled")
        except Exception as exc:
            log.warning("Private video close failed (%s)", type(exc).__name__)
        else:
            if getattr(services, "_video_chat_ref", None) is bound:
                services._video_chat_ref = None
    elif getattr(services, "_video_chat_ref", None) is bound:
        services._video_chat_ref = None
    if cancelled is not None:
        raise cancelled


async def _schedule(services, event, request, source, mid, question, native, factory):
    chat = event._private_video_chat
    services._video_chat_ref = ref(chat)
    job = chat.start(services, event, request, source, mid, question, factory)
    mark_video_turn(event)
    if not native:
        try:
            await asyncio.wait((job.work,), timeout=services.config.video_chat_wait_ms / 1000)
        except asyncio.CancelledError:
            # The EvidenceFlight's last waiter owns its input. Leave that waiter intact.
            chat.adopt(job)
            if job.timer is not None and isinstance(state := getattr(event, "_video_rewatch_state", None), dict):
                state["backgrounded"] = True
            raise
        if job.work.done():
            return job, chat.sync_result(job)
    chat.adopt(job)
    return job, None


async def run_tool(services, event, source, call, *, native=False, question=""):
    chat = getattr(event, "_private_video_chat", None)
    request = getattr(event, "_media_surf_video_request", None)
    if chat is None or not event.is_private_chat() or event.get_group_id():
        return await call(event)
    if (not request or not chat.accepts(event, request) or getattr(services, "_video_chat_closed", False)):
        return "本轮会话已结束，未调用看片工具。"
    mid = _origin(chat, event, source)
    if chat.duplicate(event, source, mid):
        return BACKGROUND if chat.has_work(event) else "本轮视频已处理，请直接使用已有资料。"
    worker = _worker(event)
    worker._media_surf_video_context = None
    worker._media_surf_video_request = copy(request)
    worker._media_surf_video_request.extra_user_content_parts = []
    worker._media_surf_video_request.contexts = []
    if source.startswith("bili:"):
        worker._video_chat_tool_ok = False

    async def read():
        try:
            result = await call(worker)
            if not isinstance(result, str):
                worker._video_tool_result = result
                result = "\n".join(getattr(part, "text", "") for part in getattr(result, "content", ()))
            if (not result or getattr(worker, "_media_surf_current_failed", False)
                    or not getattr(worker, "_video_chat_tool_ok", True)):
                return FAILURE, True
            return result[:16000], False
        except Exception as exc:
            log.warning("Video tool failed (%s)", type(exc).__name__)
            return FAILURE, True

    protect_video_reply(event)
    job, result = await _schedule(services, event, request, source, mid, question or _question(event),
                                  native or requested(event, services.config), read)
    if result is not None:
        return getattr(worker, "_video_tool_result", result[0])
    return BACKGROUND if job.timer else "视频任务已取消。"


def validate_rewatch_range(start_sec, end_sec):
    if (any(type(value) not in (int, float) or not 0 <= value <= MAX_SPARSE_SECONDS or int(value) != value
            for value in (start_sec, end_sec))
            or not 0 < end_sec - start_sec <= REWATCH_MAX_CLIP_SECONDS):
        return None
    return int(start_sec), int(end_sec)


def _is_group_event(event):
    return bool(getattr(event, "get_group_id", lambda: "")()) or not getattr(event, "is_private_chat", lambda: False)()


def _rewatch_limits(event):
    if _is_group_event(event):
        return REWATCH_GROUP_MAX_CALLS, REWATCH_GROUP_MAX_SECONDS
    return REWATCH_PRIVATE_MAX_CALLS, REWATCH_PRIVATE_MAX_SECONDS


def _rewatch_state(event):
    state = getattr(event, "_video_rewatch_state", None)
    if not isinstance(state, dict) or not isinstance(state.get("lock"), asyncio.Lock):
        state = {"calls": 0, "seconds": 0, "backgrounded": False, "lock": asyncio.Lock()}
        event._video_rewatch_state = state
    return state


def _group_chat_accepts(chat, event, request):
    if chat is None or request is None:
        return False
    state = event.get_extra(CORE) or {}
    prepared = state.get("prepared") or {}
    scope = getattr(prepared.get("context"), "scope", None)
    mid = chat.host._event_platform_message_id(event)
    sender = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
    app = getattr(getattr(getattr(chat.host, "staging", None), "session", None), "application", None)
    recalls = getattr(getattr(app, "messages", None), "recalls", None)
    return not (
        chat.closed or getattr(chat.host, "_video_chat_closed", False)
        or getattr(app, "closed", False)
        or event.is_stopped() or event.is_private_chat() or not event.get_group_id()
        or not sender
        or getattr(getattr(scope, "kind", None), "value", None) != "group"
        or (str(scope.platform), str(scope.account_id), str(scope.native_scope_id)) != chat.route(event)
        or not mid or not getattr(request.conversation, "cid", None)
        or state.get("recall_aborted") or state.get("silent_suppressed")
        or getattr(event, "_media_surf_ack_recalled", lambda: False)()
        or (recalls is not None and recalls.recalled(scope, mid, sender))
        or (state.get("group_participation") or {}).get("mode") == "skip"
    )


def _forget_seen(chat, entry):
    seen = getattr(chat, "seen", None)
    if seen is None:
        return
    while True:
        try:
            seen.remove(entry)
        except ValueError:
            break


def _valid_group_cache(chat, event, full_key, cid):
    cached = chat.cache.get(full_key)
    if not cached:
        return None
    when, saved, text, requests = cached
    if time.monotonic() - when > 600:
        chat.cache.pop(full_key, None)
        return None
    if saved != cid:
        return None
    scope = getattr(((event.get_extra(CORE) or {}).get("prepared") or {}).get("context"), "scope", None)
    app = getattr(getattr(getattr(chat.host, "staging", None), "session", None), "application", None)
    recalls = getattr(getattr(app, "messages", None), "recalls", None)
    if scope is not None and recalls is not None and any(
        recalls.recalled(scope, m, u) for m, (u, _) in (requests or {}).items()
    ):
        chat.cache.pop(full_key, None)
        return None
    return text


async def _resolve_rewatch_target(services, event, video_ref, *, cid="", require_identity=True):
    from .access.control import is_allowed

    config = getattr(services, "config", None)
    origin = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if config is not None:
        if not is_allowed(origin, config=config):
            return None, "当前会话没有访问权限。"
        if getattr(event, "_media_surf_current_failed", False):
            return None, "本轮视频未能读取。"
        if not getattr(config, "enable_video_rewatch", True):
            return None, "视频重看暂不可用。"
    elif getattr(event, "_media_surf_current_failed", False):
        return None, "本轮视频未能读取。"

    current_ref = str(getattr(event, "_native_ref", "") or "").strip()
    if not current_ref and getattr(event, "_media_surf_other_sender", False):
        return None, "该视频仅共享文字资料。"
    raw_ref = str(video_ref or "").strip()[:512]
    if current_ref and raw_ref and raw_ref != current_ref:
        return None, "本轮视频引用不匹配。"
    focus_attr = getattr(event, "_media_surf_focus_ref", None)
    effective_ref = raw_ref or current_ref or str(focus_attr or "").strip()[:512]
    current_wx = companion_bridge._wx_key(event)
    if not current_wx and not current_ref and (
        getattr(event, "_media_surf_has_input", False) or focus_attr == ""
    ):
        return None, "未取得本轮视频原片。"

    sender = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
    if require_identity and not sender:
        return None, "当前会话没有找到该视频。"

    cache = getattr(services, "video_cache", None)
    if cache is not None:
        scope_cid = getattr(event, "_media_surf_turn_cid", None) or cid
        if not scope_cid:
            manager = getattr(getattr(services, "astrbot_context", None), "conversation_manager", None)
            if manager is not None:
                scope_cid = await manager.get_curr_conversation_id(origin)
        if origin and scope_cid:
            scope = (
                f"{origin}\n{scope_cid}\n{sender}" if sender else ""
            ) if ":GroupMessage:" in origin else f"{origin}\n{scope_cid}"
        else:
            scope = ""
        selected = cache.resolve(scope, effective_ref) if scope else None
        rows = [r for r in companion_bridge.wx_history(cache, event) if r.sender == sender]
        recent = next((row for row in reversed(rows) if not effective_ref or row.mid == effective_ref), None)
        target = None
        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        if current_wx and (not effective_ref or effective_ref == msg_id):
            target = msg_id, current_wx
        elif not effective_ref and getattr(event, "_media_surf_wx_target", None):
            target = event._media_surf_wx_target
            if not any(row[:2] == target for row in rows):
                return None, companion_bridge._WX_UNAVAILABLE
        elif not effective_ref and getattr(event, "_media_surf_wx_out_of_range", False):
            return None, "没有该序号的近期视频，请确认序号。"
        elif recent and (
            effective_ref or not selected or selected.alias.startswith("wx:") or recent.created > selected.created_at
        ):
            target = recent[:2]
        elif selected and selected.alias.startswith("wx:"):
            if not effective_ref:
                return None, companion_bridge._WX_UNAVAILABLE
            target = tuple(selected.alias.split(":")[1:])
        if target:
            return "wx:" + ":".join(str(part) for part in target), None
        if selected is not None:
            return selected.ref, None
        return None, "当前会话没有找到该视频。"

    if current_wx:
        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        if not effective_ref or effective_ref == msg_id:
            return f"wx:{msg_id}:{current_wx}", None
    if effective_ref:
        return effective_ref, None
    if require_identity:
        return None, "当前会话没有找到该视频。"
    return "", None


async def _run_group_rewatch(
    services, event, start_sec, end_sec, video_ref, call, *,
    question="", state, budget_check, budget_charge, budget_refund,
):
    if getattr(services, "_video_chat_closed", False):
        return "本轮会话已结束，未调用看片工具。"
    chat = getattr(event, "_group_video_chat", None)
    request = getattr(event, "_media_surf_video_request", None)
    if chat is None:
        if getattr(event, "is_stopped", lambda: False)() or (event.get_extra(CORE) or {}).get("recall_aborted"):
            return "本轮会话已结束，未调用看片工具。"
        _, err = await _resolve_rewatch_target(services, event, video_ref, require_identity=False)
        if err is not None:
            return err
        if limit_err := budget_check():
            return limit_err
        budget_charge()
        return await call(event)

    if not _group_chat_accepts(chat, event, request):
        return "本轮会话已结束，未调用看片工具。"

    cid = request.conversation.cid
    resolved_ref, err = await _resolve_rewatch_target(
        services, event, video_ref, cid=cid, require_identity=True,
    )
    if err is not None:
        return err

    route = chat.route(event)
    sender = str(event.get_sender_id()).strip()
    mid = chat.host._event_platform_message_id(event)
    origin = mid
    raw_q = _strip_bot_mention(
        str(question or "").strip() or _question(event) or "",
        event,
        getattr(services, "astrbot_context", None),
    )
    effective_question = f"重看 {start_sec}s-{end_sec}s：{raw_q[:240]}" if raw_q else f"重看视频 {start_sec}s-{end_sec}s 片段"
    q_digest = sha256(raw_q[:240].encode("utf-8")).hexdigest()[:16]
    video_key = sha256(
        repr(("rewatch", str(cid), sender, str(resolved_ref), int(start_sec), int(end_sec), q_digest)).encode("utf-8")
    ).hexdigest()
    full_key = (*route, video_key)

    protect_video_reply(event)
    mark_video_turn(event)
    services._group_video_ref = ref(chat)
    if chat.pending:
        await chat.flush(event.unified_msg_origin)
        if getattr(services, "_video_chat_closed", False) or not _group_chat_accepts(chat, event, request):
            return "本轮会话已结束，未调用看片工具。"

    existing = chat.jobs.get(full_key)
    if existing is not None:
        if existing.timer is not None and not existing.sent and existing.cid == cid:
            state["backgrounded"] = True
            return REWATCH_GROUP_BACKGROUND
        return "该片段已在本轮处理，请直接使用已有资料。"
    if (full_key, mid) in chat.seen:
        cached = _valid_group_cache(chat, event, full_key, cid)
        if cached is not None:
            return cached
        return "该片段已在本轮处理，请直接使用已有资料。"
    if (cached := _valid_group_cache(chat, event, full_key, cid)) is not None:
        return cached
    if sum(1 for j in chat.jobs.values() if j.key[:-1] == route) >= 2:
        return "群里已有两个视频在看，这条未开始，不能编造内容。"

    if limit_err := budget_check():
        return limit_err

    worker = _worker(event)
    worker._media_surf_video_context = None
    worker._media_surf_video_request = copy(request)
    worker._media_surf_video_request.extra_user_content_parts = []
    worker._media_surf_video_request.contexts = []
    sync_box = {}
    started = False

    async def read():
        nonlocal started
        started = True
        try:
            result = await call(worker)
            if not isinstance(result, str):
                sync_box["raw"] = result
                text = "\n".join(getattr(part, "text", "") for part in getattr(result, "content", ()))
            else:
                sync_box["raw"] = result
                text = result
            if (not text or getattr(worker, "_media_surf_current_failed", False)
                    or text in _REWATCH_ERROR_TEXTS):
                sync_box["failed"] = True
                return text or FAILURE, True
            sync_box["failed"] = False
            return text[:16000], False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Group video rewatch failed (%s)", type(exc).__name__)
            sync_box["failed"] = True
            return FAILURE, True

    budget_charge()
    try:
        result = await chat.start(services, event, request, video_key, origin, effective_question, read)
    except asyncio.CancelledError:
        job = chat.jobs.get(full_key)
        if job is not None and job.timer is not None:
            state["backgrounded"] = True
        elif not started:
            budget_refund()
        raise

    job = chat.jobs.get(full_key)
    if event.is_stopped() or not result:
        if job is not None and job.event is event:
            chat.drop(job)
        _forget_seen(chat, (full_key, mid))
        if not started:
            budget_refund()
        return "本轮视频重看已取消。"
    if job is not None and job.timer is not None:
        job.last = time.monotonic()
        state["backgrounded"] = True
        return REWATCH_GROUP_BACKGROUND
    if not started:
        budget_refund()
    if sync_box.get("failed"):
        _forget_seen(chat, (full_key, mid))
    if "raw" in sync_box:
        return sync_box["raw"]
    return result


async def run_rewatch_tool(services, event, start_sec, end_sec, video_ref, call, *, question=""):
    bounds = validate_rewatch_range(start_sec, end_sec)
    if bounds is None:
        return "请选择有效的视频区间，单次最多 60 秒。"
    start_sec, end_sec = bounds
    span = end_sec - start_sec
    max_calls, max_seconds = _rewatch_limits(event)
    state = _rewatch_state(event)

    def _check_budget():
        if state["calls"] >= max_calls or state["seconds"] + span > max_seconds:
            return (
                f"本轮视频重看已达上限（最多 {max_calls} 段、累计 {max_seconds} 秒），未再继续加载后续片段；"
                "请直接基于已有画面、字幕和已看片段回答，如需细看其他时段可等用户下一轮追问。"
            )
        return None

    def _charge_budget():
        state["calls"] += 1
        state["seconds"] += span

    def _refund_budget():
        state["calls"] = max(0, state["calls"] - 1)
        state["seconds"] = max(0, state["seconds"] - span)

    async with state["lock"]:
        if state["backgrounded"]:
            return REWATCH_BACKGROUND_BUSY
        if _is_group_event(event):
            return await _run_group_rewatch(
                services, event, start_sec, end_sec, video_ref, call,
                question=question, state=state,
                budget_check=_check_budget, budget_charge=_charge_budget, budget_refund=_refund_budget,
            )
        if getattr(services, "_video_chat_closed", False):
            return "本轮会话已结束，未调用看片工具。"
        pchat = getattr(event, "_private_video_chat", None)
        request = getattr(event, "_media_surf_video_request", None)
        if pchat is not None:
            if not request or not pchat.accepts(event, request):
                return "本轮会话已结束，未调用看片工具。"
        elif getattr(event, "is_stopped", lambda: False)() or (event.get_extra(CORE) or {}).get("recall_aborted"):
            return "本轮会话已结束，未调用看片工具。"
        resolved_ref, err = await _resolve_rewatch_target(
            services, event, video_ref,
            cid=getattr(getattr(request, "conversation", None), "cid", "") or "",
            require_identity=False,
        )
        if err is not None:
            return err
        q_digest = sha256(str(question or "").strip()[:240].encode("utf-8")).hexdigest()[:16]
        source = f"rewatch:{resolved_ref}:{start_sec}:{end_sec}:{q_digest}"
        pmid = _origin(pchat, event, source) if pchat is not None else ""
        if pchat is not None and pchat.duplicate(event, source, pmid):
            if pchat.has_work(event):
                state["backgrounded"] = True
                return BACKGROUND
            return "本轮视频已处理，请直接使用已有资料。"
        if limit_err := _check_budget():
            return limit_err
        started = False

        async def tracked_call(worker):
            nonlocal started
            started = True
            return await call(worker)

        _charge_budget()
        try:
            result = await run_tool(services, event, source, tracked_call, question=question)
        except asyncio.CancelledError:
            if pchat is not None and pchat.has_work(event):
                state["backgrounded"] = True
            elif not started:
                _refund_budget()
            raise
        if result == BACKGROUND:
            state["backgrounded"] = True
        else:
            if not started:
                _refund_budget()
            if (pchat is not None and not pchat.has_work(event)
                    and isinstance(result, str) and (result == FAILURE or result in _REWATCH_ERROR_TEXTS)):
                finished = getattr(pchat, "finished", None)
                if finished is not None:
                    pkey = pchat._key(event, source, pmid)
                    while True:
                        try:
                            finished.remove(pkey)
                        except ValueError:
                            break
        return result


async def handle(plugin, event, request):
    chat = getattr(event, "_private_video_chat", None)
    if chat and chat.closed:
        event._video_chat_handled = True
        return True
    if chat is None or not chat.accepts(event, request):
        return False
    services = plugin._services
    if getattr(services, "_video_chat_closed", False):
        return True
    event._media_surf_video_request = request
    if chat.pending:
        await chat.flush(event.unified_msg_origin)
        if not chat.accepts(event, request) or getattr(services, "_video_chat_closed", False):
            return True
    native = requested(event, services.config)
    source = _source(plugin, event, native)
    if source == "recent" and chat.has_work(event):
        source = ""
    if not source and not chat.has_work(event):
        return False
    event._video_chat_handled = True
    if not source:
        if event_sources(event, include_reply=False):
            await plugin._inject_media(event, request)
        chat.inject(event, request, note)
        return True

    mid = _origin(chat, event, source)
    question = _question(event)
    if chat.duplicate(event, source, mid):
        if mid and mid == chat.host._event_platform_message_id(event):
            chat.stop_turn(event)
        elif chat.has_work(event):
            chat.inject(event, request, note)
        else:
            event._video_chat_handled = False
            return False
        return True
    worker = _worker(event)
    if source.startswith("BV") and source not in card_source_message(event):
        # The reader recognizes bare BV IDs only in the current text, and URLs in Reply.
        url = "https://www.bilibili.com/video/" + source
        worker.set_extra("card_reader_source_urls", [url])
        worker.set_extra("card_reader_quoted_urls", [url])
    shadow = copy(request)
    shadow.extra_user_content_parts = deepcopy(request.extra_user_content_parts or [])
    shadow.contexts = []
    shadow.image_urls = list(getattr(request, "image_urls", None) or [])
    shadow.audio_urls = list(getattr(request, "audio_urls", None) or [])
    worker._media_surf_video_request = shadow
    count = len(shadow.extra_user_content_parts)
    job, result = await _schedule(services, event, request, source, mid, question, native,
                                  lambda: _watch(plugin, chat.host, worker, shadow, count, native))
    live = copy(request)
    live.contexts = []
    strip_video_media(live)
    if result is not None:
        text, failed = result
        if failed:
            note(request, "【" + text + "请明确告知，禁止编造或重调看片工具】")
        else:
            request.extra_user_content_parts = shadow.extra_user_content_parts
            for key in ("_media_surf_companion_video", "_native_ref", "_media_surf_has_input"):
                if hasattr(worker, key):
                    setattr(event, key, getattr(worker, key))
        return True
    if not job.timer:
        return True
    from data.plugins.astrbot_plugin_private_companion.astrbot_host.core_reply_perception import (
        neutralize_video_placeholder, video_placeholders,
    )
    for placeholder in video_placeholders(request):
        neutralize_video_placeholder(placeholder.part, "[视频正在读取]")
    if question or not await chat.ack(job):
        chat.inject(event, request, note)
    return True


def group_video_key(event, source, mid):
    from hashlib import sha256
    if not source:
        return ""
    if match := _BV.search(source):
        source = match[0] + ":" + next((p for p in urlsplit(source).query.split("&") if p.startswith("p=")), "")
    elif source in {"attachment", "channels", "wx_video", "wx_reply_video", "recent"}:
        parts = event.get_messages()
        reply = next((p for p in parts if type(p).__name__ == "Reply"), None)
        clip = next((p for p in [*parts, *(getattr(reply, "chain", None) or [])]
                     if type(p).__name__ in {"Video", "File"}), None)
        identity = getattr(clip, "md5", None) or getattr(clip, "file_id", None)
        if not identity:
            identity = str(getattr(clip, "file", None) or "").strip() or str(getattr(clip, "url", None) or "").strip()
            if identity.lower().startswith(("http://", "https://")):
                parsed = urlsplit(identity)
                # Download endpoints can share a path but address different files.
                ids = sorted((k.lower(), v) for k, v in parse_qsl(parsed.query)
                             if k.lower() in {"id", "file", "fileid", "file_id", "vid", "md5"})
                identity = parsed.netloc.lower() + parsed.path + ("?" + urlencode(ids) if ids else "")
            else:
                identity = identity.replace("\\", "/") or mid
        source = ("recent:" if source == "recent" else "media:") + str(identity)
    elif source.startswith("https://"):
        parsed = urlsplit(source)
        if parsed.hostname in {"www.douyin.com", "www.kuaishou.com", "www.xiaohongshu.com"} and "/video/" in parsed.path:
            source = parsed.hostname + parsed.path
    return sha256(source.encode()).hexdigest()


async def handle_group(plugin, event, request):
    chat = event._group_video_chat
    state = event.get_extra(CORE) or {}
    prepared = state.get("prepared") or {}
    scope = getattr(prepared.get("context"), "scope", None)
    if (chat.closed or event.is_stopped() or event.is_private_chat()
            or getattr(getattr(scope, "kind", None), "value", None) != "group"
            or (str(scope.platform), str(scope.account_id), str(scope.native_scope_id)) != chat.route(event)
            or not chat.host._event_platform_message_id(event) or not getattr(request.conversation, "cid", None)
            or state.get("recall_aborted") or state.get("silent_suppressed")
            or (state.get("group_participation") or {}).get("mode") == "skip"):
        return False
    services = plugin._services
    native = requested(event, services.config)
    trigger = prepared.get("group_trigger") or {}
    directed = trigger.get("mentioned") or trigger.get("quoted_bot") or native
    source = _source(plugin, event, native)
    recent_mid = recent_sender = ""
    followup = directed and re.search(r"看完|看好|看了没|看得怎么样", event.message_str or "")
    if not source and getattr(services.config, "auto_read_video_links", False):
        from .overseas_router import identify
        for url in event_sources(event):
            match = identify(url)
            if match and match[0] in {"youtube", "tiktok"}:
                source = url
                break
    if not source and directed and not followup and companion_bridge._is_wechat(event):
        probe = copy(event)
        row = companion_bridge._wx_followup(services.video_cache, probe)
        if row and not getattr(probe, "_media_surf_wx_card", False):
            recent_mid, recent_sender, source = str(row.mid), row.sender, "wx_video"
    if not source and directed and not followup:
        recent = services.discussion.recent
        target = recent.take(event, cid=request.conversation.cid, peek=True)
        if target and target[0] in {"bilibili", "douyin", "kuaishou", "channels"}:
            card = recent._items.get(event.unified_msg_origin)
            if card and card.message_id:
                recent_mid, recent_sender = str(card.message_id), card.sender_id
                source = "recent:" + str(target)
    if not source and not followup:
        return False
    if not directed:
        # A policy-selected passive video share is not a video invitation.
        event._video_chat_handled = True
        strip_video_media(request)
        note(request, "群友分享了视频，本轮未看片，仅根据聊天和已有标题自然回应。")
        return True
    mid = recent_mid or (_origin(chat, event, source) if source else "")
    key = group_video_key(event, source, mid)
    question = _strip_bot_mention(_question(event), event, getattr(plugin, "context", None))
    if re.fullmatch(r"(?:(?:[@＠][^\s@＠]*|<提及自己>|\[视频不可用\]|\[File Attachment[^\]]*\])\s*)*", question):
        question = ""
    if getattr(services, "_video_chat_closed", False):
        return True
    worker = _worker(event)
    if source.startswith("BV") and source not in card_source_message(event):
        url = "https://www.bilibili.com/video/" + source
        worker.set_extra("card_reader_source_urls", [url])
        worker.set_extra("card_reader_quoted_urls", [url])
    shadow = copy(request)
    shadow.extra_user_content_parts = deepcopy(request.extra_user_content_parts or [])
    shadow.contexts = []
    shadow.image_urls = list(getattr(request, "image_urls", None) or [])
    shadow.audio_urls = list(getattr(request, "audio_urls", None) or [])
    worker._media_surf_video_request = shadow
    count = len(shadow.extra_user_content_parts)
    services._group_video_ref = ref(chat)
    if chat.pending:
        await chat.flush(event.unified_msg_origin)
    result = await chat.start(services, event, request, key, mid, question,
                              lambda: _watch(plugin, chat.host, worker, shadow, count, native),
                              origin_sender=recent_sender)
    if result is None:
        return False
    event._video_chat_handled = True
    mark_video_turn(event)
    strip_video_media(request)
    if result:
        note(request, result)
    return True
