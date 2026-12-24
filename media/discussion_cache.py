"""Conversation-scoped media history and follow-up selection."""

import asyncio
import json
import re
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from . import kuaishou, tieba, zhihu
from .core.logging import get_logger
from .core.tasks import finish_thread
from .recent_share import COMMENT_QUERY, IMAGE_FOLLOWUP, IMAGE_NUMBER, ZHIHU_WORDS
from .weibo import media_url
from .timeline import observations, timeline_query

logger = get_logger("MediaSurf/Discussion")
_GALLERIES = {"kuaishou": kuaishou.IMAGE_DOMAINS, "wechat": ("qpic.cn",), "douyin": ("byteimg.com", "douyinpic.com"),
              "tieba": tieba.IMAGE_DOMAINS, "zhihu": zhihu.IMAGE_DOMAINS,
              "weibo": ("sinaimg.cn",), "xiaohongshu": ("xhscdn.com",)}
_GALLERY_REFERERS = {"kuaishou": kuaishou.REFERER, "wechat": "https://mp.weixin.qq.com/", "douyin": "https://www.douyin.com/",
                     "tieba": tieba.REFERER, "zhihu": zhihu.REFERER,
                     "weibo": "https://weibo.com/", "xiaohongshu": "https://www.xiaohongshu.com/"}
_PLATFORM_WORDS = {
    "kuaishou": r"快手",
    "wechat": r"公众号|公号|推文", "douyin": r"抖音", "tieba": r"贴吧|帖子|楼主",
    "zhihu": ZHIHU_WORDS, "xiaohongshu": r"小红书|\bxhs\b", "weibo": r"微博|原博",
    "bilibili": r"B站|哔哩哔哩|bilibili",
}
_PLATFORM_ANCHOR = re.compile("|".join(_PLATFORM_WORDS.values()), re.I)
_TTL = 24 * 3600
_TEXT_LIMIT = 12000
_FOLLOWUP = re.compile(
    _PLATFORM_ANCHOR.pattern + r"|文章|视频|笔记|正文|简介|博主|字幕|转写|总结|长图|刚才|刚刚|那个|这个|里面|里边|讲了|讲的|说了|说的|怎么看|你看|讨论|分析|昨天|昨晚|上次|之前"
    r"|为什么|为啥|原因|观点|同意|有道理|真的吗|然后呢|凭什么|怎么理解|依据|你觉得|我觉得|我认为|你认为|对此|那[么它他她]|是吗", re.I
)
_BOOK_TITLE = re.compile(r"《([^》]+)》")
_BOOK_REFERENCE = re.compile(r"刚才|刚刚|上面|那个|前面|这条|视频|文章|[这那](?:张|幅)图")
_CACHE_DEFAULTS = dict.fromkeys((
    "bvid", "author", "image_description", "image_count", "metadata", "hot_comments", "viewing_notes",
    "platform", "note_id", "interactions", "note_body", "note_type", "video_error", "ocr", "cid", "page", "source_key",
    "visual", "visual_umo", "evidence_level", "danmaku", "requires_owner_private", "title", "url", "basis",
    "text", "read_at", "truncated", "duration", "validation_version", "timeline_version", "segments",
    "raw_segments", "frame_index", "peaks", "guide", "video_ref", "sender_only", "used_login",
    "public_video", "douyin_owner_read", "native_summary",
    "shared_at", "douyin_video", "video_post", "video_observation", "cover_observation", "corrected_previous_text",
))


def _source_identity(record: dict[str, Any]) -> str:
    """Return a platform-bound share identity while keeping media revisions separate."""
    if record.get("platform") == "xiaohongshu":
        return f"xiaohongshu:{record['note_id']}" if record.get("note_id") else str(record.get("url") or "")
    if record.get("bvid"):
        return f"{record['bvid']}?p={record.get('page') or 1}"
    return str(record.get("source_key") or record.get("url") or "")


def gallery_images(row):
    if row.get("douyin_video") or row.get("note_type") == "video":
        return ()
    return row.get("gallery_urls") or row.get("images") or ()


def video_record(row):
    return bool(row.get("bvid") or row.get("douyin_video") or row.get("video_post")
                or row.get("note_type") == "video" or row.get("platform") in ("youtube", "tiktok")
                or row.get("basis") in {"video_asr", "visual_only", "platform_subtitle", "bcut_asr", "screen_ocr"})


def sender_only(row):
    return (row.get("requires_owner_private") or row.get("sender_only") or row.get("used_login")
            or row.get("douyin_owner_read") or row.get("public_video") is False or row.get("native_summary"))


def visible(row, sender):
    return sender is None or bool(sender and (row.get("sender_id") == sender
                                               or (video_record(row) and not sender_only(row))))


def _focus_expired(row):
    if video_record(row):
        return time.time() - float(row.get("read_at") or 0) > 21600
    return row.get("focus_interrupted") or time.time() - float(
        row.get("last_selected_at") or row.get("read_at", 0)
    ) > 30 * 60


class DiscussionCache:
    def __init__(self, services: Any) -> None:
        self.services = services
        self.path = Path(services.data_dir) / "video_discussion_context.json"
        self._lock = asyncio.Lock()
        self._closed = False
        self._order = 0
        self._sessions: dict[str, list[dict[str, Any]]] = {}
        try:
            if self.path.is_file():
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                if (
                    isinstance(payload, dict)
                    and payload.get("version") == 1
                    and isinstance(payload.get("sessions"), dict)
                ):
                    self._sessions = payload["sessions"]
        except (OSError, ValueError, TypeError):
            logger.warning("Unable to load discussion context; starting with an empty cache")
        self._prune()
        for records in self._sessions.values():
            records[:] = [_CACHE_DEFAULTS | row for row in records]

    @property
    def closed(self) -> bool:
        return self._closed

    def session_records(self):
        return self._sessions.values()

    def _prune(self, incoming="") -> None:
        now = time.time()
        for key in list(self._sessions):
            records = self._sessions[key]
            valid = []
            for item in records if isinstance(records, list) else []:
                try:
                    if (
                        isinstance(item, dict)
                        and item.get("evidence_level") not in {"metadata_only", "unavailable"}
                        and now - float(item.get("read_at", 0)) < (21600 if video_record(item) else _TTL)
                        and isinstance(item.get("text"), str)
                        and item.get("basis") in {
                            "official_summary", "platform_subtitle", "bcut_asr", "video_asr", "cached_transcript", "screen_ocr",
                            "note_only", "visual_only", "post",
                        }
                    ):
                        valid.append(item)
                except (TypeError, ValueError):
                    continue
            if valid:
                self._sessions[key] = valid[-8:]
            else:
                self._sessions.pop(key, None)
        capacity = 99 if incoming and incoming not in self._sessions else 100
        if len(self._sessions) > capacity:
            keep = sorted(
                self._sessions,
                key=lambda key: max(float(item.get("read_at", 0)) for item in self._sessions[key]),
            )[-capacity:]
            self._sessions = {key: self._sessions[key] for key in keep}

    async def current_cid(self, event: Any) -> str:
        umo = getattr(event, "unified_msg_origin", "")
        manager = getattr(self.services.astrbot_context, "conversation_manager", None)
        return (await manager.get_curr_conversation_id(umo) or "") if umo and manager else ""

    async def scope_for_event(self, event: Any) -> str:
        """Bind content to both the message origin and the active conversation."""
        umo = getattr(event, "unified_msg_origin", "")
        manager = getattr(self.services.astrbot_context, "conversation_manager", None)
        if not umo or manager is None:
            return ""
        cid = await self.current_cid(event) or await manager.new_conversation(umo)
        return f"{umo}\n{cid}" if cid else ""

    def _next_order(self):
        self._order = max(self._order + 1, time.time_ns())
        return self._order

    def turn_order(self, event):
        order = getattr(event, "_media_surf_discussion_order", None)
        if order is None:
            order = self._next_order()
            event._media_surf_discussion_order = order
        return order

    @staticmethod
    def sender_id(event):
        getter = getattr(event, "get_sender_id", None)
        return str(getter() or "") if callable(getter) else ""

    @staticmethod
    def _record_order(row):
        return row.get("turn_order") or int(float(row.get("read_at") or 0) * 1_000_000_000)

    def _write(self, sessions: dict) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                    prefix=self.path.name + ".", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({"version": 1, "sessions": sessions}, stream, ensure_ascii=False, separators=(",", ":"))
            temporary.replace(self.path)
        except OSError:
            logger.warning("Could not persist media discussion cache")
        finally:
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove media discussion temporary cache")

    async def remember(self, scope: str, record: dict[str, Any], *, sender_id="", turn_order=None) -> None:
        """Persist a read result for follow-up questions, without sending messages."""
        if (
            not scope
            or record.get("basis") in {"metadata_only", "unavailable"}
            or record.get("evidence_level") in {"metadata_only", "unavailable"}
            or not str(
                record.get("text")
                or record.get("note_body")
                or (record.get("title") if record.get("basis") == "note_only" else "")
                or ("图文笔记" if record.get("images") else "")
                or ""
            ).strip()
        ):
            return
        item = {key: record.get(key) for key in _CACHE_DEFAULTS}
        visual = item.get("visual") or {}
        item["video_ref"] = item.get("video_ref") or visual.get("ref")
        item["frame_index"] = item.get("frame_index") or visual.get("frames") or observations(
            item.get("native_summary") or visual.get("visual_text") or item.get("video_observation"))
        gallery = record.get("gallery_urls") or record.get("images")
        if gallery:
            domains = _GALLERIES.get(record.get("platform"), ())
            item["images"] = [media_url(value, domains) for value in gallery]
            item["image_count"] = len(item["images"])
            item["referer"] = record.get("referer") or _GALLERY_REFERERS.get(record.get("platform"))
        item["read_at"] = float(item.get("read_at") or time.time())
        item["sender_id"] = sender_id
        item["turn_order"] = turn_order if turn_order is not None else self._next_order()
        item["truncated"] = bool(item.get("truncated")) or len(str(item["text"])) > _TEXT_LIMIT
        item["text"] = str(item["text"] or "")[:_TEXT_LIMIT]
        if item["basis"] == "post":
            item["text"] = "\n".join(line for line in item["text"].splitlines() if "对应附件" not in line)
        if item.get("note_body"):
            item["note_body"] = str(item["note_body"])[:20000]
        async with self._lock:
            if self._closed:
                return
            self._prune(scope)
            records = self._sessions.setdefault(scope, [])
            identity = _source_identity(item)
            def same_share(row):
                return (_source_identity(row) == identity
                        and (":GroupMessage:" not in scope or row.get("sender_id") == sender_id))

            previous = next((row for row in records if same_share(row)), None) if identity else None
            if previous and self._record_order(previous) > self._record_order(item):
                return
            item["shared_at"] = float(
                item.get("shared_at")
                or (previous or {}).get("shared_at")
                or (previous or {}).get("read_at")
                or item["read_at"]
            )
            item["last_selected_at"] = time.time()
            if (
                previous
                and previous.get("basis") in {"platform_subtitle", "bcut_asr", "screen_ocr"}
                and previous.get("text") != item["text"]
            ):
                item["corrected_previous_text"] = True
            if previous and item.get("source_key") == previous.get("source_key") and not item.get("image_description"):
                item["image_description"] = previous.get("image_description")
            if identity:
                records[:] = [row for row in records if not same_share(row) and not (
                    item.get("video_ref") and row.get("video_ref") == item["video_ref"]
                    and row.get("sender_id") == sender_id)]
            records.append(item)
            records.sort(key=self._record_order)
            self._sessions[scope] = records[-8:]
            # Keep v1 rows compatible while omitting null placeholders on disk.
            snapshot = {
                key: [{k: v for k, v in row.items() if v is not None or k not in _CACHE_DEFAULTS} for row in rows]
                for key, rows in self._sessions.items()
            }
            await finish_thread(self._write, snapshot)

    def _select_records(
        self, text: str, available: list[dict[str, Any]], *, sender=None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Resolve named and temporal references before using conversational recency."""
        available = [row for row in available if visible(row, sender)]
        if not available:
            return [], ""
        videos = [row for row in available if video_record(row)]
        if videos and not re.search(r"《|【|第\s*\d+\s*期", text):
            if re.search(r"对比|横评|比较|区别|共同点", text) and (len(videos) >= 2 or "视频" in text):
                number = re.search(r"([二两三四五六七八2-8])[条个部段]", text)
                count = 8 if re.search(r"全部|所有|这几", text) else 2
                if number:
                    digit = number[1].replace("两", "二")
                    count = int(digit) if digit.isdigit() else "一二三四五六七八".index(digit) + 1
                if len(videos) >= 2:
                    return videos[-count:], ""
            ordinal = re.search(r"第([一二两三四五六七八1-8])[条个部段]视频", text)
            if ordinal:
                digit = ordinal[1].replace("两", "二")
                index = int(digit) if digit.isdigit() else "一二三四五六七八".index(digit) + 1
                return videos[index-1:index], "" if index <= len(videos) else "没有该序号的视频。"
            if (timeline_query(text) or re.search(r"配乐|音效|bgm|反转|他说啥|她说啥|然后呢", text, re.I)) and not _PLATFORM_ANCHOR.search(text):
                if re.search(r"上一[条个部]", text):
                    return videos[-2:-1], "" if len(videos) >= 2 else "没有上一条视频。"
                return videos[-1:], ""
        reference = re.sub(r"(?:不是|不要讲|别讲|别说|不要说).{0,40}?(?:而是|[，,；;])", "", text)
        book_titles = [
            re.sub(r"[\W_]+", "", title.casefold()) for title in _BOOK_TITLE.findall(reference)
        ]
        if book_titles and not _BOOK_REFERENCE.search(_BOOK_TITLE.sub("", reference)):
            return [], ""
        platforms = {key for key, words in _PLATFORM_WORDS.items() if re.search(words, text, re.I)}
        platform = next(iter(platforms)) if len(platforms) == 1 else None
        if platform:
            available = [row for row in available if (row.get("platform") or "bilibili") == platform]
            if not available:
                return [], "" if book_titles else "当前会话没有匹配该平台的资料，请提供对应链接。"
        numbered = IMAGE_NUMBER.search(text)
        image_followup = not numbered and IMAGE_FOLLOWUP.search(text)
        if image_followup:
            galleries = [row for row in available if gallery_images(row)]
            focus = available
            if sender is not None:
                own = [row for row in galleries if sender and row.get("sender_id") == sender]
                galleries = own or (galleries if platform else [])
                if own:
                    focus = [row for row in available if row.get("sender_id") == sender]
            if not galleries or _focus_expired(focus[-1]) or _focus_expired(galleries[-1]):
                return [], ""
            available = [row for row in galleries if not _focus_expired(row)]
        query = re.sub(r"[\W_]+", "", _FOLLOWUP.sub("", reference).casefold())
        explicit_media = platform or re.search(r"文章|视频|笔记|正文|简介|博主|字幕|转写|总结|长图", text)
        if not explicit_media and re.fullmatch(r"说的(?:是[呀啊吧]|对|也是)[\s。！!，,]*", text.strip()):
            return [], ""
        named_reference = re.search(r"《[^》]+》|【[^】]+】|标题|[这那][篇条部]|刚才|刚刚", reference)
        title_reference = named_reference or _FOLLOWUP.search(reference)
        episode = re.search(r"第\s*(\d+)\s*期", reference)
        scored = []
        for row in available if not image_followup or named_reference or episode else ():
            if episode and not re.search(
                r"第\s*" + re.escape(episode[1]) + r"\s*期", str(row.get("title") or "")
            ):
                continue
            raw_title = str(row.get("title") or "").casefold()
            if book_titles:
                title = re.sub(r"[\W_]+", "", raw_title)
                score = max((len(book) for book in book_titles if book and book in title), default=0)
                if score:
                    scored.append((score, row))
                continue
            title = re.sub(r"[\W_]+", "", re.sub(r"视频|总结|长图", "", raw_title))
            if not (title_reference or title == query):
                continue
            match = SequenceMatcher(None, title, query, autojunk=False).find_longest_match()
            phrase = title[match.a : match.a + match.size]
            if (sender is not None and (not sender or row.get("sender_id") != sender)
                    and not platform and not named_reference and match.size < len(title)):
                continue
            if match.size >= 2 and phrase not in {
                "什么",
                "一个",
                "一下",
                "信息",
                "参考",
                "今天",
                "昨天",
                "怎么",
                "这个",
                "那个",
            }:
                if not phrase.isascii() or match.size >= 3:
                    scored.append((match.size, row))
        compare = bool(
            re.search(
                r"(?:两条|两个|两部).{0,4}(?:视频|片子|链接)|(?:视频|片子|链接).{0,6}(?:比较|对比|区别)|(?:比较|对比).{0,6}(?:视频|片子|链接)",
                text,
            )
            or (len(scored) > 1 and re.search(r"比较|对比|区别|共同|分别", text))
        )
        if scored:
            if sender is not None:
                own = [(score, row) for score, row in scored if sender and row.get("sender_id") == sender]
                if not own and not compare:
                    return [scored[-1][1]], ""
                scored = own or scored
            if compare and len(scored) > 1:
                return [row for _, row in scored], ""
            if compare:
                return [], "只定位到其中一条，请确认另一条内容的标题或链接。"
            matched = [row for _, row in scored]
            return matched[-1:], ""
        if book_titles:
            return [], ""
        if sender is not None:
            own = [row for row in available if sender and row.get("sender_id") == sender]
            available = [row for row in available if video_record(row) or row in own]
            if not available:
                return [], ""
        if (available[-1].get("platform") == "xiaohongshu" and COMMENT_QUERY.search(text)
                and not _focus_expired(available[-1]) and not re.search(r"昨天|之前|上一|上次", text)):
            return available[-1:], ""
        if not (_FOLLOWUP.search(text) or numbered or image_followup):
            return [], ""
        if re.search(r"昨天|昨晚|前天", text):
            offset = 2 if "前天" in text else 1
            target = datetime.now(timezone(timedelta(hours=8))).date() - timedelta(days=offset)
            matched = [
                row
                for row in available
                if datetime.fromtimestamp(
                    float(row.get("shared_at") or row.get("read_at", 0)),
                    timezone(timedelta(hours=8)),
                ).date()
                == target
            ]
            return matched[-1:], "" if matched else "该日期没有匹配资料。"
        if re.search(r"第\s*\d+\s*期|《[^》]+》|【[^】]+】", text):
            return (
                [],
                "当前缓存没有匹配所指标题的内容，请确认链接。",
            )
        last = available[-1]
        focus_expired = not explicit_media and _focus_expired(last)
        if re.search(r"上次|之前|上一[条个部]", text):
            if not (explicit_media or image_followup) and (
                focus_expired or not re.fullmatch(r"的?(?:是)?(?:什么|啥|呢)?", query)
            ):
                return [], ""
            return (
                (available[-2:-1], "")
                if len(available) > 1
                else ([], "没有可唯一定位的上一条内容，请确认链接。")
            )
        if compare:
            if re.search(r"两条|两个|两部", text) and len(available) >= 2:
                return available[-2:], ""
            return available[-2:], ""
        if numbered or image_followup:
            return available[-1:], ""
        if not explicit_media:
            if focus_expired:
                return [], ""
            contextual_question = re.search(
                r"(?:刚才|刚刚|里面|里边|讲了|讲的|说了|说的).*(?:什么|啥|怎么|为什么|为啥)",
                text,
            )
            vague = re.sub(
                r"会这样|这么说|有道理|真的|到底|所以|这样|这个|那个|[呢吗的是有我你了这那不]",
                "",
                query,
            )
            if vague and not contextual_question:
                return [], ""
        return available[-1:], ""

    async def close(self) -> None:
        """Prevent stale instances from persisting after hot reload."""
        async with self._lock:
            self._closed = True
