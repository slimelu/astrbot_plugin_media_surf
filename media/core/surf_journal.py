"""Lightweight WAL SQLite surf journal and owner-private afterglow card renderer."""

from __future__ import annotations

import math
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from threading import RLock
from typing import Any

from .sqlite import connect
from .tasks import finish_thread

VALID_SOURCES = frozenset({"bili", "tieba", "douyin", "xhs", "hot_topics", "novel"})
_SOURCE_ALIASES = {
    "hot": "hot_topics",
    "bili_surf": "bili",
    "douyin_surf": "douyin",
    "xhs_surf": "xhs",
    "tieba_dive": "tieba",
    "novel_read": "novel",
}
_SOURCE_LABELS = {
    "bili": "B站",
    "tieba": "贴吧",
    "douyin": "抖音",
    "xhs": "小红书",
    "hot_topics": "热榜",
    "novel": "追书",
}
RETENTION_SECONDS = 7 * 86400
AFTERGLOW_WINDOW_HOURS = 12.0
AFTERGLOW_MAX_CHARS = 450
BOOK_TITLE_MAX_CHARS = 160
LEGACY_BOOK_TITLE_MAX_CHARS = 120
BOOK_ID_MAX_CHARS = 120

_URL_OR_CTRL_RE = re.compile(r"https?://\S+|[<>|\x00-\x1f\x7f]")
_SECRET_RE = re.compile(
    r"(?i)(?:cookie|sessdata|bili_jct|bduss|stoken|xsec[_-]?token|api[_-]?key|access[_-]?token|secret|password)\s*[:=]\s*\S+"
    r"|\[CQ:[^\]]*\]"
)
_HAN_RE = re.compile(r"[\u3400-\u9fff]+")
_CHAPTER_NUM_RE = re.compile(r"第\s*(\d+)\s*章")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS surf_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    takeaway TEXT NOT NULL,
    score REAL,
    mood_tag TEXT NOT NULL DEFAULT '',
    spark_keywords TEXT NOT NULL DEFAULT '',
    shared INTEGER NOT NULL DEFAULT 0,
    delivered_at REAL,
    book_title TEXT NOT NULL DEFAULT '',
    chapter_idx INTEGER,
    book_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_surf_journal_ts ON surf_journal(ts DESC);
CREATE INDEX IF NOT EXISTS idx_surf_journal_source_ts ON surf_journal(source, ts DESC);
CREATE INDEX IF NOT EXISTS idx_surf_journal_shared ON surf_journal(shared, delivered_at DESC);
"""


def normalize_source(source: str) -> str:
    raw = str(source or "").strip().lower()
    mapped = _SOURCE_ALIASES.get(raw, raw)
    return mapped if mapped in VALID_SOURCES else ""


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = "".join(c for c in value if not 0xD800 <= ord(c) <= 0xDFFF)
    text = unicodedata.normalize("NFKC", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = _SECRET_RE.sub("", text)
    text = _URL_OR_CTRL_RE.sub(" ", text)
    return " ".join(text.split()).strip()[:limit]


def _title_key(value: str) -> tuple[str, set[str]]:
    norm = unicodedata.normalize("NFKC", str(value or "")).casefold()
    exact = "".join(ch for ch in norm if ch.isalnum())
    pairs = {w[i:i + 2] for w in _HAN_RE.findall(norm) for i in range(len(w) - 1)}
    return exact, pairs


def _legacy_title_keys(title: str) -> set[str]:
    """Return 120-char legacy truncation keys for pre-v3.6.0 rows with empty book_id."""
    clean = _clean_text(title, BOOK_TITLE_MAX_CHARS)
    if not clean:
        return set()
    keys: set[str] = set()
    if len(clean) > LEGACY_BOOK_TITLE_MAX_CHARS:
        k_clean = _title_key(clean[:LEGACY_BOOK_TITLE_MAX_CHARS])[0]
        if k_clean:
            keys.add(k_clean)
    full_key, _ = _title_key(clean)
    if len(full_key) > LEGACY_BOOK_TITLE_MAX_CHARS:
        keys.add(full_key[:LEGACY_BOOK_TITLE_MAX_CHARS])
    return keys


def _same_topic_title(a: str, b: str) -> bool:
    la, pa = _title_key(a)
    lb, pb = _title_key(b)
    if la and la == lb:
        return True
    overlap = len(pa & pb)
    return overlap >= 3 and overlap * 3 >= len(pa | pb) * 2


def _clean_sparks(keywords: Any) -> str:
    if isinstance(keywords, str):
        raw_items = re.split(r"[,，、\s]+", keywords)
    elif isinstance(keywords, (list, tuple, set)):
        raw_items = list(keywords)
    else:
        return ""
    cleaned: list[str] = []
    for item in raw_items:
        token = _clean_text(str(item or ""), 12)
        if 2 <= len(token) <= 12 and token not in cleaned:
            cleaned.append(token)
            if len(cleaned) >= 3:
                break
    return ",".join(cleaned)[:80]


def _clean_score(score: Any) -> float | None:
    if isinstance(score, bool) or type(score) not in (int, float):
        return None
    val = float(score)
    if not math.isfinite(val) or not 0.0 <= val <= 10.0:
        return None
    return round(val, 2)


def _clean_chapter_idx(value: Any) -> int | None:
    if isinstance(value, bool) or type(value) is not int or value < 0:
        return None
    return value


def _extract_chapter_idx(row: dict[str, Any]) -> int | None:
    explicit = _clean_chapter_idx(row.get("chapter_idx"))
    if explicit is not None:
        return explicit
    for field in ("takeaway", "title"):
        raw = row.get(field)
        if isinstance(raw, str) and (m := _CHAPTER_NUM_RE.search(raw)):
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return None


def format_highlight(prefix: str, title: str, takeaway: str, *, max_chars: int = 90) -> str:
    """Format a compact <=max_chars highlight card for the `media:surf` slot."""
    cap = max(20, int(max_chars))
    head = _clean_text(prefix, 16)
    t = _clean_text(title, 36)
    note = _clean_text(takeaway, cap)
    if not t and not note:
        return ""
    if t and note:
        lead = f"{head}《{t}》：" if head else f"《{t}》："
        if len(lead) + 6 > cap:
            budget_t = max(4, cap - len(head) - 16)
            t = t[:budget_t].rstrip()
            lead = f"{head}《{t}》：" if head else f"《{t}》："
        remain = cap - len(lead)
        body = note if len(note) <= remain else note[:max(1, remain - 1)].rstrip(" ，,。.;；:：") + "…"
        return (lead + body)[:cap].strip()
    body = note or t
    lead = f"{head} " if head else ""
    remain = cap - len(lead)
    text = body if len(body) <= remain else body[:max(1, remain - 1)].rstrip(" ，,。.;；:：") + "…"
    return (lead + text)[:cap].strip()


class SurfJournal:
    """Thread-safe single-file WAL SQLite journal for 6-source surfing afterglow."""

    def __init__(self, data_dir: str | Path, *, clock=time.time) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "surf_journal.sqlite3"
        self.clock = clock
        self._lock = RLock()
        self._closed = False
        self.conn = connect(self.path, shared=True)
        try:
            self.conn.executescript(_SCHEMA)
            cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(surf_journal)").fetchall()}
            with self.conn:
                if "book_title" not in cols:
                    self.conn.execute("ALTER TABLE surf_journal ADD COLUMN book_title TEXT NOT NULL DEFAULT ''")
                if "chapter_idx" not in cols:
                    self.conn.execute("ALTER TABLE surf_journal ADD COLUMN chapter_idx INTEGER")
                if "book_id" not in cols:
                    self.conn.execute("ALTER TABLE surf_journal ADD COLUMN book_id TEXT NOT NULL DEFAULT ''")
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_surf_journal_novel "
                    "ON surf_journal(source, book_title, chapter_idx)"
                )
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_surf_journal_novel_book_id "
                    "ON surf_journal(source, book_id, chapter_idx)"
                )
        except BaseException:
            self.conn.close()
            raise

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self.conn.close()

    async def aclose(self) -> None:
        await finish_thread(self.close)

    def _prune_locked(self, now: float) -> int:
        cutoff = now - RETENTION_SECONDS
        return self.conn.execute("DELETE FROM surf_journal WHERE ts < ?", (cutoff,)).rowcount

    def prune(self, *, now: float | None = None) -> int:
        stamp = float(self.clock() if now is None else now)
        with self._lock:
            if self._closed:
                return 0
            with self.conn:
                return self._prune_locked(stamp)

    def record(
        self,
        source: str,
        title: str,
        takeaway: str,
        *,
        score: float | None = None,
        mood_tag: str = "",
        spark_keywords: Any = (),
        shared: bool = False,
        delivered_at: float | None = None,
        ts: float | None = None,
        book_title: str = "",
        chapter_idx: int | None = None,
        book_id: str = "",
    ) -> int:
        src = normalize_source(source)
        if not src:
            return 0
        clean_title = _clean_text(title, BOOK_TITLE_MAX_CHARS)
        clean_takeaway = _clean_text(takeaway, 160)
        if not clean_title and not clean_takeaway:
            return 0
        if not clean_title:
            clean_title = clean_takeaway[:40]
        clean_score = _clean_score(score)
        clean_mood = _clean_text(mood_tag, 24)
        clean_sparks = _clean_sparks(spark_keywords)
        clean_book = _clean_text(book_title, BOOK_TITLE_MAX_CHARS) or (clean_title if src == "novel" else "")
        clean_book_id = _clean_text(book_id, BOOK_ID_MAX_CHARS)
        clean_ch = _clean_chapter_idx(chapter_idx)
        if clean_ch is None and src == "novel":
            clean_ch = _extract_chapter_idx({"title": clean_title, "takeaway": clean_takeaway})
        stamp = float(self.clock() if ts is None else ts)
        shared_flag = 1 if shared else 0
        deliv = float(delivered_at) if (delivered_at is not None and shared_flag) else (stamp if shared_flag else None)
        t_key, _ = _title_key(clean_title)

        with self._lock:
            if self._closed:
                return 0
            with self.conn:
                self._prune_locked(stamp)
                rows = self.conn.execute(
                    "SELECT id, title, takeaway, score, mood_tag, spark_keywords, shared, delivered_at, "
                    "book_title, chapter_idx, book_id "
                    "FROM surf_journal WHERE source = ? AND ts >= ? ORDER BY ts DESC, id DESC LIMIT 40",
                    (src, stamp - 86400),
                ).fetchall()
                for row in rows:
                    row_bid = _clean_text(row["book_id"], BOOK_ID_MAX_CHARS)
                    if clean_book_id and row_bid:
                        same = row_bid == clean_book_id
                    else:
                        row_key, _ = _title_key(row["title"])
                        same = (bool(t_key) and t_key == row_key) or _same_topic_title(clean_title, row["title"])
                    if same:
                        merged_shared = max(int(row["shared"] or 0), shared_flag)
                        merged_deliv = deliv if deliv is not None else row["delivered_at"]
                        merged_takeaway = clean_takeaway or row["takeaway"]
                        merged_score = clean_score if clean_score is not None else row["score"]
                        merged_mood = clean_mood or row["mood_tag"]
                        merged_sparks = clean_sparks or row["spark_keywords"]
                        merged_book = clean_book or row["book_title"]
                        merged_book_id = clean_book_id or row_bid
                        merged_ch = clean_ch if clean_ch is not None else row["chapter_idx"]
                        self.conn.execute(
                            "UPDATE surf_journal SET ts=?, title=?, takeaway=?, score=?, mood_tag=?, "
                            "spark_keywords=?, shared=?, delivered_at=?, book_title=?, chapter_idx=?, book_id=? WHERE id=?",
                            (stamp, clean_title, merged_takeaway, merged_score, merged_mood,
                             merged_sparks, merged_shared, merged_deliv, merged_book, merged_ch, merged_book_id, row["id"]),
                        )
                        return int(row["id"])
                cursor = self.conn.execute(
                    "INSERT INTO surf_journal "
                    "(ts, source, title, takeaway, score, mood_tag, spark_keywords, shared, delivered_at, "
                    "book_title, chapter_idx, book_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (stamp, src, clean_title, clean_takeaway, clean_score, clean_mood,
                     clean_sparks, shared_flag, deliv, clean_book, clean_ch, clean_book_id),
                )
                return int(cursor.lastrowid or 0)

    def mark_shared(
        self,
        source: str,
        title: str,
        *,
        takeaway: str = "",
        score: float | None = None,
        mood_tag: str = "",
        delivered_at: float | None = None,
        ts: float | None = None,
        book_title: str = "",
        chapter_idx: int | None = None,
        book_id: str = "",
    ) -> int:
        src = normalize_source(source)
        if not src:
            return 0
        clean_title = _clean_text(title, BOOK_TITLE_MAX_CHARS)
        clean_takeaway = _clean_text(takeaway, 160)
        if not clean_title and not clean_takeaway:
            return 0
        if not clean_title:
            clean_title = clean_takeaway[:40]
        clean_score = _clean_score(score)
        clean_mood = _clean_text(mood_tag, 24)
        clean_book = _clean_text(book_title, BOOK_TITLE_MAX_CHARS) or (clean_title if src == "novel" else "")
        clean_book_id = _clean_text(book_id, BOOK_ID_MAX_CHARS)
        clean_ch = _clean_chapter_idx(chapter_idx)
        if clean_ch is None and src == "novel":
            clean_ch = _extract_chapter_idx({"title": clean_title, "takeaway": clean_takeaway})
        stamp = float(self.clock() if ts is None else ts)
        deliv = float(stamp if delivered_at is None else delivered_at)
        t_key, _ = _title_key(clean_title)

        with self._lock:
            if self._closed:
                return 0
            with self.conn:
                self._prune_locked(stamp)
                rows = self.conn.execute(
                    "SELECT id, title, takeaway, score, mood_tag, book_title, chapter_idx, book_id "
                    "FROM surf_journal WHERE source = ? AND ts >= ? ORDER BY ts DESC, id DESC LIMIT 60",
                    (src, stamp - 48 * 3600),
                ).fetchall()
                for row in rows:
                    row_bid = _clean_text(row["book_id"], BOOK_ID_MAX_CHARS)
                    if clean_book_id and row_bid:
                        same = row_bid == clean_book_id
                    else:
                        row_key, _ = _title_key(row["title"])
                        same = (bool(t_key) and t_key == row_key) or _same_topic_title(clean_title, row["title"])
                    if same:
                        merged_book = clean_book or row["book_title"]
                        merged_book_id = clean_book_id or row_bid
                        old_ch = row["chapter_idx"]
                        merged_ch = clean_ch if clean_ch is not None else old_ch
                        chapter_changed = clean_ch is not None and clean_ch != old_ch
                        merged_takeaway = (
                            clean_takeaway
                            if clean_takeaway and (not row["takeaway"] or chapter_changed)
                            else (row["takeaway"] or clean_takeaway)
                        )
                        self.conn.execute(
                            "UPDATE surf_journal SET shared=1, delivered_at=?, "
                            "takeaway=?, "
                            "score=COALESCE(score, ?), "
                            "mood_tag=CASE WHEN mood_tag='' THEN ? ELSE mood_tag END, "
                            "book_title=?, chapter_idx=?, book_id=? "
                            "WHERE id=?",
                            (deliv, merged_takeaway, clean_score, clean_mood, merged_book, merged_ch, merged_book_id, row["id"]),
                        )
                        return int(row["id"])
                cursor = self.conn.execute(
                    "INSERT INTO surf_journal "
                    "(ts, source, title, takeaway, score, mood_tag, spark_keywords, shared, delivered_at, "
                    "book_title, chapter_idx, book_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, '', 1, ?, ?, ?, ?)",
                    (stamp, src, clean_title, clean_takeaway, clean_score, clean_mood, deliv, clean_book, clean_ch, clean_book_id),
                )
                return int(cursor.lastrowid or 0)

    def revoke_novel_ahead(self, book_title: str, max_chapter_idx: int, *, book_id: str = "") -> int:
        """Delete novel journal entries for `book_id`/`book_title` beyond `max_chapter_idx` (or lacking a chapter number)."""
        target_bid = _clean_text(book_id, BOOK_ID_MAX_CHARS)
        target_key, _ = _title_key(_clean_text(book_title, BOOK_TITLE_MAX_CHARS))
        legacy_target_keys = _legacy_title_keys(book_title)
        if not target_bid and not target_key:
            return 0
        cap = max(0, int(max_chapter_idx))
        with self._lock:
            if self._closed:
                return 0
            with self.conn:
                rows = self.conn.execute(
                    "SELECT id, title, takeaway, book_title, chapter_idx, book_id FROM surf_journal WHERE source = 'novel'"
                ).fetchall()
                to_delete: list[int] = []
                for row in rows:
                    row_bid = _clean_text(row["book_id"], BOOK_ID_MAX_CHARS)
                    if target_bid and row_bid:
                        if row_bid != target_bid:
                            continue
                    else:
                        if not target_key and not legacy_target_keys:
                            continue
                        keys = {
                            _title_key(_clean_text(row["title"], BOOK_TITLE_MAX_CHARS))[0],
                            _title_key(_clean_text(row["book_title"], BOOK_TITLE_MAX_CHARS))[0],
                        } - {""}
                        match_keys = ({target_key} if target_key else set()) | (legacy_target_keys if not row_bid else set())
                        if not (keys & match_keys):
                            continue
                    ch = _extract_chapter_idx(dict(row))
                    if ch is None or ch > cap:
                        to_delete.append(int(row["id"]))
                if not to_delete:
                    return 0
                placeholders = ",".join("?" for _ in to_delete)
                return self.conn.execute(
                    f"DELETE FROM surf_journal WHERE id IN ({placeholders})",
                    to_delete,
                ).rowcount

    def recent(self, *, now: float | None = None, window_hours: float = AFTERGLOW_WINDOW_HOURS, limit: int = 50) -> list[dict[str, Any]]:
        stamp = float(self.clock() if now is None else now)
        cutoff = stamp - max(0.1, float(window_hours)) * 3600.0
        cap = max(1, min(200, int(limit)))
        with self._lock:
            if self._closed:
                return []
            rows = self.conn.execute(
                "SELECT id, ts, source, title, takeaway, score, mood_tag, spark_keywords, shared, delivered_at, "
                "book_title, chapter_idx, book_id "
                "FROM surf_journal WHERE ts >= ? OR (shared = 1 AND delivered_at >= ?) "
                "ORDER BY COALESCE(delivered_at, ts) DESC, ts DESC, id DESC LIMIT ?",
                (cutoff, cutoff, cap),
            ).fetchall()
        return [dict(row) for row in rows]

    def render_afterglow(
        self,
        *,
        now: float | None = None,
        window_hours: float = AFTERGLOW_WINDOW_HOURS,
        max_chars: int = AFTERGLOW_MAX_CHARS,
        exclude_novel_titles: tuple[str, ...] | list[str] = (),
        exclude_novel_book_ids: tuple[str, ...] | list[str] = (),
        buddy_progress: dict[str, int] | None = None,
        buddy_progress_by_id: dict[str, int] | None = None,
    ) -> str:
        """Render a balanced <=450-char multi-source afterglow card for owner private chat."""
        cap = max(0, int(max_chars))
        if cap < 30:
            return ""
        stamp = float(self.clock() if now is None else now)
        cutoff = stamp - max(0.1, float(window_hours)) * 3600.0
        rows = self.recent(now=stamp, window_hours=window_hours, limit=60)
        if not rows:
            return ""

        excluded_novels = {
            _title_key(_clean_text(t, BOOK_TITLE_MAX_CHARS))[0]
            for t in exclude_novel_titles
            if isinstance(t, str) and t.strip()
        }
        excluded_novels.discard("")
        legacy_excluded_novels: set[str] = set()
        for t in exclude_novel_titles:
            if isinstance(t, str) and t.strip():
                legacy_excluded_novels.update(_legacy_title_keys(t))
        excluded_book_ids = {
            _clean_text(bid, BOOK_ID_MAX_CHARS)
            for bid in exclude_novel_book_ids
            if isinstance(bid, str) and bid.strip()
        }
        excluded_book_ids.discard("")
        buddy_caps: dict[str, int] = {}
        legacy_buddy_caps: dict[str, int] = {}
        if isinstance(buddy_progress, dict):
            for b_title, b_idx in buddy_progress.items():
                if isinstance(b_title, str) and b_title.strip() and not isinstance(b_idx, bool) and type(b_idx) is int:
                    cap_val = max(0, b_idx)
                    bk = _title_key(_clean_text(b_title, BOOK_TITLE_MAX_CHARS))[0]
                    if bk:
                        buddy_caps[bk] = min(buddy_caps[bk], cap_val) if bk in buddy_caps else cap_val
                    for lk in _legacy_title_keys(b_title):
                        legacy_buddy_caps[lk] = min(legacy_buddy_caps[lk], cap_val) if lk in legacy_buddy_caps else cap_val
        buddy_caps_by_id: dict[str, int] = {}
        has_buddy_id_map = isinstance(buddy_progress_by_id, dict)
        if has_buddy_id_map:
            for b_id, b_idx in buddy_progress_by_id.items():
                if isinstance(b_id, str) and b_id.strip() and not isinstance(b_idx, bool) and type(b_idx) is int:
                    cid = _clean_text(b_id, BOOK_ID_MAX_CHARS)
                    if cid:
                        buddy_caps_by_id[cid] = min(buddy_caps_by_id[cid], max(0, b_idx)) if cid in buddy_caps_by_id else max(0, b_idx)

        def _novel_keys(row: dict[str, Any]) -> set[str]:
            return {
                _title_key(_clean_text(str(row.get("title") or ""), BOOK_TITLE_MAX_CHARS))[0],
                _title_key(_clean_text(str(row.get("book_title") or ""), BOOK_TITLE_MAX_CHARS))[0],
            } - {""}

        def _novel_spoiler_blocked(row: dict[str, Any]) -> bool:
            if row.get("source") != "novel":
                return False
            row_bid = _clean_text(row.get("book_id"), BOOK_ID_MAX_CHARS)
            if row_bid and has_buddy_id_map:
                if row_bid in buddy_caps_by_id:
                    ch = _extract_chapter_idx(row)
                    return ch is None or ch > buddy_caps_by_id[row_bid]
                return False
            row_keys = _novel_keys(row)
            if not row_bid:
                if not row_keys and (buddy_caps or buddy_caps_by_id):
                    return True
                if buddy_caps_by_id and not buddy_caps:
                    ch = _extract_chapter_idx(row)
                    if ch is None or ch > min(buddy_caps_by_id.values()):
                        return True
            for bk in row_keys:
                if bk in buddy_caps:
                    ch = _extract_chapter_idx(row)
                    if ch is None or ch > buddy_caps[bk]:
                        return True
                if not row_bid and bk in legacy_buddy_caps:
                    ch = _extract_chapter_idx(row)
                    if ch is None or ch > legacy_buddy_caps[bk]:
                        return True
            return False

        def _novel_shelf_excluded(row: dict[str, Any]) -> bool:
            if row.get("source") != "novel":
                return False
            row_bid = _clean_text(row.get("book_id"), BOOK_ID_MAX_CHARS)
            if row_bid and excluded_book_ids:
                return row_bid in excluded_book_ids
            row_keys = _novel_keys(row)
            if excluded_novels and (row_keys & excluded_novels):
                return True
            if not row_bid and legacy_excluded_novels and (row_keys & legacy_excluded_novels):
                return True
            return False

        # Deduplicate across sources while preferring shared and higher-scored/newer items.
        ordered = sorted(
            rows,
            key=lambda r: (
                int(bool(r.get("shared")) and (r.get("delivered_at") or 0) >= cutoff),
                float(r["score"]) if r.get("score") is not None else 5.0,
                float(r.get("ts") or 0.0),
            ),
            reverse=True,
        )
        deduped: list[dict[str, Any]] = []
        for row in ordered:
            if _novel_spoiler_blocked(row) or _novel_shelf_excluded(row):
                continue
            title = str(row.get("title") or "")
            if any(_same_topic_title(title, kept["title"]) for kept in deduped):
                continue
            deduped.append(row)

        shared_recent = [
            r for r in rows
            if r.get("shared") and float(r.get("delivered_at") or 0.0) >= cutoff
            and not _novel_spoiler_blocked(r)
        ]
        shared_recent.sort(key=lambda r: float(r.get("delivered_at") or r.get("ts") or 0.0), reverse=True)

        if not deduped and not shared_recent:
            return ""

        # Balance across sources via round-robin (newest source first).
        by_source: dict[str, list[dict[str, Any]]] = {}
        for row in deduped:
            by_source.setdefault(row["source"], []).append(row)
        source_order = sorted(
            by_source.keys(),
            key=lambda s: max(float(item.get("ts") or 0.0) for item in by_source[s]),
            reverse=True,
        )
        balanced: list[dict[str, Any]] = []
        depth = 0
        while len(balanced) < 8:
            added_any = False
            for src in source_order:
                bucket = by_source[src]
                if depth < len(bucket):
                    if src == "novel" and (excluded_novels or excluded_book_ids) and depth >= 1:
                        continue
                    balanced.append(bucket[depth])
                    added_any = True
                    if len(balanced) >= 8:
                        break
            if not added_any:
                break
            depth += 1

        header = "[近期冲浪余温(12h内)]"
        tail = ""
        if shared_recent:
            top = shared_recent[0]
            s_label = _SOURCE_LABELS.get(top["source"], top["source"])
            s_title = _clean_text(top["title"], 22)
            tail = f"刚主动分享过[{s_label}]《{s_title}》，被追问请顺着聊别失忆。"

        reserved = len(header) + (1 + len(tail) if tail else 0)
        if reserved > cap:
            return (header + ("\n" + tail if tail else ""))[:cap]

        lines: list[str] = []
        used = reserved
        for row in balanced:
            label = _SOURCE_LABELS.get(row["source"], row["source"])
            tag = f"{label}·已分享" if (row.get("shared") and float(row.get("delivered_at") or 0.0) >= cutoff) else label
            title = _clean_text(row.get("title"), 24)
            takeaway = _clean_text(row.get("takeaway"), 48)
            mood = _clean_text(row.get("mood_tag"), 8)
            if takeaway and title and title in takeaway:
                body = takeaway
            elif title and takeaway:
                body = f"《{title}》{takeaway}"
            else:
                body = f"《{title}》" if title else takeaway
            if mood and len(body) + len(mood) + 3 <= 76:
                body = f"{body}({mood})"
            line = f"- [{tag}] {body}"
            if len(line) > 84:
                line = line[:83].rstrip(" ，,。.;；:：") + "…"
            if used + 1 + len(line) <= cap:
                lines.append(line)
                used += 1 + len(line)
            elif not lines:
                avail = cap - used - 1
                if avail >= 12:
                    lines.append(line[:avail - 1].rstrip() + "…")
                break
            else:
                break

        if not lines and not tail:
            return ""
        parts = [header, *lines]
        if tail:
            parts.append(tail)
        rendered = "\n".join(parts)
        return rendered[:cap]

    async def arecord(self, *args, **kwargs) -> int:
        return await finish_thread(self.record, *args, **kwargs)

    async def amark_shared(self, *args, **kwargs) -> int:
        return await finish_thread(self.mark_shared, *args, **kwargs)

    async def arender_afterglow(self, *args, **kwargs) -> str:
        return await finish_thread(self.render_afterglow, *args, **kwargs)

    async def arevoke_novel_ahead(self, book_title: str, max_chapter_idx: int, *, book_id: str = "") -> int:
        return await finish_thread(self.revoke_novel_ahead, book_title, max_chapter_idx, book_id=book_id)
