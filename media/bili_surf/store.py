"""SQLite queue, action ledger and searchable viewing memory."""

import errno
import json
from astrbot.api import logger
import math
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Lock, RLock
from urllib.parse import urlsplit

from ..core.sqlite import connect



EVIDENCE_CN = {
    "visual+audio": "画面+字幕", "visual_only": "仅画面", "audio_only": "仅字幕",
    "metadata_only": "仅简介", "unavailable": "不可用",
}
COMPLETE = frozenset(("visual+audio", "visual_only", "audio_only"))
_WORDS = re.compile(r"[\u3400-\u9fff]+|[^\W_]+", re.UNICODE)
_HAN = re.compile(r"[\u3400-\u9fff]+")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, due_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', result TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, due_at);
CREATE INDEX IF NOT EXISTS jobs_kind_due ON jobs(kind, due_at);
CREATE TABLE IF NOT EXISTS seen_videos(
    bvid TEXT NOT NULL, page INTEGER NOT NULL, watched_at REAL NOT NULL, evidence_level TEXT NOT NULL,
    PRIMARY KEY(bvid,page)
);
CREATE TABLE IF NOT EXISTS watch_memory(
    bvid TEXT NOT NULL, page INTEGER NOT NULL, watched_at REAL NOT NULL,
    evidence_level TEXT NOT NULL, objective_fact TEXT NOT NULL, comment_vibe TEXT NOT NULL,
    my_reaction TEXT NOT NULL, title TEXT NOT NULL, author TEXT NOT NULL, score REAL NOT NULL,
    payload TEXT NOT NULL, migrated INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(bvid,page)
);
CREATE INDEX IF NOT EXISTS watch_memory_time ON watch_memory(watched_at DESC);
CREATE TABLE IF NOT EXISTS actions(
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, status TEXT NOT NULL,
    at REAL NOT NULL, payload TEXT NOT NULL, operation_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS actions_kind_at ON actions(kind,at);
CREATE INDEX IF NOT EXISTS actions_target_status_kind ON actions(target, status, kind);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def atomic_json(path: Path, value) -> None:
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(encoded(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


def _terms(text, searching=False):
    words = []
    for term in _WORDS.findall(text.casefold()):
        # Break mixed tokens to keep CJK matches adjacent to Latin names/numbers.
        pieces = re.split(r"([\u3400-\u9fff]+)", term)
        for word in filter(None, pieces):
            if not _HAN.fullmatch(word):
                words.append(word)
                continue
            pairs = [word[i:i + 2] for i in range(len(word) - 1)]
            words.extend(list(word) + pairs if not searching else pairs or [word])
    return words


def _search(query, has_fts5):
    if not query:
        return "", [], []
    terms = dict.fromkeys(_terms(str(query)[:180], True))
    if not terms:
        return "", ["0"], []
    if has_fts5:
        phrase = " AND ".join(f'"{term}"' for term in terms)
        return " JOIN watch_fts ON watch_fts.rowid=m.rowid", ["watch_fts MATCH ?"], [phrase]
    # _terms keeps only letters and digits, so LIKE metacharacters never reach the pattern.
    text = """(m.bvid || ' ' || m.title || ' ' || m.author || ' ' || m.objective_fact || ' ' ||
              m.comment_vibe || ' ' || m.my_reaction || ' ' ||
              CASE WHEN json_valid(m.payload) THEN COALESCE(json_extract(m.payload,'$.tags'),'') ELSE '' END)"""
    return "", [f"{text} LIKE ?"] * len(terms), [f"%{term}%" for term in terms]


def cover_url(value):
    url = str(value or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("http://"):
        url = "https://" + url[7:]
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme == "https" and host.endswith(".hdslb.com")
                and parsed.netloc.lower() == host and not any(c.isspace() for c in url)):
            return parsed._replace(query="", fragment="").geturl()
    except ValueError:
        pass
    return ""


class SurfStore:
    def _init_bookmarks(self):
        with self.conn as db:
            db.execute("BEGIN IMMEDIATE")
            bookmark_sql = """CREATE TABLE IF NOT EXISTS watch_bookmarks(
                bvid TEXT,page INTEGER,cid TEXT,account_hash TEXT,schema_ver INTEGER,cursor_s REAL,
                duration_s REAL,calls_used INTEGER,replays_used INTEGER,jumps_used INTEGER,
                watched_ranges TEXT,skipped_ranges TEXT,rolling_state_json TEXT,retries INTEGER,
                updated_at REAL,expires_at REAL,interest REAL,state TEXT,origin TEXT NOT NULL DEFAULT 'normal',
                task_key TEXT NOT NULL DEFAULT '',PRIMARY KEY(bvid,page,origin,task_key))"""
            db.execute(bookmark_sql)
            columns = {row[1]: row[5] for row in db.execute("PRAGMA table_info(watch_bookmarks)")}
            if "origin" not in columns:
                db.execute("ALTER TABLE watch_bookmarks ADD COLUMN origin TEXT NOT NULL DEFAULT 'normal'")
            if "task_key" not in columns:
                db.execute("ALTER TABLE watch_bookmarks ADD COLUMN task_key TEXT NOT NULL DEFAULT ''")
            if not columns.get("task_key"):
                # The old primary key cannot hold two independent views of the same page.
                db.execute("ALTER TABLE watch_bookmarks RENAME TO old_bookmarks")
                db.execute(bookmark_sql)
                db.execute("INSERT INTO watch_bookmarks SELECT * FROM old_bookmarks")
                db.execute("DROP TABLE old_bookmarks")

        self._bookmarks_ready = True

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._export_lock = Lock()
        self._queue_lease = None
        self._standby = False
        self.conn = connect(self.data_dir / "bili_surf.sqlite3", shared=True)
        try:
            self.conn.executescript(_SCHEMA)
            self._bookmarks_ready = False
            try:
                self.conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS watch_fts USING fts5(terms, tokenize='unicode61')"
                )
                # IF NOT EXISTS can succeed for a database moved from an FTS-enabled build.
                self.conn.execute("SELECT rowid FROM watch_fts LIMIT 0")
                self._has_fts5 = True
            except sqlite3.OperationalError as error:
                if "no such module: fts5" not in str(error).lower():
                    raise
                self._has_fts5 = False
            self.backfill_watch_metadata(force=False)
        except BaseException:
            self.conn.close()
            raise

    def backfill_watch_metadata(self, *, force=True):
        """Fill blank columns and archived fields while preserving current memory."""
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(watch_memory)")}
            for column in ("pic", "tname", "source"):
                if column not in columns:
                    self.conn.execute(f"ALTER TABLE watch_memory ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if "source" not in columns:
                self.conn.execute("""UPDATE watch_memory SET source=COALESCE(json_extract(payload,'$.source'),'')
                                     WHERE json_valid(payload) AND json_type(payload,'$.source')='text'""")
            seen = {row["name"] for row in self.conn.execute("PRAGMA table_info(seen_videos)")}
            for column in ("source", "tname", "early_exit_reason"):
                if column not in seen:
                    self.conn.execute(f"ALTER TABLE seen_videos ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if "early_exit" not in seen:
                self.conn.execute("ALTER TABLE seen_videos ADD COLUMN early_exit INTEGER NOT NULL DEFAULT 0")
            if self._has_fts5 and self.conn.execute("DELETE FROM state WHERE key='watch_fts_dirty'").rowcount:
                for row in self.conn.execute("""
                    SELECT rowid,bvid,objective_fact,comment_vibe,my_reaction,title,author,
                           CASE WHEN json_valid(payload) THEN COALESCE(json_extract(payload,'$.tags'),'') ELSE '' END
                    FROM watch_memory
                """):
                    self._index_watch(*row)
            marker = "watch_metadata_v31"
            if not force and self.conn.execute("SELECT 1 FROM state WHERE key=?", (marker,)).fetchone():
                return 0
            changed = self._backfill_watch_metadata()
            self.conn.execute("INSERT OR IGNORE INTO state VALUES(?,'true')", (marker,))
            return changed

    def _backfill_watch_metadata(self):
        histories = {}
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_records' AND type='table'").fetchone():
            for item in self.conn.execute(
                "SELECT payload FROM legacy_records WHERE source='watch_log' ORDER BY CAST(record_key AS INTEGER)"
            ):
                record = json.loads(item["payload"])
                if isinstance(record, dict) and record.get("bvid"):
                    history = histories.setdefault((record["bvid"], int(record.get("page") or 1)), {})
                    for field in ("pic", "tname", "review", "comment", "comment_vibe", "actions", "content_summary"):
                        if record.get(field):
                            history[field] = record[field]
        changed = 0
        for row in self.conn.execute("SELECT rowid, * FROM watch_memory").fetchall():
            legacy = histories.get((row["bvid"], row["page"]), {})
            data = json.loads(row["payload"])
            pic = cover_url(row["pic"]) or cover_url(data.get("pic")) or cover_url(legacy.get("pic"))
            tname = row["tname"] or data.get("tname") or legacy.get("tname") or ""
            fact = row["objective_fact"] or str(legacy.get("content_summary") or "")
            vibe = row["comment_vibe"] or str(legacy.get("comment_vibe") or "")
            reaction = row["my_reaction"] or str(legacy.get("review") or "")
            raw_payload = row["payload"]
            if any(legacy.get(key) and not data.get(key) for key in ("comment", "actions")):
                for key in ("comment", "actions"):
                    if legacy.get(key) and not data.get(key):
                        data[key] = legacy[key]
                raw_payload = encoded(data)
            updated = (pic, tname, fact, vibe, reaction, raw_payload)
            if updated == tuple(row[k] for k in ("pic", "tname", "objective_fact", "comment_vibe", "my_reaction", "payload")):
                continue
            self.conn.execute("""UPDATE watch_memory SET pic=?,tname=?,objective_fact=?,comment_vibe=?,
                              my_reaction=?,payload=? WHERE rowid=?""", (*updated, row["rowid"]))
            if (fact, vibe, reaction) != (row["objective_fact"], row["comment_vibe"], row["my_reaction"]):
                self._index_watch(row["rowid"], row["bvid"], fact, vibe, reaction,
                                  row["title"], row["author"], data.get("tags") or [])
            changed += 1
        return changed

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            try:
                self.conn.close()
            finally:
                if self._queue_lease is not None:
                    self._queue_lease.close()
                    self._queue_lease = None

    def get(self, key, default=None):
        with self._lock:
            row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self._lock, self.conn:
            self.conn.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, encoded(value)))

    def add_seen(self, bvid, watched_at=0, *, page=1, evidence_level="audio_only"):
        if evidence_level not in COMPLETE:
            return False
        with self._lock, self.conn:
            self._seen(bvid, page, watched_at, evidence_level)
        return True

    def _seen(self, bvid, page, watched_at, evidence_level, source="", tname=""):
        self.conn.execute("""
            INSERT INTO seen_videos(bvid,page,watched_at,evidence_level,source,tname) VALUES(?,?,?,?,?,?)
            ON CONFLICT(bvid,page) DO UPDATE SET watched_at=MAX(watched_at,excluded.watched_at),
                evidence_level=excluded.evidence_level,early_exit=0,early_exit_reason='',
                source=COALESCE(NULLIF(excluded.source,''),source),tname=COALESCE(NULLIF(excluded.tname,''),tname)
        """, (bvid, page, watched_at, evidence_level, source, tname))

    def record_skip(self, bvid, page, source, tname, reason):
        # Skips belong only to deduplication, never to memory, FTS, quotas or exports.
        with self._lock, self.conn:
            self.conn.execute("""
                INSERT OR IGNORE INTO seen_videos(bvid,page,watched_at,evidence_level,source,tname,
                    early_exit,early_exit_reason) VALUES(?,?,?,'early_exit',?,?,1,?)
            """, (bvid, page, time.time(), source, tname, reason[:120]))

    def seen(self, bvid, page=1):
        with self._lock:
            return self.conn.execute("SELECT 1 FROM seen_videos WHERE bvid=? AND page=?", (bvid, page)).fetchone() is not None

    def _index_watch(self, rowid, *fields):
        if not self._has_fts5:
            self.conn.execute("INSERT OR IGNORE INTO state VALUES('watch_fts_dirty','true')")
            return
        terms = " ".join(_terms(" ".join(map(str, fields))))
        self.conn.execute("INSERT OR REPLACE INTO watch_fts(rowid,terms) VALUES(?,?)", (rowid, terms))

    def record_watch(self, record, *, continuous=False, task_key="", migrated=False, day_start=None, daily_limit=None):
        level = record.get("evidence_level")
        if level not in COMPLETE and not migrated:
            return False
        data = dict(record)
        bvid, page = data["bvid"], int(data.get("page") or 1)
        fact, vibe, reaction, title, author = (str(data.get(key) or "") for key in (
            "objective_fact", "comment_vibe", "my_reaction", "title", "author"))
        watched_at = float(data.get("watched_at") or (0 if migrated else time.time()))
        data.update(bvid=bvid, page=page, watched_at=watched_at)
        level = level if level in EVIDENCE_CN else "metadata_only"
        tags = data.get("tags") or []
        with self._lock, self.conn:
            if daily_limit is not None and day_start is not None:
                self.conn.execute("BEGIN IMMEDIATE")
                if self.watch_count(day_start) >= daily_limit:
                    return False
            if continuous and (data.get("write_blocked") or (task_key and not self.running(task_key))):
                return False
            if continuous:
                self.conn.execute("DELETE FROM watch_bookmarks WHERE bvid=? AND page=? AND task_key=?",
                                  (bvid, page, task_key))
            row = self.conn.execute("""
                INSERT INTO watch_memory(bvid,page,watched_at,evidence_level,objective_fact,comment_vibe,
                    my_reaction,title,author,score,payload,migrated,pic,tname,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(bvid,page) DO UPDATE SET
                    watched_at=excluded.watched_at,evidence_level=excluded.evidence_level,
                    objective_fact=excluded.objective_fact,comment_vibe=excluded.comment_vibe,
                    my_reaction=excluded.my_reaction,title=excluded.title,author=excluded.author,
                    score=excluded.score,payload=excluded.payload,migrated=excluded.migrated,
                    source=COALESCE(NULLIF(excluded.source,''),watch_memory.source),
                    pic=COALESCE(NULLIF(excluded.pic,''),watch_memory.pic),
                    tname=COALESCE(NULLIF(excluded.tname,''),watch_memory.tname)
                WHERE watch_memory.migrated=1 OR excluded.migrated=0
                RETURNING rowid
            """, (bvid, page, watched_at, level, fact, vibe, reaction, title, author,
                  float(data.get("score") or 0), encoded(data), int(migrated),
                  cover_url(data.get("pic")), str(data.get("tname") or ""), str(data.get("source") or ""))).fetchone()
            if row:
                self._index_watch(row[0], bvid, fact, vibe, reaction, title, author, tags)
            if level in COMPLETE and not migrated:
                self._seen(bvid, page, watched_at, level, data.get("source") or "", data.get("tname") or "")
        return True

    @staticmethod
    def _memory(row):
        value = dict(row)
        value.pop("migrated", None)
        return {**json.loads(value.pop("payload")), **value}

    def recall(self, query="", bvid="", limit=5, *, evidence="", offset=0):
        with self._lock:
            try:
                limit = max(1, min(200, int(limit)))
            except (TypeError, ValueError, OverflowError):
                limit = 5
            try:
                offset = min(1000000, max(0, int(offset)))
            except (TypeError, ValueError, OverflowError):
                offset = 0
            join, where, args = _search("" if bvid else query, self._has_fts5)
            if bvid:
                where.append("m.bvid=?")
                args.append(str(bvid).strip())
            if evidence in EVIDENCE_CN:
                where.append("m.evidence_level=?")
                args.append(evidence)
            condition = " WHERE " + " AND ".join(where) if where else ""
            order = "bm25(watch_fts), " if join else ""
            rows = self.conn.execute(
                f"SELECT m.* FROM watch_memory AS m{join}{condition} ORDER BY {order}m.watched_at DESC,m.rowid DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
        return [self._memory(row) for row in rows]

    def watch_page(self, query, evidence, min_score, action, limit, offset):
        join, where, args = _search(query, self._has_fts5)
        if evidence in EVIDENCE_CN:
            where.append("m.evidence_level=?")
            args.append(evidence)
        if min_score is not None:
            where.append("m.score>=?")
            args.append(min_score)
        if action:
            where.append("""EXISTS(SELECT 1 FROM actions a WHERE a.target=m.bvid
                               AND a.status='done' AND a.kind=?)""")
            args.append(action)
        source = " FROM watch_memory m" + join + (" WHERE " + " AND ".join(where) if where else "")
        order = "bm25(watch_fts), " if join else ""
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*)" + source, args).fetchone()[0]
            rows = [self._memory(row) for row in self.conn.execute(
                f"SELECT m.*{source} ORDER BY {order}m.watched_at DESC,m.rowid DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            )]
            bvids = tuple(dict.fromkeys(row["bvid"] for row in rows))
            if not bvids:
                return rows, total, {}, []
            slots = ",".join("?" for _ in bvids)
            actions = self.actions_for_videos(bvids)
            jobs = self._parse_jobs(
                self.conn.execute(
                    f"""SELECT * FROM jobs WHERE kind='verify' AND json_valid(payload)
                        AND json_extract(payload,'$.bvid') IN ({slots})
                        ORDER BY due_at,key""", bvids,
                ).fetchall(),
                context="watch_page",
            )
        return rows, total, actions, jobs

    def actions_for_videos(self, bvids):
        if not bvids:
            return {}
        slots = ",".join("?" for _ in bvids)
        actions = {}
        with self._lock:
            for row in self.conn.execute(f"""SELECT * FROM actions WHERE target IN ({slots})
                    AND kind IN ('like','favorite','follow','comment','reply','share')
                    AND json_valid(payload) ORDER BY at,id""", bvids):
                item = dict(row)
                try:
                    payload = json.loads(item["payload"])
                    if not isinstance(payload, dict):
                        raise TypeError("action payload must be a JSON object")
                except (ValueError, TypeError) as exc:
                    logger.warning("B站互动记录跳过损坏 JSON id=%s (%s)", row["id"], type(exc).__name__)
                    continue
                item["payload"] = payload
                actions.setdefault(row["target"], []).append(item)
        return actions

    def verification_jobs(self, account, limit=60):
        with self._lock:
            rows = self.conn.execute("""SELECT * FROM jobs WHERE kind='verify' AND json_valid(payload)
                       AND json_extract(payload,'$.account')=? ORDER BY due_at DESC,key LIMIT ?""",
                                     (account, limit)).fetchall()
            return self._parse_jobs(rows, context="verification_jobs")

    def titles_for_videos(self, bvids):
        if not bvids:
            return {}
        slots = ",".join("?" for _ in bvids)
        with self._lock:
            return dict(self.conn.execute(
                f"SELECT bvid,title FROM watch_memory WHERE bvid IN ({slots}) ORDER BY page DESC", bvids))

    def dynamics(self, since, limit, offset):
        with self._lock:
            count = self.conn.execute(
                "SELECT count(*) FROM actions WHERE kind='dynamic' AND status='done' AND at>=? AND json_valid(payload)",
                (since,),
            ).fetchone()[0]
            rows = []
            for row in self.conn.execute(
                "SELECT * FROM actions WHERE kind='dynamic' AND json_valid(payload) ORDER BY at DESC,id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ):
                try:
                    payload = json.loads(row["payload"])
                    if not isinstance(payload, dict):
                        raise TypeError("dynamic payload must be a JSON object")
                except (ValueError, TypeError) as exc:
                    logger.warning("B站动态记录跳过损坏 JSON id=%s (%s)", row["id"], type(exc).__name__)
                    continue
                rows.append({"id": row["id"], "ts": row["at"], "status": row["status"], "payload": payload})
        return rows, count

    def clock_activity(self, since, end):
        with self._lock:
            watches = [dict(row) for row in self.conn.execute("""SELECT watched_at AS ts,bvid
                       FROM watch_memory WHERE watched_at>=? AND watched_at<? ORDER BY watched_at,rowid""", (since, end))]
            actions = [dict(row) for row in self.conn.execute("""SELECT at AS ts,target AS bvid,kind
                       FROM actions WHERE at>=? AND at<? AND status='done'
                       AND kind IN ('like','favorite','follow','comment','reply','share') AND target GLOB 'BV*'
                       ORDER BY at,id""", (since, end))]
            job_rows = self.conn.execute("""SELECT * FROM jobs WHERE due_at<? AND json_valid(payload) AND
                       ((kind='round' AND due_at>=?) OR (kind='verify' AND status IN ('pending','running')))
                       ORDER BY due_at,key""",
                       (end, since)).fetchall()
            jobs = self._parse_jobs(job_rows, context="clock_activity")
        return watches, actions, jobs

    def evidence_counts(self, since):
        with self._lock:
            return dict(self.conn.execute(
                "SELECT evidence_level,count(*) FROM watch_memory WHERE watched_at>=? GROUP BY evidence_level",
                (since,),
            ))

    def watch_count(self, since):
        with self._lock:
            return self.conn.execute("""SELECT count(*) FROM watch_memory WHERE watched_at>=? AND migrated=0
                AND evidence_level IN ('visual+audio','visual_only','audio_only')""", (since,)).fetchone()[0]

    def owner_reply(self, bvid, page):
        with self._lock, self.conn:
            self.conn.execute("""UPDATE actions SET payload=json_set(payload,'$.owner_replied',1)
                WHERE operation_key=? AND kind='share' AND status='done' AND json_valid(payload)""",
                (f"share:{bvid}:{page}",))

    def feedback(self, now):
        """One indexed month scan, with raw scores remaining authoritative for exclusions."""
        week = now - 7 * 86400
        with self._lock:
            rows = self.conn.execute("""
                WITH recent AS (
                    SELECT w.*, CAST(json_extract(w.payload,'$.author_mid') AS TEXT) mid,
                           w.score + CASE WHEN json_extract(a.payload,'$.owner_replied')=1 THEN 0.6 ELSE 0 END adjusted
                    FROM watch_memory w LEFT JOIN actions a
                      ON a.operation_key='share:'||w.bvid||':'||w.page AND a.status='done' AND json_valid(a.payload)
                    WHERE w.watched_at BETWEEN ? AND ? AND w.score BETWEEN 1 AND 10 AND json_valid(w.payload)
                      AND COALESCE(json_extract(w.payload,'$.write_blocked'), 0)=0
                      AND COALESCE(json_extract(w.payload,'$.interaction_disabled'), 0)=0
                      AND w.evidence_level IN ('visual+audio','visual_only','audio_only')
                ), signals(kind, label, value) AS (
                    SELECT 'month',mid,score FROM recent
                    UNION ALL SELECT 'author',mid,adjusted FROM recent WHERE watched_at>=?
                    UNION ALL SELECT 'section',tname,adjusted FROM recent WHERE watched_at>=?
                    UNION ALL SELECT 'tag',j.value,adjusted FROM recent,json_each(recent.payload,'$.tags') j
                              WHERE watched_at>=? AND j.type='text'
                ) SELECT kind,label,count(*),avg(value) FROM signals WHERE label!='' GROUP BY kind,label
            """, (now - 30 * 86400, now, week, week, week)).fetchall()
            result = {"month": {}, "author": {}, "section": {}, "tag": {}, "examples": []}
            for kind, label, count, avg in rows:
                result[kind][label] = (count, avg)
            for order, criterion in (("DESC", ">=8"), ("ASC", "<=4.5")):
                result["examples"].extend([title[:80], score] for title, score in self.conn.execute(f"""
                    SELECT title,score FROM watch_memory WHERE watched_at BETWEEN ? AND ? AND title!=''
                    AND score BETWEEN 1 AND 10 AND score{criterion}
                    AND json_valid(payload) AND COALESCE(json_extract(payload,'$.write_blocked'), 0)=0
                    AND COALESCE(json_extract(payload,'$.interaction_disabled'), 0)=0
                    AND evidence_level IN ('visual+audio','visual_only','audio_only')
                    ORDER BY score {order},watched_at DESC LIMIT 3""", (now - 30 * 86400, now)))
            return result

    def add_action(self, kind, target, *, status="done", at=None, payload=None, operation_key=None):
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO actions(kind,target,status,at,payload,operation_key) VALUES(?,?,?,?,?,?)",
                (kind, target, status, time.time() if at is None else at, encoded(payload or {}), operation_key),
            )
        return cursor.rowcount > 0

    def release_undispatched_action(self, operation_key):
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM actions WHERE operation_key=? AND status='attempted'", (operation_key,))

    def finish_action(self, operation_key, status, payload=None, *, jobs=()):
        with self._lock, self.conn:
            self.conn.execute("UPDATE actions SET status=?,payload=? WHERE operation_key=?",
                              (status, encoded(payload or {}), operation_key))
            self.conn.executemany("INSERT OR IGNORE INTO jobs(key,kind,payload,due_at) VALUES(?,'verify',?,?)",
                                  ((key, encoded(payload), due_at) for key, payload, due_at in jobs))

    def action_exists(self, operation_key):
        with self._lock:
            return self.conn.execute("SELECT 1 FROM actions WHERE operation_key=?", (operation_key,)).fetchone() is not None

    def replied_pms(self, account, limit=15):
        with self._lock:
            result = []
            for row in self.conn.execute(
                """SELECT payload FROM actions WHERE kind='pm' AND status='done' AND json_valid(payload)
                   AND json_extract(payload,'$.account')=? ORDER BY at DESC,id DESC LIMIT ?""", (account, limit)
            ):
                try:
                    payload = json.loads(row[0])
                    if isinstance(payload, dict):
                        result.append(payload)
                except (ValueError, TypeError):
                    continue
            return result

    def action_count(self, kind, since, target=None):
        with self._lock:
            args = [kind, since]
            condition = ""
            if target is not None:
                condition = " AND target=?"
                args.append(target)
            return self.conn.execute(
                "SELECT count(*) FROM actions WHERE kind=? AND at>=? AND status IN ('attempted','done')" + condition, args,
            ).fetchone()[0]

    def last_action(self, kind, target):
        with self._lock:
            return self.conn.execute("SELECT MAX(at) FROM actions WHERE kind=? AND target=?", (kind, target)).fetchone()[0] or 0

    def enqueue(self, key, kind, payload, due_at):
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO jobs(key,kind,payload,due_at) VALUES(?,?,?,?)",
                (key, kind, encoded(payload), due_at),
            )
        return cursor.rowcount > 0

    def enqueue_watchlist(self, key, job_key, payload, due_at):
        with self._lock, self.conn:
            return self.conn.execute("""
                INSERT OR IGNORE INTO jobs(key,kind,payload,due_at)
                SELECT ?, 'watchlist', ?, ? WHERE NOT EXISTS (
                    SELECT 1 FROM jobs WHERE (key=? OR key LIKE ?) AND status IN ('pending','running')
                )
            """, (job_key, encoded(payload), due_at, key, key + ":%")).rowcount == 1

    def _delete_watchlist_bookmark(self, key):
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_bookmarks'").fetchone():
            self.conn.execute("DELETE FROM watch_bookmarks WHERE origin='watchlist' AND task_key=?", (key,))

    def remove_watchlist(self, key, owner, *, continuous=False):
        with self._lock, self.conn:
            removed = self.conn.execute("""
                UPDATE jobs SET status='cancelled',result='manual_removed'
                WHERE key=? AND kind='watchlist' AND status IN ('pending','running')
                AND json_valid(payload) AND COALESCE(json_extract(payload,'$.owner_umo'),'')=?
                AND NOT EXISTS (SELECT 1 FROM actions WHERE operation_key=jobs.key AND status IN ('attempted','done'))
            """, (key, owner)).rowcount == 1
            if removed and continuous:
                self._delete_watchlist_bookmark(key)
            return removed

    def write_blocked(self, aid):
        if aid and self.get(f"blocked_aid:{aid}"):
            return True
        with self._lock:
            return self.conn.execute("""
                SELECT 1 FROM watch_memory WHERE json_valid(payload)
                AND (json_extract(payload, '$.write_blocked')=1 OR json_extract(payload, '$.interaction_disabled')=1)
                AND CAST(json_extract(payload, '$.aid') AS TEXT)=? LIMIT 1
            """, (str(aid),)).fetchone() is not None

    def comment_action(self, aid, root):
        with self._lock:
            return self.conn.execute("""
                SELECT target,payload FROM actions WHERE kind='comment' AND status='done' AND json_valid(payload)
                AND json_extract(payload,'$.aid')=? AND json_extract(payload,'$.rpid')=? ORDER BY id DESC LIMIT 1
            """, (aid, root)).fetchone()

    def replace_schedule(self, entries, *, signature=None):
        # Only floating/manual automatic rounds are replaced. Manual clicks and
        # jobs already being processed keep their persisted state.
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM jobs WHERE kind='round' AND status='pending' AND key LIKE 'plan:%'")
            self.conn.executemany("INSERT OR IGNORE INTO jobs(key,kind,payload,due_at) VALUES(?,'round','{}',?)", entries)
            if signature is not None:
                self.conn.execute("INSERT OR REPLACE INTO state VALUES('plan_signature',?)", (encoded(signature),))

    def reset_running(self):
        """Recover once per scheduler lease, including after an overlapping hot reload."""
        with self._lock:
            if self._queue_lease is not None:
                return
            lease = (self.data_dir / ".bili_surf.lock").open("a+b")
            try:
                lease.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                lease.close()
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                self._standby = True
                return
            try:
                with self.conn:
                    self.conn.execute("UPDATE jobs SET status='pending' WHERE status='running'")
            except BaseException:
                lease.close()
                raise
            self._queue_lease = lease
            self._standby = False

    def mark(self, key, status, *, result="", due_at=None, continuous=False):
        with self._lock, self.conn:
            self.conn.execute("UPDATE jobs SET status=?,result=?,due_at=COALESCE(?,due_at) WHERE key=? AND status!='cancelled'",
                              (status, result, due_at, key))
            if continuous and status not in ("pending", "running"):
                self._delete_watchlist_bookmark(key)

    def claim(self, key):
        with self._lock, self.conn:
            self.reset_running()
            if self._standby:
                return False
            return self.conn.execute("UPDATE jobs SET status='running' WHERE key=? AND status='pending'", (key,)).rowcount == 1

    def running(self, key):
        with self._lock:
            return self.conn.execute("SELECT 1 FROM jobs WHERE key=? AND status='running'", (key,)).fetchone() is not None

    @staticmethod
    def _validate_job_payload(kind, payload):
        if not isinstance(payload, dict):
            raise TypeError("job payload must be a JSON object")
        if kind == "watchlist":
            bvid = payload.get("bvid")
            expires_at = payload.get("expires_at")
            if not isinstance(bvid, str) or not bvid.strip():
                raise ValueError("watchlist payload missing bvid")
            if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool) or not math.isfinite(expires_at):
                raise ValueError("watchlist payload missing finite expires_at")
        elif kind == "verify":
            aid = payload.get("aid")
            rpid = payload.get("rpid")
            if isinstance(aid, bool) or not str(aid or "").strip():
                raise ValueError("verify payload missing aid")
            if isinstance(rpid, bool) or not str(rpid or "").strip():
                raise ValueError("verify payload missing rpid")
        return payload

    @classmethod
    def _job(cls, row, *, validate=True):
        value = dict(row)
        payload = json.loads(value["payload"])
        if validate:
            payload = cls._validate_job_payload(value.get("kind"), payload)
        elif not isinstance(payload, dict):
            raise TypeError("job payload must be a JSON object")
        value["payload"] = payload
        return value

    @classmethod
    def _parse_jobs(cls, rows, *, context="jobs", validate=False):
        valid = []
        for row in rows:
            try:
                valid.append(cls._job(row, validate=validate))
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "B站任务查询(%s)跳过损坏记录 key=%s kind=%s (%s)",
                    context, row["key"], row["kind"], type(exc).__name__,
                )
        return valid

    def due(self, now, *, verify=None):
        with self._lock:
            if self._standby:
                self.reset_running()
                if self._standby:
                    return []
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE status='pending' AND due_at<=? AND (? IS NULL OR (kind='verify')=?)"
                " ORDER BY due_at LIMIT 20",
                (now, verify, verify),
            ).fetchall()
            valid = []
            corrupt_keys = []
            for row in rows:
                try:
                    valid.append(self._job(row, validate=True))
                except (ValueError, TypeError) as exc:
                    corrupt_keys.append(row["key"])
                    logger.warning(
                        "B站任务队列出队隔离损坏载荷 key=%s kind=%s (%s)",
                        row["key"], row["kind"], type(exc).__name__,
                    )
            if corrupt_keys:
                with self.conn:
                    for key in corrupt_keys:
                        self.conn.execute(
                            "UPDATE jobs SET status='failed', result='corrupt_payload' WHERE key=? AND status='pending'",
                            (key,),
                        )
            return valid

    def jobs(self, kind, limit=60, since=None):
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE kind=? AND json_valid(payload) AND (? IS NULL OR due_at>=?)"
                " ORDER BY due_at DESC LIMIT ?",
                (kind, since, since, limit),
            ).fetchall()
            return self._parse_jobs(rows, context=f"jobs:{kind}", validate=False)

    def action_labels(self, bvid):
        with self._lock:
            return [row[0] for row in self.conn.execute(
                "SELECT kind FROM actions WHERE target=? AND status='done' GROUP BY kind ORDER BY MIN(id)", (bvid,))]

    def material_rows(self, since):
        with self._lock:
            return self.conn.execute("""
                SELECT bvid, watched_at, title, author, objective_fact, comment_vibe, my_reaction
                FROM watch_memory WHERE watched_at >= ? AND json_valid(payload)
                AND COALESCE(json_extract(payload, '$.write_blocked'), 0)=0
                AND COALESCE(json_extract(payload, '$.interaction_disabled'), 0)=0
                AND (migrated=1 OR evidence_level!='metadata_only')
                AND (objective_fact!='' OR comment_vibe!='' OR my_reaction!='')
            """, (since,)).fetchall()

    def _fetch_export_entries(self):
        sql = """
            WITH labels AS (
                SELECT target, json_group_array(kind) AS actions
                FROM (SELECT target, kind FROM actions WHERE status='done'
                      GROUP BY target, kind ORDER BY target, MIN(id))
                GROUP BY target
            )
            SELECT m.*, COALESCE(labels.actions, '[]') AS action_labels
            FROM watch_memory AS m LEFT JOIN labels ON labels.target=m.bvid
            WHERE m.migrated=0 ORDER BY m.watched_at, m.rowid
        """
        db_path = self.data_dir / "bili_surf.sqlite3"
        if db_path.is_file():
            # WAL 模式使用独立只读快照连接执行全量导出查询，避免长时间持有 self._lock 阻塞主聊事件循环
            with closing(connect(db_path, shared=True)) as ro_conn:
                ro_conn.execute("PRAGMA query_only = ON")
                return [dict(row) for row in ro_conn.execute(sql).fetchall()]
        with self._lock:
            return [dict(row) for row in self.conn.execute(sql).fetchall()]

    def export_watch_log(self):
        with self._export_lock:
            path = self.data_dir / "watch_log.json"
            original = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
            original = original if isinstance(original, list) else []
            index = {(str(row.get("time")), row.get("bvid"), row.get("page", 1)): i
                     for i, row in enumerate(original) if isinstance(row, dict)}
            entries = self._fetch_export_entries()
            for memory in entries:
                actions = json.loads(memory.pop("action_labels"))
                row = self._memory(memory)
                row = {**row, "time": datetime.fromtimestamp(row["watched_at"]).strftime("%Y-%m-%d %H:%M:%S"),
                       "up_name": row["author"], "content_summary": row["objective_fact"],
                       "review": row["my_reaction"], "actions": actions}
                key = (row["time"], row["bvid"], row["page"])
                if key in index:
                    original[index[key]] = {**original[index[key]], **row}
                else:
                    original.append(row)
            atomic_json(path, original)
            return original
