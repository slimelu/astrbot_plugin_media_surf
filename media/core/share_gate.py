"""Private-owner routing and shared delivery limits for surfing recommendations."""

import asyncio
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from astrbot.api import logger
import json
import math
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit
from weakref import WeakValueDictionary

from ..activity import _load, _public_label, _write_snapshot
from ..bili_surf.settings import in_window
from .host_bridge import ShareRejected, share_target, companion_state, mobile_target_context, send_share_two_part
from .owner import private_target
from .sqlite import connect, readonly
from .tasks import finish_thread


COOLDOWN = 55 * 60  # 所有来源共用，首次发送至少间隔 55 分钟。
_COOLDOWN_HINT = f"分享间隔至少 {COOLDOWN // 60} 分钟"
ACTIVE_WINDOW = 6 * 3600
TOPIC_WINDOW = 48 * 3600
HOT_CHAT_WINDOW = 180  # 主人 3 分钟内正在热聊则延后主动分享。
MOOD_LOOKBACK = 2 * 3600
_SERIOUS_MOOD_RE = re.compile(
    r"难过|伤心|崩溃|难受|委屈|好累|累死了|压力好?大|焦虑|失眠|烦死了|好烦|抑郁|绝望|哭了|想哭|"
    r"心累|撑不住|受不了|太痛了|痛苦|去世|生病|住院|发烧|急诊|手术|分手|吵架|出事|被裁|失业|裁员|"
    r"挂科|考砸|车祸|葬礼|丧事|说正事|认真聊聊|出大事了|心情很差|心情不好|不太开心|很沮丧|很低落"
)
_SOURCE_SQL = "CASE WHEN operation_key GLOB 'share:douyin:*' THEN 'douyin' ELSE source END"
SOURCE_LIMITS = {"bili": 3, "douyin": 2, "hot": 2, "tieba": 1, "xhs": 1, "novel": 1}
_SOURCE_LABELS = {"bili": "B站", "douyin": "抖音", "hot": "热点", "tieba": "贴吧", "xhs": "小红书", "novel": "小说"}
_TRACKING = {"spm", "spm_id_from", "from", "source", "share_source", "share_medium",
             "share_session_id", "share_tag", "vd_source", "fbclid", "gclid"}
_ZHIHU_QUESTION = re.compile(r"^/question/(\d+)(?:/answer/\d+)?/?$")
_HAN = re.compile(r"[\u3400-\u9fff]+")
_LEGACY_BILI_SHARES = """
    SELECT a.id, a.operation_key, a.target, COALESCE(w.title, ''), COALESCE(w.objective_fact, ''),
           a.at, MAX(1, CAST(SUBSTR(COALESCE(a.operation_key, ''), LENGTH(a.target) + 8) AS INTEGER))
    FROM actions a LEFT JOIN watch_memory w
      ON w.bvid = a.target AND w.page = MAX(1, CAST(SUBSTR(COALESCE(a.operation_key, ''),
                                                         LENGTH(a.target) + 8) AS INTEGER))
    WHERE a.kind = 'share' AND a.status = 'done' AND a.at BETWEEN ? AND ?
"""
_LEGACY_TIEBA_SHARES = """
    SELECT s.target, COALESCE(d.title, ''), COALESCE(d.text, ''), s.due
    FROM seen s LEFT JOIN digests d ON d.id = (
        SELECT id FROM digests WHERE tid = s.target ORDER BY ts DESC, id DESC LIMIT 1
    )
    WHERE s.kind = 'owner_recommended' AND s.handled > 0 AND s.due BETWEEN ? AND ?
"""


def normalized_url(value):
    return _normalized_url(value) if isinstance(value, str) else ""


@lru_cache(maxsize=256)
def _normalized_url(value):
    try:
        parts = urlsplit(value.strip())
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or parts.password is not None or any(char.isspace() for char in value)):
            return ""
        host = parts.hostname.lower().removeprefix("www.")
        if host in {"m.zhihu.com", "api.zhihu.com"}:
            host = "zhihu.com"
        if host == "zhihu.com" and (question := _ZHIHU_QUESTION.fullmatch(parts.path)):
            return f"zhihu.com/question/{question[1]}"
        if parts.port not in {None, 80, 443}:
            host = f"{host}:{parts.port}"
        path = parts.path.rstrip("/")
        query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True)
                 if key.lower() not in _TRACKING and not key.lower().startswith("utm_")]
        return host + path + ("?" + urlencode(sorted(query)) if query else "")
    except (AttributeError, ValueError):
        return ""


@lru_cache(maxsize=256)
def _title_shape(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    exact = "".join(char for char in value if char.isalnum())
    pairs = {word[index:index + 2] for word in _HAN.findall(value) for index in range(len(word) - 1)}
    return exact, pairs


def same_topic(title, url, other_title, other_url):
    if (link := normalized_url(url)) and link == normalized_url(other_url):
        return True
    left, left_pairs = _title_shape(title)
    right, right_pairs = _title_shape(other_title)
    overlap = len(left_pairs & right_pairs)
    return bool(left and left == right) or (overlap >= 3 and overlap * 3 >= len(left_pairs | right_pairs) * 2)


def _stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="microseconds")


def _epoch(value):
    return datetime.fromisoformat(value).timestamp() if value else 0.0


def _legacy_shares(directory, now):
    cutoff = now - TOPIC_WINDOW
    for source, relative, query in (
        ("bili", "bili_surf.sqlite3", _LEGACY_BILI_SHARES),
        ("tieba", "tieba_dive/tieba_dive.sqlite3", _LEGACY_TIEBA_SHARES),
    ):
        path = directory / relative
        if not path.is_file():
            continue
        try:
            with readonly(path) as db:
                rows = db.execute(query, (cutoff, now)).fetchall()
        except (OSError, sqlite3.Error) as error:
            logger.warning("Legacy %s share history unavailable (%s)", source, type(error).__name__)
            continue
        for row in rows:
            if source == "bili":
                rowid, key, bvid, title, summary, sent_at, page = row
                link = f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if page > 1 else "")
                key = key or f"legacy:bili:{rowid}"
            else:
                tid, title, summary, sent_at = row
                link = f"https://tieba.baidu.com/p/{tid}"
                key = f"tieba_share:{tid}"
            day = datetime.fromtimestamp(sent_at).date().isoformat()
            yield key, day, source, title, link, summary, sent_at


def _parse_ts(value):
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, datetime):
        ts = value.timestamp()
        return ts if math.isfinite(ts) and ts > 0 else 0.0
    if type(value) in (int, float):
        ts = float(value)
        return ts if math.isfinite(ts) and ts > 0 else 0.0
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0.0
        try:
            ts = float(raw)
            return ts if math.isfinite(ts) and ts > 0 else 0.0
        except ValueError:
            pass
        try:
            ts = _epoch(raw)
            return ts if math.isfinite(ts) and ts > 0 else 0.0
        except ValueError:
            return 0.0
    return 0.0


def _extract_msg_text(raw):
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return raw.strip()[:200]
        raw = parsed
    if isinstance(raw, str):
        return raw.strip()[:200]
    if isinstance(raw, list):
        texts = []
        for part in raw:
            if isinstance(part, str) and part.strip():
                texts.append(part.strip())
            elif isinstance(part, dict):
                data = part.get("data") if isinstance(part.get("data"), dict) else part
                txt = data.get("text") if isinstance(data, dict) else None
                if not isinstance(txt, str) or not txt.strip():
                    txt = part.get("content") if isinstance(part.get("content"), str) else None
                if isinstance(txt, str) and txt.strip():
                    texts.append(txt.strip())
        if texts:
            return " ".join(texts)[:200]
        return ""
    if isinstance(raw, dict):
        for key in ("text", "content", "message_str", "body"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
            if isinstance(val, list):
                nested = _extract_msg_text(val)
                if nested:
                    return nested
        parts = raw.get("message") or raw.get("chain") or raw.get("parts")
        if isinstance(parts, list):
            return _extract_msg_text(parts)
    return ""


def _companion_history(routes, targets, now, *, out_messages=None, out_status=None):
    """Read only the verified private routes from the active runtime DB."""
    paths = defaultdict(dict)
    for umo, (path, key) in routes.items():
        paths[Path(path)][umo] = key
    incoming, topics, last_sent = {}, [], 0.0
    end, cutoff = _stamp(now), _stamp(now - TOPIC_WINDOW)
    mood_since = _stamp(now - MOOD_LOOKBACK)
    observed_msgs = []
    msg_query_ran = False
    msg_query_error = False
    for path, resolved in paths.items():
        with readonly(path) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            origins = set()
            for umo, (platform, participant) in targets.items():
                # Platform is part of the identity: QQ and WeChat can share the same native ID.
                keys = {row[0] for row in db.execute("""
                    SELECT DISTINCT context_key FROM conversation_contexts WHERE scope_kind = 'private'
                      AND json_valid(context_json)
                      AND json_extract(context_json, '$.audience.scope.platform') = ?
                      AND json_extract(context_json, '$.audience.scope.native_scope_id') = ?
                      AND json_extract(context_json, '$.actor.principal.native_account_id') = ?
                    """, (platform, participant, participant))}
                if umo in resolved:
                    keys.add(resolved[umo])
                if not keys:
                    continue
                origins.update(keys)
                slots = ",".join("?" for _ in keys)
                # Match the legacy input, native input and media-only intake sources in DeliveryHistory.
                row = db.execute(f"""
                    SELECT MAX(at) FROM (
                        SELECT json_extract(i.event_json, '$.received_at') AS at
                        FROM conversation_inputs i JOIN conversation_batches b USING (batch_id)
                        WHERE b.origin_key IN ({slots}) AND i.withdrawn = 0 AND json_valid(i.event_json)
                        UNION ALL
                        SELECT observed_at FROM conversation_native_observations
                        WHERE context_key IN ({slots}) AND kind = 'input' AND delivery_state = 'input_observed'
                        AND effective_at <= ?
                        UNION ALL
                        SELECT observed_at FROM conversation_native_turns
                        WHERE context_key IN ({slots}) AND COALESCE(input_observation_id, '') = ''
                    ) WHERE at <= ? AND at >= ?
                    """, (*keys, *keys, end, *keys, end, _stamp(now - ACTIVE_WINDOW))).fetchone()
                incoming[umo] = max(incoming.get(umo, 0), _epoch(row[0]))
                if out_messages is not None:
                    try:
                        msg_rows = db.execute(f"""
                            SELECT at, payload FROM (
                                SELECT json_extract(i.event_json, '$.received_at') AS at, i.event_json AS payload
                                FROM conversation_inputs i JOIN conversation_batches b USING (batch_id)
                                WHERE b.origin_key IN ({slots}) AND i.withdrawn = 0 AND json_valid(i.event_json)
                                UNION ALL
                                SELECT n.observed_at AS at, s.payload_json AS payload
                                FROM conversation_native_observations n
                                JOIN sources s ON s.source_id = json_extract(n.source_json, '$.source_id')
                                    AND s.lineage_id = json_extract(n.source_json, '$.version.lineage_id')
                                    AND s.source_revision = json_extract(n.source_json, '$.version.revision')
                                    AND s.content_hash = n.content_hash
                                WHERE n.context_key IN ({slots}) AND n.kind = 'input'
                                    AND n.delivery_state = 'input_observed' AND n.effective_at <= ?
                                    AND s.owner = 'conversation.native_input' AND s.state = 'active'
                            ) WHERE at <= ? AND at >= ? ORDER BY at DESC LIMIT 2
                        """, (*keys, *keys, end, end, mood_since)).fetchall()
                        msg_query_ran = True
                        for at_raw, payload in msg_rows:
                            text = _extract_msg_text(payload)
                            if text:
                                observed_msgs.append((_epoch(at_raw), text))
                    except sqlite3.Error:
                        msg_query_error = True
            if not origins:
                continue
            keys = tuple(sorted(origins))
            arguments = ",".join("?" for _ in keys)
            deliveries = f"""d.origin_key IN ({arguments}) AND d.owner = 'proactive.contact'
                              AND d.state = 'delivered' AND d.delivered_at <= ?"""
            latest, = db.execute(f"SELECT MAX(d.delivered_at) FROM background_deliveries d WHERE {deliveries}",
                                 (*keys, end)).fetchone()
            last_sent = max(last_sent, _epoch(latest))
            topics.extend((title if isinstance(title, str) else "", url if isinstance(url, str) else "")
                          for title, url in db.execute(f"""
                SELECT json_extract(c.record_json, '$.news_provenance.title'),
                       json_extract(c.record_json, '$.news_provenance.url')
                FROM background_deliveries d JOIN proactive_contacts c
                  ON c.contact_id = CASE WHEN json_valid(d.request_json)
                                        THEN json_extract(d.request_json, '$.source_ref') END
                     AND c.origin_key = d.origin_key
                WHERE {deliveries} AND d.delivered_at >= ?
                  AND json_valid(c.record_json) AND json_type(c.record_json, '$.news_provenance') = 'object'
                ORDER BY d.delivered_at DESC
                """, (*keys, end, cutoff)))
    if out_messages is not None and observed_msgs:
        observed_msgs.sort(key=lambda pair: pair[0], reverse=True)
        out_messages.extend(observed_msgs[:2])
    if isinstance(out_status, dict):
        out_status["companion_ok"] = bool(msg_query_ran and not msg_query_error)
    return incoming, last_sent, topics


class ShareGate:
    def __init__(self, context, data_dir, owners, settings=None, *, clock=time.time):
        self.context = context
        self.owners = owners
        self.surf_settings = dict
        self._preview = None
        self.path = (Path(data_dir) / "surf_shares.sqlite3").resolve()
        self.clock = clock
        # The event loop survives module re-imports while an older plugin drains.
        try:
            state = vars(asyncio.get_running_loop())
        except (RuntimeError, TypeError):
            state = globals()
        locks = state.setdefault("_media_surf_share_locks", WeakValueDictionary())
        self.lock = locks.setdefault(self.path, asyncio.Lock())
        # Keep unflushed receipts alive across unload, without retaining plugin instances.
        self._pending = state.setdefault("_media_surf_share_receipts", {})
        self._initialized = False
        settings = settings if isinstance(settings, dict) else {}
        self.route_mode = settings.get("route_mode") or "qq_only"
        def clock_value(name, default):
            value = settings.get(name)
            return value if isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) else default

        self.sleep_start = clock_value("sleep_start", "23:30")
        self.sleep_end = clock_value("sleep_end", "06:30")
        self.qq_video_card = settings.get("qq_video_card", True)
        limit = settings.get("daily_limit")
        self.daily_limit = max(0, limit) if type(limit) is int else 4
        self._companion_at = 0.0
        self._companion_quiet = None
        self.surf_journal = None
        self._audit_path = self.path.with_name("share_decisions.json")
        self._deferred_bili = None
        self._decisions = deque(maxlen=50)
        saved = None if self._audit_path.is_symlink() else _load(self._audit_path)
        if isinstance(saved, list):
            self._decisions.extend(row for row in saved[:50] if isinstance(row, dict))

    def deferred(self, key):
        return self._deferred_bili == key

    def _audit(self, source, identity, title, score, code, reason, url=""):
        # A successful preview is provisional. Only the text receipt represents a sent share.
        if source == 'bili':
            temporary = {'quiet_hours', 'silent', 'conversation_busy', 'busy', 'not_idle',
                         'cooldown', 'hot_chat', 'serious_mood'}
            self._deferred_bili = identity if code in temporary else None
        identity = _public_label(str(identity or ""), 96)
        if "Message:" in identity or "@" in identity:
            identity = ""
        douyin = identity.startswith("douyin") or normalized_url(url).startswith("douyin.com/")
        platform = "douyin" if source == "bili" and douyin else source
        self._decisions.appendleft({
            "ts": self.clock(), "platform": platform, "item_id": identity,
            "title": _public_label(title), "score": score if type(score) in (float, int) and 0 <= score <= 10 else None,
            "decision": "sent" if code == "sent" else "skipped", "reason_code": code, "reason_text": reason,
        })
        try:
            _write_snapshot(self._audit_path, list(self._decisions))
        except (OSError, ValueError, TypeError) as error:
            logger.debug("Share decision snapshot unavailable (%s)", type(error).__name__)

    def record_skip(self, source, code, *, item_id="", title="", url="", score=None):
        """Record an upstream decision without opening a delivery route or consuming quota."""
        labels = {
            "promotion": "广告或推广内容", "model_skip": "本轮模型未推荐", "metadata_only": "缺少可核实的音画证据",
            "source_limit": "今日来源配额已满", "duplicate_key": "这条内容已有发送记录",
            "quiet_hours": "处于免打扰时段", "same_topic": "近 48 小时已分享同一话题",
        }
        self._audit(source, item_id, title, score, code, labels[code], url)

    def _limit(self, source, limit=None):
        if source == "bili":
            return self.surf_settings().get("share_daily_limit", SOURCE_LIMITS[source]) if limit is None else limit
        return SOURCE_LIMITS[source] if limit is None else min(SOURCE_LIMITS[source], limit)

    def source_full(self, source, limit):
        cap = self._limit(source, limit)
        if cap <= 0:
            return True
        try:
            self._flush_receipts()
            day = datetime.fromtimestamp(self.clock()).date().isoformat()
            with closing(self._connect()) as db:
                used, = db.execute(f"SELECT COUNT(*) FROM surf_shares WHERE day=? AND ({_SOURCE_SQL})=? "
                                   "AND sent_at IS NOT NULL", (day, source)).fetchone()
            return used >= cap
        except (OSError, sqlite3.Error) as error:
            logger.warning("Share quota unavailable (%s)", type(error).__name__)
            return True

    def get_status_snapshot(self) -> dict:
        """Report confirmed receipts and observed cooldown without probing or sending to any channel."""
        now = self.clock()
        local = datetime.fromtimestamp(now)
        day = local.date().isoformat()
        total = video = 0
        latest = self._companion_at
        try:
            if self.path.is_file():
                with readonly(self.path) as db:
                    db.execute("BEGIN")
                    total, video = db.execute("""
                        SELECT COUNT(*), COUNT(CASE WHEN source IN ('bili', 'douyin') OR operation_key GLOB 'share:douyin:*' THEN 1 END)
                        FROM surf_shares WHERE day = ? AND sent_at IS NOT NULL
                    """, (day,)).fetchone()
                    latest = max(latest, db.execute("SELECT MAX(sent_at) FROM surf_shares").fetchone()[0] or 0)
                    if pending := self._pending.get(self.path):
                        pending_day, stamp, key = pending
                        latest = max(latest, stamp)
                        row = db.execute("SELECT source FROM surf_shares WHERE operation_key = ? "
                                         "AND sent_at IS NULL", (key,)).fetchone()
                        if row and pending_day == day:
                            total += 1
                            video += row[0] in ("bili", "douyin") or key.startswith("share:douyin:")
        except (OSError, sqlite3.Error) as error:
            logger.debug("Share status ledger unavailable (%s)", type(error).__name__)
        quiet_active = in_window(local, self.sleep_start, self.sleep_end)
        if self._companion_quiet is not None:
            observed_at, available, silent = self._companion_quiet
            if available and 0 <= now - observed_at <= 600:
                quiet_active = silent
        return {
            "daily_total_used": total, "daily_total_limit": self.daily_limit,
            "video_used": video, "video_limit": self._limit("bili"), "cooldown_sec": COOLDOWN,
            "cooldown_remaining_sec": max(0, math.ceil(latest + COOLDOWN - now)) if latest else 0,
            "quiet_hours_active": quiet_active,
            "quiet_range": f"联动陪伴作息，兜底静默窗 {self.sleep_start}–{self.sleep_end}",
            "recent_decisions": [row.copy() for row in self._decisions.copy()],
        }

    def _connect(self):
        db = connect(self.path)
        db.row_factory = None  # Daily brief history is serialized as JSON tuples.
        if not self._initialized:
            try:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS surf_shares (
                        operation_key TEXT PRIMARY KEY,
                        day TEXT NOT NULL,
                        source TEXT NOT NULL,
                        title TEXT NOT NULL,
                        url TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        target_umo TEXT NOT NULL,
                        sent_at REAL
                    );
                    CREATE INDEX IF NOT EXISTS surf_sent_at ON surf_shares (sent_at);
                    CREATE INDEX IF NOT EXISTS surf_day_source ON surf_shares (day, source);
                    CREATE TABLE IF NOT EXISTS hot_scan_windows (
                        day TEXT NOT NULL, window INTEGER NOT NULL, PRIMARY KEY (day, window)
                    );
                """)
                # Read both other databases before taking this ledger's write lock.
                legacy = list(_legacy_shares(self.path.parent, self.clock()))
                with db:
                    db.executemany("""
                        INSERT OR IGNORE INTO surf_shares
                            (operation_key, day, source, title, url, summary, target_umo, sent_at)
                        VALUES (?, ?, ?, ?, ?, ?, '', ?)
                        ON CONFLICT(operation_key) DO UPDATE SET day=excluded.day, sent_at=excluded.sent_at
                        WHERE surf_shares.sent_at IS NULL
                        """, legacy)
            except BaseException:
                db.close()
                raise
            self._initialized = True
        return db

    def _flush_receipts(self, *, final=False):
        if receipt := self._pending.get(self.path):
            with closing(self._connect()) as db, db:
                if final:  # Only the shutdown worker may wait out a slow writer.
                    db.execute("PRAGMA busy_timeout=5000")
                db.execute("UPDATE surf_shares SET day = ?, sent_at = ? WHERE operation_key = ?",
                           receipt)
            del self._pending[self.path]

    async def close(self):
        async with self.lock:
            if self.path in self._pending:
                try:
                    await finish_thread(self._flush_receipts, final=True)
                except (OSError, sqlite3.Error) as error:
                    logger.warning("Share receipt unavailable at shutdown (%s)", type(error).__name__)

    def claim_window(self, day, window):
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM hot_scan_windows WHERE day < ?", (day,))
            return db.execute("INSERT OR IGNORE INTO hot_scan_windows VALUES (?, ?)", (day, window)).rowcount == 1

    def window_claimed(self, day, window):
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM hot_scan_windows WHERE day = ? AND window = ?",
                              (day, window)).fetchone() is not None

    async def _route_history(self, qq, wechat, now, *, resolved=None, atmosphere=None):
        # Cache verified route addresses only. Incoming messages and deliveries change during generation.
        routes = {} if resolved is None else resolved
        targets = {umo: target for umo in (qq, wechat) if (target := private_target(umo))}
        for umo, target in targets.items():
            if umo in routes:
                continue
            try:
                async with asyncio.timeout(2):
                    result = await mobile_target_context(self.context, umo)
                if result:
                    session, _, context = result
                    if (context.scope.platform, context.scope.native_scope_id) == target:
                        routes[umo] = (session.runtime.database_path, context.key)
            except Exception as error:
                logger.debug("Share route unavailable (%s)", type(error).__name__)
        if not routes:
            if isinstance(atmosphere, dict):
                atmosphere["companion_ok"] = False
                atmosphere["incoming"] = {}
            target = share_target(qq, wechat, self.route_mode, context=self.context)
            return target, 0.0, []
        messages = [] if isinstance(atmosphere, dict) else None
        status = {} if isinstance(atmosphere, dict) else None
        try:
            incoming, recent_at, topics = await finish_thread(
                _companion_history, routes, targets, now, out_messages=messages, out_status=status,
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning("Share companion history unavailable (%s)", type(error).__name__)
            if isinstance(atmosphere, dict):
                atmosphere["companion_ok"] = False
                atmosphere["incoming"] = {}
            target = share_target(qq, wechat, self.route_mode, context=self.context)
            return target, 0.0, []
        verified_incoming = {umo: ts for umo, ts in incoming.items() if umo in routes and ts > 0}
        target = share_target(
            qq, wechat, self.route_mode, recent_activity=verified_incoming, context=self.context,
        )
        if isinstance(atmosphere, dict):
            atmosphere["companion_ok"] = bool(status.get("companion_ok"))
            atmosphere["incoming_at"] = max(incoming.values(), default=0.0)
            atmosphere["incoming"] = verified_incoming
            atmosphere["messages"] = messages or []
        return target, recent_at, topics

    async def _fallback_recent_chat(self, target, now, limit=2):
        """Read-only fallback to AstrBot conversation_manager when companion DB is unavailable."""
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None or not target:
            return [], 0.0
        try:
            async with asyncio.timeout(1.5):
                cid = await manager.get_curr_conversation_id(target)
                if not cid:
                    return [], 0.0
                conv = await manager.get_conversation(target, cid)
            if conv is None:
                return [], 0.0
            history = getattr(conv, "history", None)
            if isinstance(history, str):
                history = json.loads(history or "[]")
            if not isinstance(history, list):
                return [], 0.0
            conv_ts = _parse_ts(getattr(conv, "updated_at", 0))
            conv_recent = conv_ts > 0 and (now - MOOD_LOOKBACK) <= conv_ts <= now
            latest_ts = 0.0
            texts = []
            for entry in reversed(history):
                if not isinstance(entry, dict) or entry.get("role") != "user":
                    continue
                msg_ts = _parse_ts(entry.get("ts") or entry.get("timestamp"))
                if msg_ts > 0:
                    if msg_ts > now or now - msg_ts > MOOD_LOOKBACK:
                        continue
                    latest_ts = max(latest_ts, msg_ts)
                else:
                    if not conv_recent:
                        if not texts:
                            return [], 0.0
                        break
                text = _extract_msg_text(entry.get("content"))
                if text:
                    texts.append(text)
                    if len(texts) >= limit:
                        break
            return texts, latest_ts
        except Exception:
            return [], 0.0

    async def _check_atmosphere(self, target, now, atmosphere):
        """Soft atmosphere check: defer during hot chat (<3min) or negative/serious private mood."""
        incoming_at = float(atmosphere.get("incoming_at") or 0.0) if isinstance(atmosphere, dict) else 0.0
        if incoming_at > 0 and 0 <= now - incoming_at < HOT_CHAT_WINDOW:
            return "hot_chat", "主人 3 分钟内正在热聊，延后主动推送"
        raw_msgs = atmosphere.get("messages") if isinstance(atmosphere, dict) else None
        recent_texts = [text for _, text in (raw_msgs or ()) if isinstance(text, str) and text][:2]
        companion_ok = bool(atmosphere.get("companion_ok")) if isinstance(atmosphere, dict) else False
        if not recent_texts and not companion_ok:
            fb_texts, fb_ts = await self._fallback_recent_chat(target, now, limit=2)
            if fb_ts > 0 and 0 <= now - fb_ts < HOT_CHAT_WINDOW:
                return "hot_chat", "主人 3 分钟内正在热聊，延后主动推送"
            recent_texts = fb_texts
        if any(_SERIOUS_MOOD_RE.search(text) for text in recent_texts[:2]):
            return "serious_mood", "主人刚在倾诉负能量或严肃话题，延后主动推送"
        return None

    async def _eligible(self, source, limit=None, operation_key=None, title="", url="", *,
                        score=None, min_score=None, item_id=None, resolved=None):
        def reject(code, reason):
            self._audit(source, item_id or operation_key, title, score, code, reason, url)

        def cooldown(stamp):
            minutes = math.ceil((stamp + COOLDOWN - now) / 60)
            return reject("cooldown", f"{_COOLDOWN_HINT}，剩余 {minutes} 分钟")

        if score is not None and min_score is not None:
            if not all(type(n) in (int, float) and 0 <= n <= 10 for n in (score, min_score)):
                return reject("invalid_score", "评分无效")
            if score < min_score:
                return reject("score_below_threshold", f"评分 {score:.1f} 未达 {min_score:.1f} 分享门槛")
        self._flush_receipts()
        source_limit = self._limit(source, limit)
        if self.daily_limit <= 0:
            return reject("daily_limit", "今日分享已暂停，总配额为 0")
        label = _SOURCE_LABELS[source]
        if source_limit <= 0:
            return reject("source_limit", f"今日{label}分享已暂停")
        now = self.clock()
        day = datetime.fromtimestamp(now).date().isoformat()
        with closing(self._connect()) as db:
            if operation_key and db.execute(
                "SELECT 1 FROM surf_shares WHERE operation_key = ?", (operation_key,)
            ).fetchone():
                return reject("duplicate_key", "这条内容已分享或已有发送记录")
            total, used = db.execute(f"""
                SELECT COUNT(*), COUNT(CASE WHEN ({_SOURCE_SQL}) = ? THEN 1 END)
                FROM surf_shares WHERE day = ? AND sent_at IS NOT NULL
                """, (source, day)).fetchone()
            if total >= self.daily_limit:
                return reject("daily_limit", f"今日分享总配额已满 {total}/{self.daily_limit}")
            if used >= source_limit:
                return reject("source_limit", f"今日{label}配额已满 {used}/{source_limit}")
            rows = db.execute("SELECT title, url, sent_at FROM surf_shares WHERE sent_at >= ? "
                              "ORDER BY sent_at DESC", (now - TOPIC_WINDOW,)).fetchall()
        if rows and rows[0][2] > now - COOLDOWN:
            return cooldown(rows[0][2])

        previous = [(old_title, old_url) for old_title, old_url, _ in rows]
        return await self._check_route(title, url, reject, previous, resolved)

    async def _check_route(self, title, url, reject, previous, resolved):
        now = self.clock()
        qq, wechat = self.owners()
        atmosphere = {}
        target, recent_at, topics = await self._route_history(qq, wechat, now, resolved=resolved, atmosphere=atmosphere)
        self._companion_at = recent_at
        if not private_target(target):
            return reject("no_channel", "无可用发送渠道")
        if recent_at > now - COOLDOWN:
            minutes = math.ceil((recent_at + COOLDOWN - now) / 60)
            return reject("cooldown", f"{_COOLDOWN_HINT}，剩余 {minutes} 分钟")
        topics = previous + topics
        if (title or url) and any(same_topic(title, url, *topic) for topic in topics):
            return reject("same_topic", "近 48 小时已经分享过同一话题")
        # A conversation in progress on either private route should win over a share.
        # Sleep/DND follows the delivery target's own companion schedule so a separate bot's
        # sleep window does not falsely block an awake target, falling back to sleep_start/end
        # when companion state is unavailable.
        companion_ready = False
        for umo in dict.fromkeys((qq, wechat)):
            if not private_target(umo):
                continue
            async with asyncio.timeout(2):
                state = await companion_state(self.context, umo)
            if not isinstance(state, dict):
                return reject("check_error", "陪伴状态异常，暂缓分享")
            available = state.get("available") is True
            uninstalled = state.get("available") is False and state.get("installed") is False
            silent = state.get("silent")
            busy = state.get("busy")
            idle_ready = state.get("idle_ready") is True
            if not uninstalled and (not isinstance(silent, bool) or not isinstance(busy, bool)):
                return reject("check_error", "陪伴状态不完整，暂缓分享")
            if umo == target:
                if silent is True:
                    self._companion_quiet = (now, available, True)
                    return reject("silent", "陪伴处于睡眠或免打扰时段")
                if busy is True:
                    return reject("conversation_busy", "正在对话，暂缓分享")
                if state.get("available") is False:
                    if uninstalled:
                        self._companion_quiet = (now, False, False)
                        continue
                    return reject("check_error", "陪伴状态暂不可用，暂缓分享")
                if not idle_ready:
                    if available:
                        self._companion_quiet = (now, True, False)
                    return reject("not_idle", "当前会话尚未空闲")
                companion_ready = available
                self._companion_quiet = (now, available, False)
            else:
                if busy is True:
                    return reject("conversation_busy", "正在对话，暂缓分享")
                if available and silent is False and not idle_ready:
                    return reject("not_idle", "当前会话尚未空闲")
        if (qq, wechat) != tuple(self.owners()):
            return reject("route_changed", "接收渠道已变更，取消本次分享")
        if not companion_ready and in_window(datetime.fromtimestamp(self.clock()), self.sleep_start, self.sleep_end):
            return reject("quiet_hours", "处于夜间免打扰时段")
        if mood_defer := await self._check_atmosphere(target, now, atmosphere):
            return reject(*mood_defer)
        return target, topics, companion_ready, dict(atmosphere.get("incoming") or {})

    async def preview(self, source, *, limit=None, operation_key=None, title="", url="",
                      score=None, min_score=None, item_id=None):
        if self.lock.locked():
            self._audit(source, item_id or operation_key, title, score, "busy", "已有分享正在发送", url)
            return None
        try:
            resolved = {}
            result = await self._eligible(source, limit, operation_key, title, url, resolved=resolved,
                                          score=score, min_score=min_score, item_id=item_id)
            if result and operation_key:
                args = (source, limit, operation_key, title, url, score, min_score, tuple(self.owners()), self.route_mode)
                self._preview = (args, self.clock(), resolved)
            return result[:2] if result else None
        except (OSError, sqlite3.Error, TimeoutError) as error:
            logger.warning("Share check failed (%s)", type(error).__name__)
            self._audit(source, item_id or operation_key, title, score, "check_error", "分享状态检查失败", url)
            return None

    async def send(self, source, title, url, summary, text, base_key, *, limit=None, can_dispatch=None, card=None,
                   score=None, min_score=None, item_id=None, expected_target=None, receipt=None,
                   journal_title="", book_id="", chapter_idx=None):
        def audit(code, reason):
            self._audit(source, item_id or base_key, title, score, code, reason, url)

        if self.lock.locked():
            audit("busy", "已有分享正在发送")
            return False
        async with self.lock:
            confirmed = False
            confirmed_at = 0.0
            journal_updated = False
            failure = ("not_confirmed", "未收到发送确认，已跳过重试")
            try:
                preview, self._preview = self._preview, None
                args = (source, limit, base_key, title, url, score, min_score, tuple(self.owners()), self.route_mode)
                if preview and preview[0] == args and 0 <= self.clock() - preview[1] <= 30:
                    if self.daily_limit <= 0:
                        audit("daily_limit", "今日分享已暂停，总配额为 0")
                        return False
                    eligible = await self._check_route(title, url, audit, [], preview[2])
                else:
                    eligible = await self._eligible(source, limit, base_key, title, url,
                                                    score=score, min_score=min_score, item_id=item_id)
                if not eligible:
                    return False
                target, _, companion_ready, recent_activity = eligible
                if expected_target is not None and target != expected_target:
                    audit("route_changed", "接收渠道已变更，取消本次分享")
                    return False
                if can_dispatch is not None and not can_dispatch():
                    audit("revoked", "发送条件已变更，取消本次分享")
                    return False
                reserved = False

                def before_dispatch():
                    nonlocal reserved, failure
                    expected = share_target(
                        *self.owners(), self.route_mode,
                        recent_activity=recent_activity, context=self.context,
                    )
                    if (not self.daily_limit or target != expected
                            or (can_dispatch is not None and not can_dispatch())):
                        failure = ("revoked", "发送条件已变更，取消本次分享")
                        return False
                    # Preserve unknown outcomes. Only an explicit rejection releases the key.
                    # 原链跟随已确认的正文，即使间隔 1.2 秒后进入免打扰窗。
                    if not reserved:
                        if not companion_ready and in_window(
                                datetime.fromtimestamp(self.clock()), self.sleep_start, self.sleep_end):
                            failure = ("quiet_hours", "处于夜间免打扰时段")
                            return False
                        self._flush_receipts()
                        day = datetime.fromtimestamp(self.clock()).date().isoformat()
                        with closing(self._connect()) as db, db:
                            latest = db.execute("SELECT MAX(sent_at) FROM surf_shares").fetchone()[0] or 0
                            if max(latest, self._companion_at) > self.clock() - COOLDOWN:
                                failure = ("cooldown", _COOLDOWN_HINT)
                                return False
                            total, used = db.execute(f"""
                                SELECT COUNT(*), COUNT(CASE WHEN ({_SOURCE_SQL}) = ? THEN 1 END)
                                FROM surf_shares WHERE day = ? AND sent_at IS NOT NULL
                                """, (source, day)).fetchone()
                            if total >= self.daily_limit:
                                failure = ("daily_limit", f"今日分享总配额已满 {total}/{self.daily_limit}")
                                return False
                            cap = self._limit(source, limit)
                            if used >= cap:
                                failure = ("source_limit", f"今日{_SOURCE_LABELS[source]}配额已满 {used}/{cap}")
                                return False
                            reserved = db.execute("""
                                INSERT OR IGNORE INTO surf_shares
                                    (operation_key, day, source, title, url, summary, target_umo)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                """, (base_key, day, source, title, url, summary, target)).rowcount == 1
                            if not reserved:
                                failure = ("duplicate_key", "这条内容已有发送记录")
                    return reserved

                def mark_sent():
                    nonlocal confirmed, confirmed_at
                    sent_at = self.clock()
                    sent_day = datetime.fromtimestamp(sent_at).date().isoformat()
                    self._preview = None
                    self._pending[self.path] = (sent_day, sent_at, base_key)
                    try:
                        self._flush_receipts()
                    except (OSError, sqlite3.Error) as error:
                        logger.warning("Confirmed share ledger update deferred (%s)", type(error).__name__)
                    confirmed = True
                    confirmed_at = sent_at
                    audit("sent", "已确认发送分享正文")

                qq, wechat = self.owners()
                try:
                    result = await send_share_two_part(
                        self.context, target, text, url, base_key, mark_sent, still_owner=before_dispatch,
                        card=card if self.qq_video_card and target == qq and target != wechat else None,
                        summary=summary, receipt=receipt,
                    )
                except ShareRejected:
                    if reserved and not confirmed:
                        with closing(self._connect()) as db, db:
                            db.execute("DELETE FROM surf_shares WHERE operation_key=? AND sent_at IS NULL", (base_key,))
                        audit("rejected", "正文发送被明确拒绝，已释放本次占位")
                    return False
                if confirmed and (journal := getattr(self, "surf_journal", None)) is not None:
                    try:
                        journal_kwargs = {
                            "takeaway": summary,
                            "score": score,
                            "delivered_at": confirmed_at,
                        }
                        if book_id:
                            journal_kwargs["book_id"] = book_id
                        if chapter_idx is not None:
                            journal_kwargs["chapter_idx"] = chapter_idx
                        await asyncio.to_thread(
                            journal.mark_shared,
                            source,
                            journal_title or title,
                            **journal_kwargs,
                        )
                        journal_updated = True
                    except Exception as error:
                        logger.debug("Surf journal share update skipped (%s)", type(error).__name__)
                if not confirmed:
                    audit(*failure)
                return result
            except asyncio.CancelledError:
                if confirmed and not journal_updated and (journal := getattr(self, "surf_journal", None)) is not None:
                    try:
                        journal_kwargs = {
                            "takeaway": summary,
                            "score": score,
                            "delivered_at": confirmed_at,
                        }
                        if book_id:
                            journal_kwargs["book_id"] = book_id
                        if chapter_idx is not None:
                            journal_kwargs["chapter_idx"] = chapter_idx
                        await finish_thread(
                            journal.mark_shared,
                            source,
                            journal_title or title,
                            **journal_kwargs,
                        )
                    except Exception as error:
                        logger.debug("Surf journal share update skipped (%s)", type(error).__name__)
                if not confirmed:
                    audit("cancelled", "分享任务已取消，未确认发送")
                raise
            except (OSError, sqlite3.Error, TimeoutError) as error:
                logger.warning("Share delivery interrupted (%s)", type(error).__name__)
                if not confirmed:
                    audit("delivery_error", "分享检查或发送中断，未确认发送")
                return False

