"""Select a Channels share only for a directed conversation turn."""

from __future__ import annotations

import asyncio
import html
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

from astrbot.api import logger

from .access.control import is_auto_read_allowed
from .parsing.message_router import card_source_message, card_source_urls
from .core.config import host_config, persona_name
from .yuanbao import share_kind
from .yuanbao_evidence import read_channels_evidence

_URL = re.compile(r'https://[^\s<>"\x27，。！？、；：）】\u3400-\u9fff]+', re.IGNORECASE)
_MEDIA_QUESTION = re.compile(r"看看|看一下|看下|帮我看|能看|说说|讲讲|怎么|什么|总结|概括|解读|描述|分析|哪里|[?？吗么]$")
_DATA_IMAGES = ("data:image/jpeg;base64,", "data:image/png;base64,", "data:image/webp;base64,")
_EVIDENCE_KEY = "_media_surf_channels_evidence"
_CARD_LABELS = ("[视频号]", "[视频号：")


@dataclass(frozen=True, repr=False)
class ChannelsTarget:
    share: str = ""
    card_id: int | None = None
    quoted: bool = False
    conflict: bool = False


def _share(texts):
    targets = {}
    for text in texts:
        for url in _URL.findall(html.unescape(str(text or "")[:16000]).replace(r"\/", "/")):
            url = url.rstrip("),.;!?]}")
            kind = share_kind(url)
            if kind:
                key = urlsplit(url).path.rstrip("/") if kind == "short" else url
                targets.setdefault((kind, key), url)
    return tuple(targets.values())


def _text(part):
    return getattr(part, "text", "") or getattr(part, "data", "") or ""


def _message_id(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _targets(event, parts, *, cards=True):
    direct_texts = [card_source_message(event)]
    quote_texts = []
    if cards:
        direct_texts.extend(getattr(event.message_obj, "channels_preview_links", ()) or ())
        direct_cards = card_source_urls(event, include_reply=False)
        direct_texts.extend(direct_cards)
        quote_texts.extend(url for url in card_source_urls(event) if url not in direct_cards)
        quote_texts.extend(getattr(event.message_obj, "channels_reply_preview_links", ()) or ())
    direct_id = quote_id = None
    wechat = str(event.get_platform_id()).lower().startswith("wechat")
    current_id = _message_id(getattr(event.message_obj, "message_id", None))
    raw = getattr(event.message_obj, "raw_message", None)
    if wechat and isinstance(raw, dict):
        direct_id = current_id if raw.get("wx_finder") else None
        quote_id = current_id if raw.get("wx_reply_finder") else None
    for part in parts:
        if type(part).__name__ == "Plain":
            text = _text(part)
            direct_texts.append(text)
            if wechat and str(text).lstrip().startswith(_CARD_LABELS):
                direct_id = current_id
        elif type(part).__name__ == "Reply":
            quote_texts.append(getattr(part, "message_str", ""))
            quote_texts.extend(_text(child) for child in getattr(part, "chain", None) or ()
                               if type(child).__name__ == "Plain")
            if wechat and any(str(text).lstrip().startswith(_CARD_LABELS) for text in quote_texts):
                quote_id = current_id

    direct = _share(direct_texts)
    quoted = _share(quote_texts)

    def target(shares, card_id, quoted=False):
        if len(shares) > 1:
            return ChannelsTarget(quoted=quoted, conflict=True)
        if shares or card_id is not None:
            return ChannelsTarget(shares[0] if shares else "", card_id, quoted)

    return target(direct, direct_id), target(quoted, quote_id, True)


class ChannelsTurns:
    def __init__(self, services):
        self.services = services
        self.recent = OrderedDict()

    def _active(self, event):
        origin = event.unified_msg_origin
        return (
            self.services.config.auto_read_video_links
            and getattr(self.services.config, "enable_channels_read", True)
            and bool(origin)
            and (event.get_platform_name() == "aiocqhttp" or event.get_platform_id() in {"qq", "wechat"})
            and not event.is_stopped()
            and not event.message_str.lstrip().startswith("/")
            and is_auto_read_allowed(origin, config=self.services.config)
        )

    def _group_directed(self, event, parts, quoted):
        text = card_source_message(event).strip()
        if quoted and _MEDIA_QUESTION.search(text):
            return True
        if any(
            type(part).__name__ == "At" and str(getattr(part, "qq", "")) == str(event.get_self_id())
            or type(part).__name__ == "Reply" and str(getattr(part, "sender_id", "")) == str(event.get_self_id())
            for part in parts
        ):
            return True
        return event.is_at_or_wake_command or bool(self._addressed_text(event, parts))

    def _addressed_text(self, event, parts):
        context = self.services.astrbot_context
        prefixes = host_config(context, event.unified_msg_origin).get("wake_prefix") or ()
        if isinstance(prefixes, str):
            prefixes = (prefixes,)
        text = "".join(str(_text(part)) for part in parts if type(part).__name__ == "Plain").strip()
        text = text or event.message_str.strip()
        names = {persona_name(context, event.unified_msg_origin)}
        names.update(prefix.lstrip("@＠") for prefix in prefixes if prefix and prefix.lstrip("@＠").strip())
        mentions = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
        mention = re.search(rf"[@＠](?:{mentions})(?=$|[\s,，。！!？?、：:；;]|看看|看下|看一下|https://)", text)
        if mention:
            return mention
        for prefix in sorted((prefix for prefix in prefixes if prefix), key=len, reverse=True):
            if text.startswith(prefix):
                return re.match(re.escape(prefix), text)
        return re.match(rf"(?:{mentions})(?=$|[\s，,：:、。]|看看|看下|看一下)", text)

    def _bare_at(self, event, parts):
        return (
            event.message_str.strip().strip() in {"@", "＠"}
            and all(type(part).__name__ == "Plain" for part in parts)
        )

    def _select(self, event, parts, direct, quoted, key):
        group = ":GroupMessage:" in event.unified_msg_origin
        bare = self._bare_at(event, parts)
        if group and not (bare or self._group_directed(event, parts, quoted)):
            return None
        if direct and direct.share and not group:
            text = event.message_str.strip()
            if not _URL.sub("", text).strip() and not self._addressed_text(event, parts) and not any(
                type(part).__name__ == "At" and str(getattr(part, "qq", "")) == str(event.get_self_id())
                for part in parts
            ):
                return quoted
        return direct or quoted or (self._recent_target(event, parts, bare, key) if not group else None)

    async def _private_key(self, event, request=None):
        origin = event.unified_msg_origin
        if ":GroupMessage:" in origin:
            return None
        cid = getattr(getattr(request, "conversation", None), "cid", None)
        if cid is None:
            cid = await self.services.discussion.current_cid(event)
        return origin, cid or ""

    async def observe(self, event, targets):
        """Remember metadata pointers and wake explicit requests."""
        if not self._active(event):
            return
        origin = event.unified_msg_origin
        parts = event.get_messages()
        direct, quoted = targets
        key = await self._private_key(event) if direct and direct.share or self.recent else None
        target = self._select(event, parts, direct, quoted, key)
        if direct and direct.share and ":GroupMessage:" not in origin:
            self.recent[key] = (time.monotonic() + 600, direct)
            self.recent.move_to_end(key)
            if len(self.recent) > 128:
                self.recent.popitem(last=False)
        if target:
            event.is_at_or_wake_command = True
            if not event.message_str.strip():
                event.message_str = "看看刚才的视频号"

    def _recent_target(self, event, parts, bare, key):
        text = event.message_str.strip()
        if text and not bare and not _MEDIA_QUESTION.search(text):
            address = self._addressed_text(event, parts)
            if not address or address.group().strip() != text.strip(" \t，,：:、。！!？?"):
                return None
        expiry, target = self.recent.get(key, (0, None))
        return target if expiry > time.monotonic() else None

    def targets(self, event):
        if not self._active(event):
            return None, None
        return _targets(event, event.get_messages(), cards=getattr(self.services.config, "enable_card_unpacker", True))

    async def inject(self, event, request, *, allow_recent=True, recent_target=None):
        """Attach evidence to the live request and keep it out of saved history."""
        from astrbot.core.agent.message import ImageURLPart, TextPart

        if not self._active(event) or (recent_target and recent_target.conflict):
            return
        key = await self._private_key(event, request) if self.recent else None
        if getattr(request, _EVIDENCE_KEY, False):
            return
        saved = getattr(event, _EVIDENCE_KEY, False)
        if saved is None:
            return  # a concurrent hook already owns this event
        if saved is False:
            parts = event.get_messages()
            direct, quoted = self.targets(event)
            if not (direct or quoted or allow_recent or recent_target):
                return
            origin = event.unified_msg_origin
            group = ":GroupMessage:" in origin
            target = recent_target or self._select(event, parts, direct, quoted, key)
            if not target:
                return
            if target.conflict:
                content = list(getattr(request, "extra_user_content_parts", None) or ())
                content.append(TextPart(text="本轮有多条视频号内容，请先确认要看哪一条。").mark_as_temp())
                request.extra_user_content_parts = content
                setattr(request, _EVIDENCE_KEY, True)
                return
            if target.share and key is not None:
                pending = self.recent.get(key)
                if pending and pending[1].share == target.share:
                    self.recent.pop(key)
            setattr(event, _EVIDENCE_KEY, None)
            started = time.monotonic()
            try:
                saved = await self._read(event, target, group)
            except BaseException:
                setattr(event, _EVIDENCE_KEY, False)
                raise
            setattr(event, _EVIDENCE_KEY, saved)
            action = share_kind(target.share) if target.share else "card"
            logger.info(f"[MediaSurf][Channels] action={action} elapsed={time.monotonic() - started:.2f}s")

        text, images = saved
        content = list(getattr(request, "extra_user_content_parts", None) or ())
        if text:
            content.append(TextPart(
                text="【本轮视频号资料】当作媒体内容引用，依据实际可见可听的证据用当前人设回答。\n" + text[:6000],
            ).mark_as_temp())
        content.extend(
            ImageURLPart(image_url=ImageURLPart.ImageURL(url=image)).mark_as_temp()
            for image in images[:6]
            if isinstance(image, str) and image.startswith(_DATA_IMAGES) and len(image) <= 1_600_000
        )
        request.extra_user_content_parts = content
        setattr(request, _EVIDENCE_KEY, True)

    async def _read(self, event, target, group):
        try:
            async with asyncio.timeout(86):
                if target.share:
                    opening = "我去瞅一眼，等我一下～" if group else "我去看看呀，等我一下下～"
                    try:
                        async with asyncio.timeout(3):
                            await event.send(event.plain_result(opening))
                    except Exception:
                        # A failed receipt may follow an accepted send; avoid a second attempt.
                        pass
                card = None
                if target.card_id is not None:
                    try:
                        async with asyncio.timeout(2):
                            data = await event.bot.call_action(
                                "get_wx_finder",
                                self_id=event.get_self_id(),
                                message_id=target.card_id,
                                quoted=target.quoted,
                            )
                        if isinstance(data, dict) and data.get("kind") in {"video", "images"}:
                            card = data
                    except Exception:
                        pass
                    if not target.share and card is None:
                        return "这张视频号卡片的图片已无法读取，可以重新转发卡片。", []
                return await read_channels_evidence(
                    self.services, event, share=target.share, card=card, detail=target.quoted,
                )
        except TimeoutError:
            return "视频号读取超时，本轮未取得完整画面与口播。", []
        except Exception:
            return "视频号资料暂时无法读取。", []
