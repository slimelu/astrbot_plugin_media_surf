"""Independent SQLite store (`novel_read.sqlite3`) for books, chapters, notes, and source health."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import time
from typing import Any
import uuid

from ..core.sqlite import connect

VALID_KINDS = frozenset({"novel", "short"})
VALID_MODES = frozenset({"solo", "buddy"})
VALID_STATUSES = frozenset({"reading", "shelved", "finished"})
VALID_SOURCE_TYPES = frozenset({"local", "static", "reader", "seed", "wikisource"})
BAD_SOURCE_TTL_SECONDS = 7 * 86400
BAD_SOURCE_BLOCK_THRESHOLD = 2


def _norm_title_key(title: str) -> str:
    return re.sub(r"[\s《》〈〉「」『』【】()（）·:：\-_]+", "", (title or "").strip()).casefold()


def _norm_source_url(source_url: str) -> str:
    return (source_url or "").strip().rstrip("/").casefold()


class NovelStore:
    """Dedicated SQLite persistence isolated from `private_companion` and `memory_companion`."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = (self.data_dir / "novel_read.sqlite3").resolve()
        self._init_schema()

    def _connect(self):
        db = connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def _init_schema(self) -> None:
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS books (
                    book_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'novel',
                    mode TEXT NOT NULL DEFAULT 'solo',
                    status TEXT NOT NULL DEFAULT 'reading',
                    famous INTEGER NOT NULL DEFAULT 0,
                    favor_score INTEGER NOT NULL DEFAULT 0,
                    total_chapters INTEGER NOT NULL DEFAULT 0,
                    reader_chapter_idx INTEGER NOT NULL DEFAULT 0,
                    user_chapter_idx INTEGER NOT NULL DEFAULT 0,
                    impression_text TEXT NOT NULL DEFAULT '',
                    impression_chapter_idx INTEGER NOT NULL DEFAULT 0,
                    source_type TEXT NOT NULL DEFAULT 'local',
                    source_meta_json TEXT NOT NULL DEFAULT '{}',
                    companion_ref_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_books_status_updated ON books (status, updated_at DESC);

                CREATE TABLE IF NOT EXISTS chapters (
                    book_id TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                    chapter_idx INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    char_count INTEGER NOT NULL DEFAULT 0,
                    fetched_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (book_id, chapter_idx)
                );

                CREATE TABLE IF NOT EXISTS notes (
                    note_id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                    chapter_idx INTEGER NOT NULL,
                    chapter_title TEXT NOT NULL DEFAULT '',
                    note_text TEXT NOT NULL,
                    quote_text TEXT NOT NULL DEFAULT '',
                    favor_delta INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notes_book_chapter ON notes (book_id, chapter_idx DESC, created_at DESC);

                CREATE TABLE IF NOT EXISTS source_health (
                    source_url TEXT PRIMARY KEY,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    cooldown_until REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS bad_sources (
                    source_url TEXT NOT NULL,
                    book_title TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    fails INTEGER NOT NULL DEFAULT 0,
                    blocked_until REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (source_url, book_title)
                );
                CREATE INDEX IF NOT EXISTS idx_bad_sources_blocked ON bad_sources (source_url, blocked_until);

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_book(row) -> dict[str, Any]:
        d = dict(row)
        d["famous"] = bool(d.get("famous"))
        for col, out_key in (("source_meta_json", "source_meta"), ("companion_ref_json", "companion_ref")):
            try:
                parsed = json.loads(d.get(col) or "{}")
                d[out_key] = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                d[out_key] = {}
        return d

    def create_book(
        self,
        *,
        title: str,
        author: str = "",
        kind: str = "novel",
        mode: str = "solo",
        status: str = "reading",
        famous: bool = False,
        total_chapters: int = 0,
        source_type: str = "local",
        source_meta: dict[str, Any] | None = None,
        companion_ref: dict[str, Any] | None = None,
        book_id: str | None = None,
    ) -> dict[str, Any]:
        kind = kind if kind in VALID_KINDS else "novel"
        mode = mode if mode in VALID_MODES else "solo"
        status = status if status in VALID_STATUSES else "reading"
        source_type = source_type if source_type in VALID_SOURCE_TYPES else "local"
        now = time.time()
        bid = book_id or ("bk_" + uuid.uuid4().hex[:12])
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO books (
                    book_id, title, author, kind, mode, status, famous, favor_score,
                    total_chapters, reader_chapter_idx, user_chapter_idx,
                    impression_text, impression_chapter_idx,
                    source_type, source_meta_json, companion_ref_json, updated_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, '', 0, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    title.strip()[:160],
                    author.strip()[:80],
                    kind,
                    mode,
                    status,
                    1 if famous else 0,
                    max(0, int(total_chapters)),
                    source_type,
                    json.dumps(source_meta or {}, ensure_ascii=False),
                    json.dumps(companion_ref or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_book(bid)  # type: ignore[return-value]

    def create_book_with_chapters(
        self,
        *,
        title: str,
        author: str = "",
        kind: str = "novel",
        mode: str = "solo",
        status: str = "reading",
        famous: bool = False,
        source_type: str = "local",
        source_meta: dict[str, Any] | None = None,
        companion_ref: dict[str, Any] | None = None,
        chapters: list[dict[str, Any]],
        book_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Atomically create a book and its chapters in a single SQLite transaction."""
        kind = kind if kind in VALID_KINDS else "novel"
        mode = mode if mode in VALID_MODES else "solo"
        status = status if status in VALID_STATUSES else "reading"
        source_type = source_type if source_type in VALID_SOURCE_TYPES else "local"
        ts = float(now if now is not None else time.time())
        bid = book_id or ("bk_" + uuid.uuid4().hex[:12])
        rows = []
        for ch in chapters:
            idx = int(ch["chapter_idx"])
            ch_title = str(ch.get("title") or f"第{idx}章").strip()[:160]
            content = str(ch.get("content") or "")
            fetched_at = float(ch.get("fetched_at", ts if content else 0.0))
            rows.append((bid, idx, ch_title, content, len(content), fetched_at))
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO books (
                    book_id, title, author, kind, mode, status, famous, favor_score,
                    total_chapters, reader_chapter_idx, user_chapter_idx,
                    impression_text, impression_chapter_idx,
                    source_type, source_meta_json, companion_ref_json, updated_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, '', 0, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    title.strip()[:160],
                    author.strip()[:80],
                    kind,
                    mode,
                    status,
                    1 if famous else 0,
                    len(rows),
                    source_type,
                    json.dumps(source_meta or {}, ensure_ascii=False),
                    json.dumps(companion_ref or {}, ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            if rows:
                db.executemany(
                    """
                    INSERT INTO chapters (book_id, chapter_idx, title, content, char_count, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id, chapter_idx) DO UPDATE SET
                        title = excluded.title,
                        content = excluded.content,
                        char_count = excluded.char_count,
                        fetched_at = excluded.fetched_at
                    """,
                    rows,
                )
            total, = db.execute("SELECT COUNT(*) FROM chapters WHERE book_id = ?", (bid,)).fetchone()
            db.execute("UPDATE books SET total_chapters = ?, updated_at = ? WHERE book_id = ?", (total, ts, bid))
        return self.get_book(bid)  # type: ignore[return-value]

    def apply_source_switch_atomic(
        self,
        book_id: str,
        *,
        source_type: str,
        source_meta: dict[str, Any],
        from_chapter_idx: int,
        new_chapters: list[dict[str, Any]],
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically update book source metadata, wipe stale unread chapters >= from_chapter_idx, and write aligned TOC."""
        ts = float(now if now is not None else time.time())
        clean_type = source_type if source_type in VALID_SOURCE_TYPES else "reader"
        start_idx = max(1, int(from_chapter_idx))
        rows = []
        for ch in new_chapters:
            idx = int(ch["chapter_idx"])
            if idx < start_idx:
                continue
            ch_title = str(ch.get("title") or f"第{idx}章").strip()[:160]
            content = str(ch.get("content") or "")
            fetched_at = float(ch.get("fetched_at", ts if content else 0.0))
            rows.append((book_id, idx, ch_title, content, len(content), fetched_at))
        with closing(self._connect()) as db, db:
            exists = db.execute("SELECT 1 FROM books WHERE book_id = ?", (book_id,)).fetchone()
            if not exists:
                return None
            db.execute(
                "DELETE FROM chapters WHERE book_id = ? AND chapter_idx >= ?",
                (book_id, start_idx),
            )
            if rows:
                db.executemany(
                    """
                    INSERT INTO chapters (book_id, chapter_idx, title, content, char_count, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id, chapter_idx) DO UPDATE SET
                        title = excluded.title,
                        content = excluded.content,
                        char_count = excluded.char_count,
                        fetched_at = excluded.fetched_at
                    """,
                    rows,
                )
            total, = db.execute("SELECT COUNT(*) FROM chapters WHERE book_id = ?", (book_id,)).fetchone()
            db.execute(
                """
                UPDATE books
                SET source_type = ?, source_meta_json = ?, total_chapters = ?, updated_at = ?
                WHERE book_id = ?
                """,
                (
                    clean_type,
                    json.dumps(source_meta or {}, ensure_ascii=False),
                    total,
                    ts,
                    book_id,
                ),
            )
        return self.get_book(book_id)

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM books WHERE book_id = ?", (book_id,)).fetchone()
        return self._row_to_book(row) if row else None

    def find_book(self, query: str) -> dict[str, Any] | None:
        q = (query or "").strip()
        if not q:
            return None
        direct = self.get_book(q)
        if direct:
            return direct
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM books WHERE lower(title) = lower(?) ORDER BY updated_at DESC LIMIT 1",
                (q,),
            ).fetchone()
            if not row:
                row = db.execute(
                    "SELECT * FROM books WHERE lower(title) LIKE lower(?) ORDER BY updated_at DESC LIMIT 1",
                    (f"%{q}%",),
                ).fetchone()
        return self._row_to_book(row) if row else None

    def find_by_seed_id(self, seed_id: str) -> dict[str, Any] | None:
        for book in self.list_books(kind="short", limit=200):
            if book.get("source_type") == "seed" and book.get("source_meta", {}).get("seed_id") == seed_id:
                return book
        return None

    def find_by_catalog_key(self, catalog_key: str) -> dict[str, Any] | None:
        key = (catalog_key or "").strip()
        if not key:
            return None
        for book in self.list_books(limit=500):
            if str((book.get("source_meta") or {}).get("catalog_key") or "").strip() == key:
                return book
        return None

    def has_book_title(self, title: str) -> bool:
        target = _norm_title_key(title)
        if not target:
            return False
        for book in self.list_books(limit=500):
            bt = _norm_title_key(str(book.get("title") or ""))
            if not bt:
                continue
            if bt == target or bt.startswith(target + "节选") or target.startswith(bt + "节选"):
                return True
        return False

    def list_books(
        self,
        *,
        status: str = "",
        kind: str = "",
        mode: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if status in VALID_STATUSES:
            clauses.append("status = ?")
            args.append(status)
        if kind in VALID_KINDS:
            clauses.append("kind = ?")
            args.append(kind)
        if mode in VALID_MODES:
            clauses.append("mode = ?")
            args.append(mode)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM books {where} ORDER BY updated_at DESC LIMIT ?"
        args.append(max(1, min(500, int(limit))))
        with closing(self._connect()) as db:
            rows = db.execute(sql, args).fetchall()
        return [self._row_to_book(r) for r in rows]

    def update_book(self, book_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "title",
            "author",
            "kind",
            "mode",
            "status",
            "famous",
            "favor_score",
            "total_chapters",
            "reader_chapter_idx",
            "user_chapter_idx",
            "impression_text",
            "impression_chapter_idx",
            "source_type",
            "source_meta",
            "companion_ref",
        }
        sets: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "kind" and v not in VALID_KINDS:
                continue
            if k == "mode" and v not in VALID_MODES:
                continue
            if k == "status" and v not in VALID_STATUSES:
                continue
            if k == "source_type" and v not in VALID_SOURCE_TYPES:
                continue
            if k == "famous":
                sets.append("famous = ?")
                vals.append(1 if v else 0)
            elif k == "source_meta":
                sets.append("source_meta_json = ?")
                vals.append(json.dumps(v or {}, ensure_ascii=False))
            elif k == "companion_ref":
                sets.append("companion_ref_json = ?")
                vals.append(json.dumps(v or {}, ensure_ascii=False))
            elif k == "impression_text":
                sets.append("impression_text = ?")
                vals.append(str(v or "").strip()[:200])
            else:
                sets.append(f"{k} = ?")
                vals.append(v)
        if not sets:
            return self.get_book(book_id)
        sets.append("updated_at = ?")
        vals.append(time.time())
        vals.append(book_id)
        with closing(self._connect()) as db, db:
            db.execute(f"UPDATE books SET {', '.join(sets)} WHERE book_id = ?", vals)
        return self.get_book(book_id)

    def delete_book(self, book_id: str) -> bool:
        with closing(self._connect()) as db, db:
            cur = db.execute("DELETE FROM books WHERE book_id = ?", (book_id,))
            return cur.rowcount > 0

    def upsert_chapters(self, book_id: str, chapters: list[dict[str, Any]]) -> int:
        now = time.time()
        rows = []
        for ch in chapters:
            idx = int(ch["chapter_idx"])
            title = str(ch.get("title") or f"第{idx}章").strip()[:160]
            content = str(ch.get("content") or "")
            fetched_at = float(ch.get("fetched_at", now if content else 0.0))
            rows.append((book_id, idx, title, content, len(content), fetched_at))
        if not rows:
            return 0
        with closing(self._connect()) as db, db:
            db.executemany(
                """
                INSERT INTO chapters (book_id, chapter_idx, title, content, char_count, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(book_id, chapter_idx) DO UPDATE SET
                    title = excluded.title,
                    content = CASE WHEN excluded.content != '' THEN excluded.content ELSE chapters.content END,
                    char_count = CASE WHEN excluded.content != '' THEN excluded.char_count ELSE chapters.char_count END,
                    fetched_at = CASE WHEN excluded.content != '' THEN excluded.fetched_at ELSE chapters.fetched_at END
                """,
                rows,
            )
            total, = db.execute("SELECT COUNT(*) FROM chapters WHERE book_id = ?", (book_id,)).fetchone()
            db.execute(
                "UPDATE books SET total_chapters = ?, updated_at = ? WHERE book_id = ?",
                (total, now, book_id),
            )
        return len(rows)

    def get_chapter(self, book_id: str, chapter_idx: int) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM chapters WHERE book_id = ? AND chapter_idx = ?",
                (book_id, int(chapter_idx)),
            ).fetchone()
        return dict(row) if row else None

    def clear_chapter_content(self, book_id: str, chapter_idx: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE chapters SET content = '', char_count = 0, fetched_at = 0 WHERE book_id = ? AND chapter_idx = ?",
                (book_id, int(chapter_idx)),
            )

    def list_chapters(self, book_id: str, *, include_content: bool = False) -> list[dict[str, Any]]:
        cols = "*" if include_content else "book_id, chapter_idx, title, char_count, fetched_at"
        with closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT {cols} FROM chapters WHERE book_id = ? ORDER BY chapter_idx ASC",
                (book_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def commit_chapter_progress(
        self,
        *,
        book_id: str,
        chapter_idx: int,
        chapter_title: str,
        note_text: str,
        quote_text: str = "",
        favor_delta: int = 0,
        new_favor_score: int,
        finished: bool = False,
        impression_text: str | None = None,
        impression_chapter_idx: int | None = None,
        daily_day: str = "",
        daily_delta: int = 0,
        weekly_week: str = "",
        weekly_short_delta: int = 0,
        now: float | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Atomically commit chapter note, progress, optional finished/impression state, and quota counters."""
        nid = "nt_" + uuid.uuid4().hex[:12]
        delta = max(-1, min(1, int(favor_delta)))
        ts = float(time.time() if now is None else now)
        ch_idx = int(chapter_idx)
        ch_title = chapter_title.strip()[:160]
        clean_note = note_text.strip()[:300]
        clean_quote = quote_text.strip()[:300]

        sets = ["reader_chapter_idx = ?", "favor_score = ?", "updated_at = ?"]
        vals: list[Any] = [ch_idx, int(new_favor_score), ts]
        if finished:
            sets.append("status = ?")
            vals.append("finished")
        if impression_text is not None:
            sets.append("impression_text = ?")
            vals.append(str(impression_text).strip()[:200])
        if impression_chapter_idx is not None:
            sets.append("impression_chapter_idx = ?")
            vals.append(int(impression_chapter_idx))
        vals.append(book_id)

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                INSERT INTO notes (note_id, book_id, chapter_idx, chapter_title, note_text, quote_text, favor_delta, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (nid, book_id, ch_idx, ch_title, clean_note, clean_quote, delta, ts),
            )
            db.execute(f"UPDATE books SET {', '.join(sets)} WHERE book_id = ?", vals)

            if daily_day and daily_delta > 0:
                row = db.execute("SELECT value FROM meta WHERE key = ?", ("daily_chapters",)).fetchone()
                cur_count = 0
                if row:
                    try:
                        rec = json.loads(row["value"])
                        if isinstance(rec, dict) and rec.get("day") == daily_day:
                            cur_count = int(rec.get("count") or 0)
                    except (ValueError, TypeError):
                        cur_count = 0
                db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (
                        "daily_chapters",
                        json.dumps({"day": daily_day, "count": cur_count + int(daily_delta)}, ensure_ascii=False),
                    ),
                )

            if weekly_week and weekly_short_delta > 0:
                row = db.execute("SELECT value FROM meta WHERE key = ?", ("weekly_shorts",)).fetchone()
                cur_short = 0
                if row:
                    try:
                        rec = json.loads(row["value"])
                        if isinstance(rec, dict) and rec.get("week") == weekly_week:
                            cur_short = int(rec.get("count") or 0)
                    except (ValueError, TypeError):
                        cur_short = 0
                db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (
                        "weekly_shorts",
                        json.dumps({"week": weekly_week, "count": cur_short + int(weekly_short_delta)}, ensure_ascii=False),
                    ),
                )

            book_row = db.execute("SELECT * FROM books WHERE book_id = ?", (book_id,)).fetchone()
            updated_book = self._row_to_book(book_row) if book_row else None

        note = {
            "note_id": nid,
            "book_id": book_id,
            "chapter_idx": ch_idx,
            "chapter_title": ch_title,
            "note_text": clean_note,
            "quote_text": clean_quote,
            "favor_delta": delta,
            "created_at": ts,
        }
        return updated_book, note

    def commit_drop_shelve(
        self,
        *,
        book_id: str,
        chapter_idx: int,
        note_text: str,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically append a drop note and mark the book shelved."""
        nid = "nt_" + uuid.uuid4().hex[:12]
        ts = float(time.time() if now is None else now)
        ch_idx = int(chapter_idx)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM books WHERE book_id = ?", (book_id,)).fetchone():
                return None
            db.execute(
                """
                INSERT INTO notes (note_id, book_id, chapter_idx, chapter_title, note_text, quote_text, favor_delta, created_at)
                VALUES (?, ?, ?, ?, ?, '', 0, ?)
                """,
                (nid, book_id, ch_idx, f"弃坑吐槽（第{ch_idx}章）", note_text.strip()[:300], ts),
            )
            db.execute("UPDATE books SET status = 'shelved', updated_at = ? WHERE book_id = ?", (ts, book_id))
            book_row = db.execute("SELECT * FROM books WHERE book_id = ?", (book_id,)).fetchone()
            return self._row_to_book(book_row) if book_row else None

    def add_note(
        self,
        *,
        book_id: str,
        chapter_idx: int,
        chapter_title: str,
        note_text: str,
        quote_text: str = "",
        favor_delta: int = 0,
    ) -> dict[str, Any]:
        nid = "nt_" + uuid.uuid4().hex[:12]
        delta = max(-1, min(1, int(favor_delta)))
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO notes (note_id, book_id, chapter_idx, chapter_title, note_text, quote_text, favor_delta, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nid,
                    book_id,
                    int(chapter_idx),
                    chapter_title.strip()[:160],
                    note_text.strip()[:300],
                    quote_text.strip()[:300],
                    delta,
                    now,
                ),
            )
        return {
            "note_id": nid,
            "book_id": book_id,
            "chapter_idx": int(chapter_idx),
            "chapter_title": chapter_title.strip()[:160],
            "note_text": note_text.strip()[:300],
            "quote_text": quote_text.strip()[:300],
            "favor_delta": delta,
            "created_at": now,
        }

    def list_notes(
        self,
        book_id: str,
        *,
        max_chapter_idx: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            if max_chapter_idx is not None:
                rows = db.execute(
                    """
                    SELECT * FROM notes
                    WHERE book_id = ? AND chapter_idx <= ?
                    ORDER BY chapter_idx DESC, created_at DESC LIMIT ?
                    """,
                    (book_id, int(max_chapter_idx), max(1, int(limit))),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM notes
                    WHERE book_id = ?
                    ORDER BY chapter_idx DESC, created_at DESC LIMIT ?
                    """,
                    (book_id, max(1, int(limit))),
                ).fetchall()
        return [dict(r) for r in rows]

    def recent_favor_deltas(self, book_id: str, limit: int = 3) -> list[int]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT favor_delta FROM notes WHERE book_id = ? ORDER BY chapter_idx DESC, created_at DESC LIMIT ?",
                (book_id, max(1, int(limit))),
            ).fetchall()
        return [int(r["favor_delta"]) for r in rows]

    # ───────────────────── source health & backoff ─────────────────────

    def record_source_result(self, source_url: str, ok: bool, error: str = "", *, now: float | None = None) -> None:
        if not source_url:
            return
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db, db:
            if ok:
                db.execute(
                    """
                    INSERT INTO source_health (source_url, fail_count, cooldown_until, last_error, updated_at)
                    VALUES (?, 0, 0, '', ?)
                    ON CONFLICT(source_url) DO UPDATE SET
                        fail_count = 0, cooldown_until = 0, last_error = '', updated_at = excluded.updated_at
                    """,
                    (source_url, ts),
                )
            else:
                row = db.execute(
                    "SELECT fail_count FROM source_health WHERE source_url = ?", (source_url,)
                ).fetchone()
                fails = (int(row["fail_count"]) if row else 0) + 1
                backoff = (600, 1800, 7200, 43200)[min(fails - 1, 3)]
                db.execute(
                    """
                    INSERT INTO source_health (source_url, fail_count, cooldown_until, last_error, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(source_url) DO UPDATE SET
                        fail_count = excluded.fail_count,
                        cooldown_until = excluded.cooldown_until,
                        last_error = excluded.last_error,
                        updated_at = excluded.updated_at
                    """,
                    (source_url, fails, ts + backoff, str(error or "")[:160], ts),
                )

    def is_source_cooled_down(self, source_url: str, *, now: float | None = None) -> bool:
        if not source_url:
            return False
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT cooldown_until FROM source_health WHERE source_url = ?", (source_url,)
            ).fetchone()
        return bool(row and float(row["cooldown_until"]) > ts)

    def source_health_summary(self, *, now: float | None = None) -> dict[str, int]:
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db:
            total, cooled = db.execute(
                "SELECT COUNT(*), COUNT(CASE WHEN cooldown_until > ? THEN 1 END) FROM source_health",
                (ts,),
            ).fetchone()
            bad_blocked, = db.execute(
                "SELECT COUNT(*) FROM bad_sources WHERE blocked_until > ?",
                (ts,),
            ).fetchone()
        return {"tracked": int(total), "cooling": int(cooled), "bad_blocked": int(bad_blocked)}

    # ───────────────────── bad_sources 7-day TTL avoidance ─────────────────────

    def record_bad_source(
        self,
        source_url: str,
        book_title: str = "",
        reason: str = "",
        *,
        now: float | None = None,
        ttl_seconds: int = BAD_SOURCE_TTL_SECONDS,
    ) -> dict[str, Any]:
        norm_url = _norm_source_url(source_url)
        norm_title = (book_title or "").strip()[:160]
        if not norm_url:
            return {"source_url": "", "book_title": norm_title, "fails": 0, "blocked_until": 0.0, "blocked": False}
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT fails, blocked_until FROM bad_sources WHERE source_url = ? AND book_title = ?",
                (norm_url, norm_title),
            ).fetchone()
            prev_fails = 0
            if row:
                prev_blocked = float(row["blocked_until"] or 0.0)
                # Auto-recovered after TTL expiry: reset failure streak cleanly (never permanent lock).
                if prev_blocked <= 0.0 or prev_blocked > ts:
                    prev_fails = int(row["fails"] or 0)
            fails = prev_fails + 1
            blocked_until = ts + float(ttl_seconds) if fails >= BAD_SOURCE_BLOCK_THRESHOLD else 0.0
            db.execute(
                """
                INSERT INTO bad_sources (source_url, book_title, reason, fails, blocked_until, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_url, book_title) DO UPDATE SET
                    reason = excluded.reason,
                    fails = excluded.fails,
                    blocked_until = excluded.blocked_until,
                    updated_at = excluded.updated_at
                """,
                (norm_url, norm_title, str(reason or "")[:160], fails, blocked_until, ts),
            )
        return {
            "source_url": norm_url,
            "book_title": norm_title,
            "reason": str(reason or "")[:160],
            "fails": fails,
            "blocked_until": blocked_until,
            "blocked": blocked_until > ts,
        }

    def clear_bad_source(self, source_url: str, book_title: str = "", *, now: float | None = None) -> None:
        norm_url = _norm_source_url(source_url)
        norm_title = (book_title or "").strip()[:160]
        if not norm_url:
            return
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db, db:
            db.execute(
                """
                UPDATE bad_sources
                SET fails = 0, blocked_until = 0, reason = '', updated_at = ?
                WHERE source_url = ? AND book_title = ?
                """,
                (ts, norm_url, norm_title),
            )

    def is_bad_source(self, source_url: str, book_title: str = "", *, now: float | None = None) -> bool:
        norm_url = _norm_source_url(source_url)
        if not norm_url:
            return False
        norm_title = (book_title or "").strip()[:160]
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db:
            if norm_title:
                row = db.execute(
                    """
                    SELECT MAX(blocked_until) AS until_ts FROM bad_sources
                    WHERE source_url = ? AND (book_title = ? OR book_title = '')
                    """,
                    (norm_url, norm_title),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT MAX(blocked_until) AS until_ts FROM bad_sources WHERE source_url = ?",
                    (norm_url,),
                ).fetchone()
        return bool(row and row["until_ts"] is not None and float(row["until_ts"]) > ts)

    def list_bad_sources(self, *, active_only: bool = True, now: float | None = None) -> list[dict[str, Any]]:
        ts = float(now if now is not None else time.time())
        with closing(self._connect()) as db:
            if active_only:
                rows = db.execute(
                    "SELECT * FROM bad_sources WHERE blocked_until > ? ORDER BY updated_at DESC",
                    (ts,),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM bad_sources ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    # ───────────────────── lightweight meta KV ─────────────────────

    def get_meta(self, key: str, default: Any = None) -> Any:
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return row["value"]

    def set_meta(self, key: str, value: Any) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
