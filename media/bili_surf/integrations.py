"""Host model routing, privacy-scoped chat topics and companion access."""

import asyncio
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from ..core.host_bridge import mobile_target_context
from ..core.config import with_persona, with_private_persona, with_public_persona
from ..core import llm_client
from ..core.llm_client import SURF_CHAT_TIMEOUT, chat_with_fallback, resolve_providers
from ..core.owner import private_target
from ..core.sqlite import readonly
from .prompts import BILI_SYSTEM


_VARIABLE = re.compile(r"\{([a-z][a-z_]+)\}")
TOPICS = (
    "天文", "航天", "物理", "化学", "历史", "考古", "建筑", "艺术", "摄影", "文学", "科幻", "电影", "动画",
    "漫画", "游戏", "编程", "硬件", "机械", "机器人", "电子", "手工", "烹饪", "咖啡", "美食", "旅行",
    "徒步", "露营", "园艺", "音乐", "吉他", "钢琴", "体育", "篮球", "足球", "跑步", "游泳", "滑雪", "自行车",
    "海洋", "环保", "地理", "地质", "动物", "猫咪", "狗狗", "鸟类", "昆虫", "自然", "纪录片",
)
_SENSITIVE = re.compile(r"密码|验证码|病历|银行|身份证|住址|手机号|私聊|vx|微信号|联系|https?://", re.I)


def render(template, **values):
    return _VARIABLE.sub(lambda match: json.dumps(values[match[1]], ensure_ascii=False), template)


async def generate(context, settings, prompt, *, purpose, images=(), public_persona=None, audio=None):
    field = {
        "BILI_WATCH": "watch_provider_id",
        "BILI_COMMENT": "comment_provider_id",
        "BILI_SHARE": "comment_provider_id",
        "BILI_DYNAMIC": "comment_provider_id",
        "BILI_WATCHLIST": "comment_provider_id",
        "BILI_SEARCH": "search_provider_id",
        "BILI_PREFILTER": "search_provider_id",
        "BILI_EARLY": "search_provider_id",
        "DOUYIN_PREFILTER": "search_provider_id",
    }.get(purpose, "")
    selected = settings.get(field)
    if purpose in {"BILI_PREFILTER", "BILI_EARLY", "DOUYIN_PREFILTER"}:
        selected = settings.get("decision_provider_id") or selected
    public = purpose in {"BILI_COMMENT", "BILI_REPLY", "BILI_DYNAMIC", "BILI_PM"}
    owner = "" if public else settings.get("owner_umo", "")
    # Task override, shared surf provider, then host caption/session/default.
    pair = (llm_client.video_providers(context, selected or settings.get("provider_id"), background=True)
            if purpose == "BILI_WATCH" else [])
    providers = pair or resolve_providers(context, selected, settings.get("provider_id"), visual=bool(images), umo=owner)
    if images and not providers:
        providers = resolve_providers(context, selected, settings.get("provider_id"), umo=owner)
        images = ()
        prompt += "\n没有可读画面，只依据已有文字和字幕，不推测视觉细节。"
    if purpose in {"BILI_SHARE", "BILI_WATCHLIST"}:
        system = await with_private_persona(context, BILI_SYSTEM, owner)
    elif public:
        system = await with_public_persona(context, BILI_SYSTEM, public_persona)
    else:
        system = with_persona(context, BILI_SYSTEM)
    if extra := settings.get("extra_prompt"):
        system += "\n\n" + extra
    if purpose == "BILI_WATCH":
        if pair:
            urls = [llm_client.image_data_url(await llm_client.finish_thread(i.read_bytes))
                    if isinstance(i, Path) else i for i in images]
            def valid_watch(raw):
                obj = llm_client.extract_json(raw, key="objective_fact")
                return (obj and all(isinstance(obj.get(k), str) and obj[k].strip()
                                    for k in ("objective_fact", "my_reaction"))
                        and not isinstance(obj.get("score"), bool) and 1 <= float(obj.get("score") or 0) <= 10)

            answer, _, _ = await llm_client.video_call(
                pair, prompt, system=system, purpose=purpose, images=urls, audio=audio,
                deadline=asyncio.get_running_loop().time() + 100, validate=valid_watch, surf_lane=True)
            return answer
        providers = [p for p in providers if llm_client.provider_id(p) != "codex-astra-chat"]
    return await chat_with_fallback(
        providers, prompt, system, purpose=purpose, images=images, raw_codex=True, allow_text_fallback=purpose != "BILI_WATCH",
        timeout=100 if selected else SURF_CHAT_TIMEOUT, service_tier="default",
        reasoning_effort=settings.get("reasoning_effort", "medium"), codex_lane="surf",
    )


def group_target(umo):
    platform, sep, tail = str(umo or "").partition(":")
    kind, sep2, room = tail.partition(":")
    if sep and sep2 and platform and room and kind == "GroupMessage":
        return platform, room
    return None


def _text_parts(raw):
    if not isinstance(raw, str):
        return ""
    value = json.loads(raw)
    if isinstance(value, dict):
        if value.get("type") != "user":
            return ""
        value = value.get("chain") or value.get("message") or []
    if not isinstance(value, list):
        return ""
    parts = []
    for entry in value:
        if isinstance(entry, dict) and str(entry.get("type", "")).lower() in {"plain", "text"}:
            data = entry.get("data") or entry
            if isinstance(data, dict):
                parts.append(str(data.get("text") or ""))
    return " ".join(parts)


class NativeChat(NamedTuple):
    database: Path
    context_key: str
    installation: str
    platform: str
    peer: str
    reset_key: str
    recalled: object


async def companion_chat_route(context, owner_umo):
    target = private_target(owner_umo)
    if target is None:
        return None
    platform, peer = target
    try:
        resolved = await mobile_target_context(context, owner_umo)
        if not resolved:
            return None
        session, _application, turn = resolved
        scope = turn.scope
        if (scope.platform != platform or scope.kind.value != "private" or scope.native_scope_id != peer
                or f"{scope.platform}:FriendMessage:{scope.session_id}" != owner_umo
                or turn.actor.principal.native_account_id != peer):
            return None
        from companion_v2.conversation.recalls import MessageRecall
        from companion_v2.conversation.reset import ConversationWindow

        def recall_keys(event_id):
            marker = MessageRecall.from_scope(scope, event_id, peer)
            return marker.key, marker.legacy_key

        return NativeChat(session.runtime.database_path, turn.key, scope.installation_id, platform, peer,
                          ConversationWindow.from_scope(scope).key, recall_keys)
    except Exception:
        return None


def _count_topics(counts, text, nickname=""):
    if not isinstance(text, str) or _SENSITIVE.search(text):
        return
    if nickname:
        text = text.replace(nickname, "")
    # Fixed interest vocabulary only. No free text, names, links or IDs leave.
    counts.update(topic for topic in TOPICS if topic in text)


def _private_topics(native, counts, now):
    if native is None or not Path(native.database).is_file():
        return
    stamp = lambda value: value.isoformat(timespec="microseconds")
    with readonly(native.database, timeout=2) as conn:
        before = conn.execute("SELECT value FROM runtime_metadata WHERE key=?", (native.reset_key,)).fetchone()
        reset_at = json.loads(before[0])["reset_at"] if before else ""
        rows = conn.execute("""
            SELECT n.event_id,s.payload_json
            FROM conversation_native_observations AS n
            JOIN sources AS s ON s.source_id=json_extract(n.source_json,'$.source_id')
                AND s.lineage_id=json_extract(n.source_json,'$.version.lineage_id')
                AND s.source_revision=json_extract(n.source_json,'$.version.revision')
                AND s.content_hash=n.content_hash
            WHERE n.context_key=? AND n.kind='input' AND n.delivery_state='input_observed'
                AND s.installation_id=? AND s.platform=? AND s.scope_kind='private' AND s.native_scope_id=?
                AND s.owner='conversation.native_input' AND s.state='active'
                AND (s.expires_at IS NULL OR s.expires_at>?)
                AND n.observed_at BETWEEN ? AND ? AND s.issued_at>?
            ORDER BY n.observed_at DESC LIMIT 75
        """, (native.context_key, native.installation, native.platform, native.peer, stamp(now),
              stamp(now - timedelta(hours=24)), stamp(now), reset_at))
        for event_id, raw in rows:
            try:
                keys = native.recalled(event_id)
                withdrawn = conn.execute("""
                    SELECT 1 FROM inbox WHERE consumer='conversation.platform_recall.v1' AND event_id IN (?,?)
                """, keys).fetchone()
                if not withdrawn:
                    _count_topics(counts, json.loads(raw))
            except (ValueError, TypeError):
                continue


def recent_chat_topics(database, owner_umo, _owner_user_id, groups, *, native=None):
    now = datetime.now(timezone.utc)
    counts = Counter()
    target = private_target(owner_umo)
    if native is not None and target == (native.platform, native.peer):
        try:
            _private_topics(native, counts, now)
        except (sqlite3.Error, ValueError, KeyError):
            pass
    routes = [(route[0], item) for item in groups if (route := group_target(item))]
    if not routes or not Path(database).is_file():
        return [topic for topic, _ in counts.most_common(12)]
    since = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    until = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    with readonly(database, timeout=2) as conn:
        for platform, full_umo in dict.fromkeys(routes):
            rows = conn.execute("""
                SELECT content,sender_name FROM platform_message_history
                WHERE platform_id=? AND user_id=? AND sender_id IS NOT NULL AND sender_id!='bot'
                AND CASE WHEN json_valid(content) THEN json_extract(content,'$.type') END='user'
                AND created_at BETWEEN ? AND ?
                ORDER BY id DESC LIMIT 75
            """, (platform, full_umo, since, until))
            for raw, nickname in rows:
                try:
                    _count_topics(counts, _text_parts(raw), nickname)
                except (ValueError, TypeError):
                    continue
    return [topic for topic, _ in counts.most_common(12)]
