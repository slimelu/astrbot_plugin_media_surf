import asyncio
import json
from astrbot.api import logger
import math
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from hashlib import sha256
from itertools import islice
from pathlib import Path
from threading import Lock

from ..core.sqlite import connect
from .materials import UNSAFE_INSTRUCTION as PEER_INSTRUCTION


DAILY_MODEL_LIMIT = 240
NEW_THREAD_GAP_SECONDS = 10800
_ACTION_FIELDS = """a.rowid AS row_id, a.tid, a.bar, a.title, a.day, a.due,
    CASE WHEN a.id GLOB 'new_thread:*' THEN 'new_thread' ELSE 'reply' END AS kind,
    COALESCE(a.spid,'') <> '' OR a.id GLOB 'notice:*' OR a.is_sub_reply AS is_sub_reply,
    COALESCE(NULLIF(a.ts,0), CAST(strftime('%s',a.day,'utc') AS REAL),0) AS ts,
    a.status, a.content, a.error_detail, a.reply_to_text, a.peer_name, a.drawn_id, a.drawn_kind"""
_THREAD_KEY = "CASE WHEN a.tid='' THEN 'row-' || a.rowid ELSE a.tid END"


def day_at(now):
    return datetime.fromtimestamp(now).date().isoformat()


def redact_ids(text):
    return re.sub(r'\d{6,}', lambda match: '***' + match[0][-4:], str(text))


def safe_text(text, secrets=(), *, redact_numbers=True):
    text = str(text or '')
    for secret in secrets:
        if secret:
            text = text.replace(secret, '***')
    text = re.sub(r'\b(?:Cookie|Set-Cookie|Authorization)[^\S\r\n]*[:：=][^\r\n]*',
                  '***', text, flags=re.I)
    space = r'[^\S\r\n]'
    assigned = rf'{space}*[:=：]{space}*'
    quoted = r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*')"""
    ascii_credential = r'[A-Za-z0-9._~+/=%-]'
    value = rf'(?:{quoted}|{ascii_credential}{{6,}})'
    text = re.sub(
        rf'\b(?:(?i:BDUSS|STOKEN|PTOKEN|SESSDATA|bili_jct|(?:access|refresh)[-_ ]?token|Bearer|Api[-_ ]?Key)(?:{assigned}|{space}+){value}'
        rf'|(?i:Token)(?:{assigned}{value}|{space}+{ascii_credential}{{12,}}))',
        '***', text,
    )
    text = re.sub(r'[A-Za-z0-9_~+/%=.-]{25,}', '***', text)
    if redact_numbers:
        text = re.sub(r'\d(?:[\s.,:_\-–—·()/\u200b]*\d){5,}', '***', text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = re.sub(r'[ \t\f\v]+', ' ', text)
    text = re.sub(r' +$', '', text, flags=re.M)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    return value


def atomic_json(path, value):
    draft = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump(value, output, ensure_ascii=False, indent=2)
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def bar_key(name):
    if not isinstance(name, str):
        return ""
    return "".join(unicodedata.normalize("NFKC", name).split()).rstrip("吧").casefold()


def peer_key(uid):
    return sha256(f'uid:{uid}'.encode()).hexdigest()[:16] if str(uid).isdigit() else ''


def cosine(left, right):
    if len(left) != len(right) or not left:
        return 0.0
    norm = math.hypot(*left) * math.hypot(*right)
    return sum(a * b for a, b in zip(left, right)) / norm if norm else 0.0


class _WriteBusyError(sqlite3.OperationalError):
    """The event loop could not begin a transaction. No statements have run."""


def _report_write(future):
    if error := future.exception():
        logger.warning("Tieba deferred write failed (%s)", type(error).__name__)


def _write(*, on_busy=...):
    """Defer bookkeeping in order. A declined reservation must never run later."""
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            try:
                return method(self, *args, **kwargs)
            except _WriteBusyError:
                if on_busy is not ...:
                    return on_busy
                self._submit(method, self, *args, **kwargs).add_done_callback(_report_write)
        return call
    return decorate


class Store:
    def __init__(self, directory, config):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / 'tieba_dive.sqlite3'
        self.credential_path = directory / 'credentials.json'
        raw = read_object(self.credential_path)
        panel_bduss = str(config.get('BDUSS') or '').strip()
        if panel_bduss and panel_bduss != str(raw.get('BDUSS') or '').strip():
            raw = config
        self.credentials = {key: str(raw.get(key) or '').strip() for key in ('BDUSS', 'STOKEN')}
        device_path = directory / 'device.json'
        device = read_object(device_path)
        self.cuid = device.get('cuid')
        if not self.cuid:
            self.cuid = uuid.uuid4().hex.upper() + '|0'
            atomic_json(device_path, {'cuid': self.cuid})
        self._lock = Lock()
        self._loop_lock = Lock()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tieba-db")
        self._pending = None
        self._last_health = (float("-inf"), None)
        self._db = connect(self.path, shared=True)
        self._loop_db = None
        try:
            # A blocked worker must not hold the connection or mutex used by the event loop.
            self._loop_db = connect(self.path, shared=True)
            self._loop_db.execute("PRAGMA busy_timeout=0")
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self):
        with self.database() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS ai_bans (bar TEXT PRIMARY KEY, fid TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS roam_bars (
                    bar_name TEXT PRIMARY KEY COLLATE NOCASE, fid TEXT DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'candidate'
                      CHECK(state IN ('candidate','lurk','mingle','cooldown','blocked')),
                    source TEXT NOT NULL, member_count INTEGER DEFAULT 0, post_count INTEGER DEFAULT 0,
                    seen_count INTEGER DEFAULT 0, first_seen_at REAL DEFAULT 0, last_seen_at REAL DEFAULT 0,
                    next_allowed_at REAL DEFAULT 0, reply_count INTEGER DEFAULT 0, like_count INTEGER DEFAULT 0,
                    delete_count INTEGER DEFAULT 0, meta_cached_at REAL DEFAULT 0, reason TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS bar_rules (
                    bar TEXT PRIMARY KEY, rules_text TEXT DEFAULT '', custom_rules TEXT DEFAULT '',
                    source_tid TEXT DEFAULT '', updated_at REAL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS seen (
                    kind TEXT, target TEXT, day TEXT, due REAL NOT NULL, handled INTEGER NOT NULL,
                    PRIMARY KEY(kind, target));
                CREATE TABLE IF NOT EXISTS action (
                    id TEXT PRIMARY KEY, tid TEXT NOT NULL, user TEXT NOT NULL, day TEXT NOT NULL,
                    status TEXT NOT NULL, content TEXT DEFAULT '', pid TEXT DEFAULT '', spid TEXT DEFAULT '',
                    due REAL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS action_day ON action(day, tid, user);
                CREATE INDEX IF NOT EXISTS action_due ON action(status, due);
                CREATE TABLE IF NOT EXISTS counters (
                    day TEXT, kind TEXT, count INTEGER NOT NULL, PRIMARY KEY(day, kind));
                CREATE TABLE IF NOT EXISTS digest_vectors (
                    digest_id INTEGER PRIMARY KEY, model TEXT NOT NULL,
                    dim INTEGER NOT NULL, vec BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS peers (
                    peer_key TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
                    prev_name TEXT NOT NULL DEFAULT '', bar TEXT NOT NULL DEFAULT '',
                    meet_count INTEGER NOT NULL DEFAULT 0, impression TEXT NOT NULL DEFAULT '',
                    recent_json TEXT NOT NULL DEFAULT '[]', last_tid TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS digests (
                    id INTEGER PRIMARY KEY, ts REAL NOT NULL, text TEXT NOT NULL);
            ''')
            # Reopening a current schema needs no writer reservation.
            db.execute("BEGIN")
            for table, columns in (
                ('action', {'bar': "TEXT NOT NULL DEFAULT ''", 'title': "TEXT NOT NULL DEFAULT ''",
                            'ts': 'REAL NOT NULL DEFAULT 0', 'error_detail': "TEXT NOT NULL DEFAULT ''",
                            'lookup_author': "TEXT NOT NULL DEFAULT ''",
                            'reply_to_text': "TEXT NOT NULL DEFAULT ''", 'peer_name': "TEXT NOT NULL DEFAULT ''",
                            'drawn_id': "TEXT NOT NULL DEFAULT ''", 'drawn_kind': "TEXT NOT NULL DEFAULT ''",
                            'is_sub_reply': 'INTEGER NOT NULL DEFAULT 0'}),
                ('roam_bars', {'verified': 'INTEGER NOT NULL DEFAULT 0',
                               'warning_until': 'REAL NOT NULL DEFAULT 0',
                               'promoted_at': 'REAL NOT NULL DEFAULT 0',
                               'interaction_failures': 'INTEGER NOT NULL DEFAULT 0',
                               'ai_read_only': 'INTEGER NOT NULL DEFAULT 0',
                               'failures': 'INTEGER NOT NULL DEFAULT 0', 'last_read_at': 'REAL NOT NULL DEFAULT 0',
                               'rules_hash': "TEXT NOT NULL DEFAULT ''"}),
                ('digests', {'is_roam': 'INTEGER NOT NULL DEFAULT 0'}),
                ('digests', dict.fromkeys(('bar', 'tid', 'title'), "TEXT NOT NULL DEFAULT ''")),
            ):
                existing = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
                for name, definition in columns.items():
                    if name not in existing:
                        db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
                        if table == 'roam_bars' and name == 'warning_until':
                            db.execute("UPDATE roam_bars SET warning_until=next_allowed_at WHERE reason='未核实驱逐'")
                        if table == 'roam_bars' and name == 'last_read_at':
                            db.execute("UPDATE roam_bars SET last_read_at=last_seen_at WHERE state IN ('lurk','mingle')")
                        if table == 'roam_bars' and name == 'ai_read_only':
                            db.execute("""UPDATE roam_bars SET ai_read_only=1,state='candidate',
                                       next_allowed_at=0,reason='' WHERE state='cooldown' AND reason='禁止自动参与'""")
            self._ai_bars = {bar_key(r["bar_name"]): r["fid"] for r in db.execute(
                "SELECT bar_name,fid FROM roam_bars WHERE ai_read_only=1")}
            self._ai_bars.update(dict(db.execute("SELECT bar,fid FROM ai_bans")))
            db.execute('CREATE INDEX IF NOT EXISTS action_tid ON action(tid)')
            db.execute('CREATE INDEX IF NOT EXISTS digests_tid_ts ON digests(tid, ts DESC)')
            db.execute('CREATE INDEX IF NOT EXISTS action_ts ON action(ts DESC)')
            db.execute('CREATE INDEX IF NOT EXISTS digests_ts ON digests(ts DESC, id DESC)')
            if not db.execute("SELECT 1 FROM state WHERE key='baseline'").fetchone():
                self._set_state(db, 'baseline', time.time())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._writer.shutdown(wait=True)
        with self._lock, self._loop_lock:
            if self._loop_db is not None:
                self._loop_db.close()
            self._db.close()

    def _submit(self, method, /, *args, **kwargs):
        future = self._writer.submit(method, *args, **kwargs)
        self._pending = future
        return future

    async def run_write(self, method, /, *args, **kwargs):
        """Await a committed result, including any SQLite busy wait, off the event loop."""
        return await asyncio.wrap_future(self._submit(method, *args, **kwargs))

    @contextmanager
    def database(self, write=False):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop = False
        else:
            on_loop = True

        # Existing synchronous callers in coroutines require an immediate bool/id.
        # Never wait for another writer or jump ahead of previously deferred writes.
        lock, connection = (self._loop_lock, self._loop_db) if on_loop else (self._lock, self._db)
        if on_loop and write and self._pending is not None and not self._pending.done():
            raise _WriteBusyError("writer busy")
        if not lock.acquire(blocking=not on_loop):
            raise _WriteBusyError("connection busy")
        try:
            with connection as db:
                if write:
                    try:
                        db.execute('BEGIN IMMEDIATE')
                    except sqlite3.OperationalError as error:
                        code = getattr(error, "sqlite_errorcode", 0) & 0xff
                        if not on_loop or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                            raise
                        raise _WriteBusyError("database busy") from error
                yield db
        finally:
            lock.release()

    def material_rows(self, since, *, exclude_bar=None):
        with self.database() as db:
            rows = db.execute('SELECT ts, text, bar FROM digests WHERE ts>=? AND is_roam=0', (since,)).fetchall()
        return [(ts, text) for ts, text, bar in rows if not exclude_bar or not exclude_bar(bar)]

    def save_credentials(self, new):
        if not isinstance(new.get('BDUSS'), str) or not new['BDUSS'].strip():
            raise ValueError('incomplete credentials')
        clean = {'BDUSS': new['BDUSS'], 'STOKEN': str(new.get('STOKEN') or '')}
        atomic_json(self.credential_path, clean)
        self.credentials.update(clean)

    def state(self, name):
        with self.database() as db:
            return self._state(db, name)

    @staticmethod
    def _state(db, name):
        row = db.execute('SELECT value FROM state WHERE key=?', (name,)).fetchone()
        return row[0] if row else 0

    @staticmethod
    def _set_state(db, name, value):
        db.execute('INSERT OR REPLACE INTO state VALUES (?, ?)', (name, value))

    @_write()
    def save_roam_classes(self, now, pairs):
        with self.database(write=True) as db:
            self._set_state(db, "roam_classes", json.dumps([now, pairs]))

    def cached_rules(self):
        with self.database() as db:
            return db.execute("SELECT bar,rules_text,custom_rules FROM bar_rules").fetchall()

    def roam_read_only(self, bar, fid=None):
        return bar_key(bar) in self._ai_bars or bool(fid and str(fid) in self._ai_bars.values())

    def restrict_roam(self, bar, fid):
        # Block immediately even when SQLite has to defer the update.
        key = bar_key(bar)
        fid = str(fid or self._ai_bars.get(key) or "")
        self._ai_bars[key] = fid
        self._restrict_roam(bar, fid)

    @_write()
    def _restrict_roam(self, bar, fid):
        with self.database(write=True) as db:
            if not fid:
                row = db.execute("SELECT fid FROM roam_bars WHERE bar_name=?", (bar,)).fetchone()
                fid = (row and row[0]) or ""
                self._ai_bars[bar_key(bar)] = fid
            db.execute("INSERT OR REPLACE INTO ai_bans VALUES (?,?)", (bar_key(bar), fid))
            db.execute("""UPDATE roam_bars SET ai_read_only=1,verified=0,fid=?,
                          state=CASE WHEN state='mingle' THEN 'lurk' ELSE state END WHERE bar_name=?""",
                       (fid, bar))

    def roam_bars(self):
        with self.database() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM roam_bars ORDER BY last_seen_at DESC, rowid")]

    def roam_bar(self, bar):
        with self.database() as db:
            row = db.execute("SELECT * FROM roam_bars WHERE bar_name=?", (bar,)).fetchone()
            return dict(row) if row else None

    @_write(on_busy=None)
    def seed_roam(self, candidates, *, skip=()):
        with self.database(write=True) as db:
            sources = [source for name, source in db.execute(
                "SELECT bar_name,source FROM roam_bars WHERE state IN ('candidate','lurk','mingle')")
                if name not in skip]
            total, hot = len(sources), sources.count("hot")
            before = total
            for bar, source in sorted(candidates, key=lambda pair: pair[1] == "hot"):
                if source == "hot" and (hot + 1) * 5 > total + 1:
                    continue
                if db.execute("INSERT OR IGNORE INTO roam_bars(bar_name,source) VALUES(?,?)",
                              (bar, source)).rowcount:
                    total += 1
                    hot += source == "hot"
            return total - before

    @_write()
    def block_roam(self, bar, reason, *, notice=None):
        with self.database(write=True) as db:
            if notice and not db.execute("INSERT OR IGNORE INTO seen VALUES ('roam_warning',?,?,0,1)",
                                         (notice, day_at(time.time()))).rowcount:
                return
            now = time.time()
            if notice and db.execute("""UPDATE roam_bars SET state='cooldown',first_seen_at=0,
                    next_allowed_at=max(next_allowed_at,?),warning_until=?,reason='未核实驱逐'
                    WHERE bar_name=? AND state!='blocked' AND warning_until<=?""",
                    (now + 3 * 86400, now + 3 * 86400, bar, now)).rowcount:
                return
            db.execute("""UPDATE roam_bars SET state='blocked',next_allowed_at=0,reason=?
                          WHERE bar_name=? AND state!='blocked'""", (reason, bar))

    @_write(on_busy=False)
    def reset_roam(self, bar):
        with self.database(write=True) as db:
            return bool(db.execute("""UPDATE roam_bars SET state='candidate',first_seen_at=0,
                next_allowed_at=0,warning_until=0,reason='' WHERE bar_name=? AND state='blocked'""", (bar,)).rowcount)

    @_write(on_busy=False)
    def reconcile_roam(self, now, limit, excluded):
        with self.database(write=True) as db:
            db.execute("""UPDATE roam_bars SET state='candidate',first_seen_at=0,reason=''
                          WHERE state='cooldown' AND next_allowed_at<=?""", (now,))
            db.execute("""UPDATE roam_bars SET state='cooldown',next_allowed_at=?,reason='七天未阅读'
                WHERE state IN ('lurk','mingle') AND max(first_seen_at,last_read_at,promoted_at)<=?
                AND (SELECT count(*) FROM roam_bars WHERE state IN ('lurk','mingle'))>=?""",
                (now + 86400, now - 604800, limit))
            remaining = min(2, limit // 2)
            active = db.execute("""SELECT bar_name,state,verified,ai_read_only FROM roam_bars WHERE state IN ('lurk','mingle')
                                   ORDER BY last_seen_at DESC""").fetchall()
            for bar, state, verified, restricted in active:
                limited = state == "lurk" and (not verified or restricted)
                if bar in excluded or limit <= 0 or (limited and not remaining):
                    db.execute("""UPDATE roam_bars SET state='candidate',first_seen_at=0,reason=''
                                  WHERE bar_name=?""", (bar,))
                else:
                    limit -= 1
                    remaining -= limited
            return True

    @_write(on_busy=None)
    def observe_roam(self, bar, info, now, maximum, reason="", *, reject=False, verified=False,
                     circle_checked=True, rules_hash=None):
        with self.database(write=True) as db:
            row = db.execute("SELECT * FROM roam_bars WHERE bar_name=?", (bar,)).fetchone()
            if not row or row["state"] in ("blocked", "cooldown") or row["next_allowed_at"] > now:
                return None
            if not reject and row["state"] == "candidate" and db.execute(
                    "SELECT count(*) FROM roam_bars WHERE state IN ('lurk','mingle')").fetchone()[0] >= maximum:
                return None
            verified = verified and not row["ai_read_only"] and not self.roam_read_only(bar, info.fid)
            if not reject and not verified and db.execute(
                    "SELECT count(*) FROM roam_bars WHERE state='lurk' AND (verified=0 OR ai_read_only=1) "
                    "AND bar_name!=?", (bar,)).fetchone()[0] >= min(2, maximum // 2):
                db.execute("""UPDATE roam_bars SET state='cooldown',first_seen_at=0,next_allowed_at=?,
                              verified=0 WHERE bar_name=?""", (now + 86400, bar))
                return None
            first = row["first_seen_at"] if row["fid"] == info.fid else 0
            state = "lurk"
            if reject:
                state = "cooldown"
            elif verified and not reason and first and now - first >= 4 * 3600:
                state = "mingle"
            promoted = (row["promoted_at"] if row["state"] == "mingle" else now) if state == "mingle" else 0
            meta_cached_at = now if (circle_checked or not row["meta_cached_at"]) else row["meta_cached_at"]
            stored_rules_hash = row["rules_hash"] if rules_hash is None else str(rules_hash)
            db.execute("""UPDATE roam_bars SET state=?,fid=?,member_count=?,post_count=?,
                first_seen_at=?,last_seen_at=?,seen_count=seen_count+1,next_allowed_at=?,
                meta_cached_at=?,rules_hash=?,reason=?,verified=?,promoted_at=?,failures=0 WHERE bar_name=?""",
                (state, info.fid, info.member_count, info.post_count, 0 if reason else first or now,
                 now, now + 604800 if reject else 0, meta_cached_at, stored_rules_hash, reason, verified, promoted, bar))
            return state

    @_write()
    def roam_unavailable(self, bar):
        with self.database(write=True) as db:
            db.execute("""UPDATE roam_bars SET
                          failures=failures+1,
                          state=CASE WHEN state='candidate' THEN 'cooldown'
                                     WHEN failures>=2 THEN 'lurk' ELSE state END,
                          next_allowed_at=CASE WHEN state='candidate' THEN ? ELSE 0 END,
                          reason='探路失败',last_read_at=CASE WHEN failures=2 THEN max(first_seen_at,last_read_at)
                                                           ELSE last_read_at END,
                          first_seen_at=CASE WHEN failures>=2 THEN 0 ELSE first_seen_at END
                          WHERE bar_name=? AND state IN ('candidate','lurk','mingle')""",
                       (time.time() + 86400, bar))

    @_write()
    def interaction_result(self, bar, success):
        with self.database(write=True) as db:
            if success:
                db.execute("UPDATE roam_bars SET interaction_failures=0 WHERE bar_name=?", (bar,))
                return
            db.execute("""UPDATE roam_bars SET interaction_failures=interaction_failures+1,
                          state=CASE WHEN interaction_failures>=2 THEN 'lurk' ELSE state END,
                          first_seen_at=CASE WHEN interaction_failures>=2 THEN 0 ELSE first_seen_at END
                          WHERE bar_name=? AND state IN ('lurk','mingle')""", (bar,))

    def _roam_ready(self, db, bar, observed, now, reply):
        row = db.execute("SELECT * FROM roam_bars WHERE bar_name=?", (bar,)).fetchone()
        return (row and row["verified"] and not row["ai_read_only"] and not self.roam_read_only(bar, row["fid"])
                and not row["reason"] and row["last_seen_at"] == observed
                and row["next_allowed_at"] <= now and row["first_seen_at"] > 0
                and row["state"] in (("mingle",) if reply else ("lurk", "mingle"))
                and (not reply or (row["seen_count"] >= 2 and observed - row["first_seen_at"] >= 4 * 3600))
                and Store._state(db, "breaker_until") <= now)

    @_write(on_busy=False)
    def reserve_roam_like(self, bar, tid, observed, now, limit, overall):
        day = day_at(now)
        with self.database(write=True) as db:
            if (not self._roam_ready(db, bar, observed, now, False)
                    or self._count(db, day, "roam_like") >= min(15, limit)
                    or self._count(db, day, "like") >= overall
                    or not db.execute("SELECT 1 FROM seen WHERE kind='roam_read' AND target=? AND due=?",
                                      (tid, observed)).fetchone()
                    or not db.execute("INSERT OR IGNORE INTO seen VALUES ('like',?,?,0,1)",
                                      (f"{tid}:0", day)).rowcount):
                return False
            self._increment(db, day, "roam_like")
            self._increment(db, day, "like")
            return True

    @_write(on_busy=False)
    def mark_roam_read(self, tid, observed, bar):
        with self.database(write=True) as db:
            if not db.execute("INSERT OR IGNORE INTO seen VALUES ('roam_read',?,?,?,1)",
                              (tid, day_at(observed), observed)).rowcount:
                return False
            db.execute("UPDATE roam_bars SET last_read_at=? WHERE bar_name=?", (observed, bar))
            return True

    @_write()
    def finish_roam_like(self, bar):
        with self.database(write=True) as db:
            db.execute("UPDATE roam_bars SET like_count=like_count+1 WHERE bar_name=?", (bar,))

    def daily_plan(self, now):
        value = self.state(f'daily_plan:{day_at(now)}')
        try:
            plan = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return plan if isinstance(plan, dict) else {}

    @_write()
    def save_daily_plan(self, now, plan):
        with self.database(write=True) as db:
            self._set_state(db, f'daily_plan:{day_at(now)}', json.dumps(plan, ensure_ascii=False))

    def has_claimed(self, kind, target, now=None):
        check_now = time.time() if now is None else now
        with self.database() as db:
            return bool(db.execute(
                'SELECT 1 FROM seen WHERE kind=? AND target=? AND (handled>0 OR (handled=-1 AND due>?))',
                (kind, target, check_now),
            ).fetchone())

    def get_271_streak(self):
        with self.database() as db:
            return float(self._state(db, 'last_271_at') or 0), int(self._state(db, 'streak_271') or 0)

    @_write()
    def set_271_streak(self, last_at, streak):
        with self.database(write=True) as db:
            self._set_state(db, 'last_271_at', float(last_at or 0))
            self._set_state(db, 'streak_271', int(streak or 0))

    @property
    def breaker_until(self):
        return self.state('breaker_until')

    @_write()
    def breaker(self, until, reason=''):
        with self.database(write=True) as db:
            self._breaker(db, until, reason)

    def _breaker(self, db, until, reason):
        if not until or until >= self._state(db, 'breaker_until'):
            self._set_state(db, 'breaker_until', until)
            self._set_state(db, 'breaker_reason', reason if until else '')
        if not until:
            self._set_state(db, 'shadow_streak', 0)

    @_write()
    def mark_write(self, now, sign):
        with self.database(write=True) as db:
            self._set_state(db, 'last_write_at', now)
            self._set_state(db, 'last_write_sign', bool(sign))

    def last_write(self):
        with self.database() as db:
            return self._state(db, 'last_write_at'), bool(self._state(db, 'last_write_sign'))

    @_write(on_busy=False)
    def queue_notice(self, target, now, due):
        with self.database(write=True) as db:
            db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, ?, 0)',
                       ('notice', target, day_at(now), due))
            row = db.execute('SELECT due, handled FROM seen WHERE kind=? AND target=?',
                             ('notice', target)).fetchone()
            return row['handled'] in (0, -1) and row['due'] <= now

    @_write(on_busy=False)
    def claim(self, kind, target, now, *, lease_seconds=600, done=False):
        with self.database(write=True) as db:
            if kind == 'notice':
                if done:
                    updated = db.execute('''UPDATE seen SET handled=2, day=?, due=0
                        WHERE kind=? AND target=? AND ((handled=0 AND due<=?) OR (handled=-1 AND due<=?))''',
                        (day_at(now), kind, target, now, now)).rowcount
                    if updated:
                        return True
                    return bool(db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, 0, 2)',
                                           (kind, target, day_at(now))).rowcount)
                return bool(db.execute('''UPDATE seen SET handled=-1, day=?, due=?
                    WHERE kind=? AND target=? AND ((handled=0 AND due<=?) OR (handled=-1 AND due<=?))''',
                    (day_at(now), now + lease_seconds, kind, target, now, now)).rowcount)
            if kind == 'thread' and not done:
                inserted = db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, ?, -1)',
                                      (kind, target, day_at(now), now + lease_seconds)).rowcount
                if inserted:
                    return True
                return bool(db.execute('''UPDATE seen SET day=?, due=?, handled=-1
                    WHERE kind=? AND target=? AND handled=-1 AND due<=?''',
                    (day_at(now), now + lease_seconds, kind, target, now)).rowcount)
            return bool(db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, 0, 1)',
                                   (kind, target, day_at(now))).rowcount)

    @_write()
    def finish_claim(self, kind, target, now=None, *, lease_due=None):
        stamp = time.time() if now is None else now
        with self.database(write=True) as db:
            if lease_due is not None:
                return bool(db.execute(
                    'UPDATE seen SET handled=2, day=?, due=0 WHERE kind=? AND target=? AND handled=-1 AND due=?',
                    (day_at(stamp), kind, target, lease_due),
                ).rowcount)
            changed = db.execute(
                'UPDATE seen SET handled=2, day=?, due=0 WHERE kind=? AND target=?',
                (day_at(stamp), kind, target),
            ).rowcount
            if not changed:
                db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, 0, 2)',
                           (kind, target, day_at(stamp)))
            return True

    def can_claim_round(self, target, now, *, gap=0, maximum=None):
        day = day_at(now)
        with self.database() as db:
            if maximum is not None:
                count = db.execute("SELECT count(*) FROM seen WHERE kind='round' AND day=?", (day,)).fetchone()[0]
                last = db.execute("SELECT max(due) FROM seen WHERE kind='round'").fetchone()[0]
                if count >= maximum or (last and now - last < gap):
                    return False
            return not bool(db.execute("SELECT 1 FROM seen WHERE kind='round' AND target=?", (target,)).fetchone())

    @_write(on_busy=False)
    def claim_round(self, target, now, *, gap=0, maximum=None):
        day = day_at(now)
        with self.database(write=True) as db:
            if maximum is not None:
                count = db.execute("SELECT count(*) FROM seen WHERE kind='round' AND day=?", (day,)).fetchone()[0]
                last = db.execute("SELECT max(due) FROM seen WHERE kind='round'").fetchone()[0]
                if count >= maximum or (last and now - last < gap):
                    return False
            return bool(db.execute("INSERT OR IGNORE INTO seen VALUES ('round', ?, ?, ?, 1)",
                                   (target, day, now)).rowcount)

    @_write()
    def unclaim(self, kind, target, *, lease_due=None):
        with self.database(write=True) as db:
            if lease_due is not None:
                if kind == 'notice':
                    return bool(db.execute(
                        'UPDATE seen SET handled=0, due=0 WHERE kind=? AND target=? AND handled=-1 AND due=?',
                        (kind, target, lease_due),
                    ).rowcount)
                return bool(db.execute(
                    'DELETE FROM seen WHERE kind=? AND target=? AND handled=-1 AND due=?',
                    (kind, target, lease_due),
                ).rowcount)
            if kind == 'notice':
                return bool(db.execute(
                    'UPDATE seen SET handled=0, due=0 WHERE kind=? AND target=? AND handled<=1',
                    (kind, target),
                ).rowcount)
            return bool(db.execute(
                'DELETE FROM seen WHERE kind=? AND target=? AND handled<=1',
                (kind, target),
            ).rowcount)

    @_write()
    def finish_sign(self, key, started, success):
        with self.database(write=True) as db:
            if success:
                changed = db.execute("""UPDATE seen SET handled=2
                    WHERE kind='sign' AND target=? AND handled=1""", (key,)).rowcount
                if changed:
                    self._increment(db, day_at(started), 'sign')
            else:
                db.execute("DELETE FROM seen WHERE kind='sign' AND target=? AND handled=1", (key,))

    @staticmethod
    def _count(db, day, kind):
        row = db.execute('SELECT count FROM counters WHERE day=? AND kind=?', (day, kind)).fetchone()
        return row[0] if row else 0

    @staticmethod
    def _increment(db, day, kind):
        db.execute('''INSERT INTO counters VALUES (?, ?, 1)
                    ON CONFLICT(day, kind) DO UPDATE SET count=count+1''', (day, kind))

    def count(self, kind, now):
        with self.database() as db:
            return self._count(db, day_at(now), kind)

    @_write()
    def increment(self, kind, now):
        with self.database(write=True) as db:
            self._increment(db, day_at(now), kind)

    @_write()
    def refund(self, kind, now):
        with self.database(write=True) as db:
            db.execute('UPDATE counters SET count=MAX(0, count-1) WHERE day=? AND kind=?',
                       (day_at(now), kind))

    def bar_rules(self, bar):
        with self.database() as db:
            row = db.execute('SELECT * FROM bar_rules WHERE bar=?', (bar,)).fetchone()
        return dict(row) if row else dict(bar=bar, rules_text='', custom_rules='', source_tid='', updated_at=0)

    @_write()
    def save_custom_rules(self, bar, text):
        with self.database(write=True) as db:
            db.execute("""INSERT INTO bar_rules(bar, custom_rules) VALUES (?, ?)
                ON CONFLICT(bar) DO UPDATE SET custom_rules=excluded.custom_rules""", (bar, text))

    @_write()
    def save_bar_rules(self, bar, text, source_tid, now):
        with self.database(write=True) as db:
            db.execute("""INSERT INTO bar_rules(bar, rules_text, source_tid, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(bar) DO UPDATE SET rules_text=excluded.rules_text,
                source_tid=excluded.source_tid, updated_at=excluded.updated_at""", (bar, text, source_tid, now))

    def reserve_model(self, now):
        return self.reserve_count('model', now, DAILY_MODEL_LIMIT)

    @_write(on_busy=False)
    def reserve_count(self, kind, now, limit, *, also=None):
        day = day_at(now)
        with self.database(write=True) as db:
            if self._count(db, day, kind) >= limit:
                return False
            if also is not None:
                other, other_limit = also
                if self._count(db, day, other) >= other_limit:
                    return False
                self._increment(db, day, other)
            self._increment(db, day, kind)
            return True

    @staticmethod
    def _reply_counts(db, tid, uid, day):
        return db.execute("""SELECT COUNT(*), COUNT(CASE WHEN tid=? THEN 1 END),
            COUNT(CASE WHEN user=? THEN 1 END) FROM action WHERE day=? AND status<>'rejected' AND id NOT LIKE 'new_thread:%'""", (tid, uid, day)).fetchone()

    def reply_counts(self, tid, uid, now):
        with self.database() as db:
            return tuple(self._reply_counts(db, tid, uid, day_at(now)))[1:]

    @classmethod
    def _reply_capacity(cls, db, tid, uid, limits, day):
        counts = cls._reply_counts(db, tid, uid, day)
        return all(count < limit for count, limit in zip(counts, limits))

    def reply_capacity(self, tid, uid, limits, now):
        with self.database() as db:
            return self._reply_capacity(db, tid, uid, limits, day_at(now))

    @_write(on_busy=False)
    def reserve_reply(self, key, tid, uid, limits, now, text='', *, bar='', title='',
                      reply_to_text='', peer_name='', drawn_id='', drawn_kind='', is_sub_reply=False, roam=None):
        day = day_at(now)
        with self.database(write=True) as db:
            if not self._reply_capacity(db, tid, uid, limits, day):
                return False
            if key.startswith("roam:") != (roam is not None):
                return False
            if roam is not None:
                observed, limit = roam
                if (not self._roam_ready(db, bar, observed, now, True)
                        or self._count(db, day, "roam_reply") >= min(12, limit)
                        or self._count(db, day, "roam_reply:" + bar.casefold()) >= 3
                        or not db.execute("SELECT 1 FROM seen WHERE kind='roam_read' AND target=? AND due=?",
                                          (tid, observed)).fetchone()):
                    return False
            inserted = db.execute("""INSERT OR IGNORE INTO action(id,tid,user,day,status,content,bar,title,ts,
                reply_to_text,peer_name,drawn_id,drawn_kind,is_sub_reply)
                VALUES (?, ?, ?, ?, 'unknown', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (key, tid, uid, day, text, bar, title, now, reply_to_text, peer_name,
                 drawn_id, drawn_kind, int(is_sub_reply))).rowcount
            if inserted and roam is not None:
                self._increment(db, day, "roam_reply")
                self._increment(db, day, "roam_reply:" + bar.casefold())
            return bool(inserted)

    @staticmethod
    def _thread_available(db, bar, now, limit):
        count, latest = db.execute("""SELECT COUNT(CASE WHEN day=? THEN 1 END), MAX(ts)
            FROM action WHERE id LIKE 'new_thread:%' AND bar=? AND status<>'rejected'
            AND (day=? OR ts>?)""", (day_at(now), bar, day_at(now), now - NEW_THREAD_GAP_SECONDS)).fetchone()
        return count < limit and (latest is None or now - latest >= NEW_THREAD_GAP_SECONDS)

    def thread_available(self, bar, now, limit):
        with self.database() as db:
            return self._thread_available(db, bar, now, limit)

    @_write(on_busy=None)
    def reserve_thread(self, bar, title, text, now, limit, *, drawn_id='', drawn_kind=''):
        day = day_at(now)
        with self.database(write=True) as db:
            if not self._thread_available(db, bar, now, limit):
                return None
            attempts = db.execute("""SELECT COUNT(*) FROM action
                WHERE day=? AND bar=? AND id LIKE 'new_thread:%'""", (day, bar)).fetchone()[0]
            key = f'new_thread:{day}:{bar}:{attempts + 1}'
            db.execute("""INSERT INTO action(id,tid,user,day,status,content,bar,title,ts,drawn_id,drawn_kind)
                VALUES (?, '', '', ?, 'unknown', ?, ?, ?, ?, ?, ?)""",
                (key, day, text, bar, title, now, drawn_id, drawn_kind))
            return key

    def action_status(self, key):
        with self.database() as db:
            row = db.execute('SELECT status FROM action WHERE id=?', (key,)).fetchone()
            return row[0] if row else None

    @_write()
    def finish_reply(self, key, status, text='', pid='', spid='', due=0, *,
                     error_detail='', breaker_until=0, tid=None, lookup_author='',
                     material_id='', finished_at=None, image_attached=None,
                     count_lzl_meme=False, lzl_meme_at=None):
        with self.database(write=True) as db:
            db.execute("""UPDATE action SET status=?, content=?, pid=?, spid=?, due=?,
                error_detail=?, tid=COALESCE(?, tid), lookup_author=?, ts=COALESCE(?, ts),
                drawn_id=CASE WHEN ?=0 THEN '' ELSE drawn_id END,
                drawn_kind=CASE WHEN ?=0 THEN '' ELSE drawn_kind END WHERE id=?""",
                (status, text, pid, spid, due, error_detail, tid, lookup_author, finished_at,
                 image_attached, image_attached, key))
            if status == 'sent' and count_lzl_meme and image_attached:
                quota_ts = lzl_meme_at if lzl_meme_at is not None else (finished_at if finished_at is not None else time.time())
                self._increment(db, day_at(quota_ts), 'lzl_meme')
            if status == "sent" and key.startswith("roam:"):
                db.execute("""UPDATE roam_bars SET reply_count=reply_count+1
                              WHERE bar_name=(SELECT bar FROM action WHERE id=?)""", (key,))
            if status == 'sent' and material_id:
                db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, 0, 1)',
                           ('material', material_id, day_at(finished_at)))
            if breaker_until:
                self._breaker(db, breaker_until, error_detail)

    def recent_thread_titles(self):
        with self.database() as db:
            return [row[0] for row in db.execute("""SELECT title FROM action
                WHERE id GLOB 'new_thread:*' AND status IN ('sent','verified_public','shadowbanned')
                AND trim(title)<>'' ORDER BY ts DESC, rowid DESC LIMIT 10""")]

    def recent_replies(self):
        with self.database() as db:
            return [row[0] for row in db.execute('''SELECT content FROM action
                WHERE content<>'' AND status<>'rejected' ORDER BY rowid DESC LIMIT 30''')]

    def own_child(self, tid, spid):
        with self.database() as db:
            return bool(db.execute('SELECT 1 FROM action WHERE tid=? AND spid=?', (tid, spid)).fetchone())

    def due(self, now):
        with self.database() as db:
            return db.execute('''SELECT id, tid, pid, spid, content, ts, lookup_author FROM action WHERE status='sent' AND due<=?
                ORDER BY due, rowid''', (now,)).fetchall()

    @_write()
    def defer_verify(self, key, due):
        with self.database(write=True) as db:
            db.execute('UPDATE action SET due=? WHERE id=? AND status=\'sent\'', (due, key))

    @_write()
    def expire_verification(self, key):
        with self.database(write=True) as db:
            db.execute("""UPDATE action SET status='unknown', error_detail=?, lookup_author=''
                WHERE id=? AND status='sent'""", ('超时未能确认公开可见', key))

    @_write()
    def verify(self, key, visible, breaker_until, *, pid=None, spid=None, checked_at=None):
        status = 'verified_public' if visible else 'shadowbanned'
        with self.database(write=True) as db:
            changed = db.execute("""UPDATE action SET status=?, pid=COALESCE(?, pid),
                spid=COALESCE(?, spid), lookup_author='' WHERE id=? AND status='sent'""",
                (status, pid, spid, key)).rowcount
            if changed:
                if visible and key.startswith("roam:"):
                    db.execute("""UPDATE roam_bars SET delete_count=0
                        WHERE bar_name=(SELECT bar FROM action WHERE id=?)""", (key,))
                if not visible and key.startswith("roam:"):
                    db.execute("""UPDATE roam_bars SET delete_count=delete_count+1,first_seen_at=0,
                        state=CASE WHEN delete_count>=1 OR state='blocked' THEN 'blocked' ELSE 'cooldown' END,
                        next_allowed_at=CASE WHEN delete_count>=1 OR state='blocked' THEN 0 ELSE max(next_allowed_at,?) END,
                        reason='回复不可见' WHERE bar_name=(SELECT bar FROM action WHERE id=?)""",
                        ((checked_at if checked_at is not None else time.time()) + 7 * 86400, key))
                streak = 0 if visible else self._state(db, 'shadow_streak') + 1
                self._set_state(db, 'shadow_streak', streak)
                if streak >= 2:
                    self._breaker(db, breaker_until, 'shadowbanned')

    def _thread_titles(self, db, tids):
        tids = tuple(tid for tid in tids if tid)
        if not tids:
            return {}
        slots = ','.join('?' for _ in tids)
        rows = db.execute(f"""SELECT tid, title, id GLOB 'new_thread:*' AS preferred, ts
            FROM action WHERE tid IN ({slots}) AND trim(title) != ''
            UNION ALL SELECT tid, title, 0, ts FROM digests
            WHERE tid IN ({slots}) AND trim(title) != ''
            ORDER BY preferred, ts""", (*tids, *tids))
        return {row['tid']: row['title'] for row in rows}

    def thread_title(self, tid: str) -> str:
        with self.database() as db:
            return self._thread_titles(db, (tid,)).get(tid, '')

    def is_own_thread(self, tid: str) -> bool:
        if not tid:
            return False
        with self.database() as db:
            return db.execute("""SELECT 1 FROM action WHERE id GLOB 'new_thread:*'
                AND tid=? AND status IN ('sent', 'verified_public', 'shadowbanned') LIMIT 1""",
                              (tid,)).fetchone() is not None

    def has_recent_digest(self, tid, since_ts):
        with self.database() as db:
            return db.execute('SELECT 1 FROM digests WHERE tid=? AND ts>=? LIMIT 1',
                              (tid, since_ts)).fetchone() is not None

    @_write()
    def save_digest(self, now, text, *, bar='', tid='', title='', is_roam=False):
        with self.database(write=True) as db:
            return db.execute('INSERT INTO digests(ts, text, bar, tid, title, is_roam) VALUES (?, ?, ?, ?, ?, ?)',
                              (now, text, bar, tid, title, int(is_roam))).lastrowid

    def pending_digest_vectors(self, model, limit=20, *, skip=()):
        with self.database() as db:
            rows = db.execute("""SELECT d.id, d.bar, d.title, d.text FROM digests d
                LEFT JOIN digest_vectors v ON v.digest_id=d.id AND v.model=?
                WHERE v.digest_id IS NULL ORDER BY d.id DESC""", (model,))
            return list(islice((row for row in rows if row['id'] not in skip), max(0, min(20, limit))))

    @_write()
    def save_digest_vector(self, digest_id, model, vector):
        data = array('f', vector)
        if data and all(math.isfinite(value) for value in data) and any(data):
            with self.database(write=True) as db:
                db.execute('INSERT OR REPLACE INTO digest_vectors VALUES (?, ?, ?, ?)',
                           (digest_id, model, len(data), data.tobytes()))

    def search_digests_semantic(self, query_text, query_vec, *, limit=6, now=None, model=None, minimum=0.58, resident_reply=False):
        now = time.time() if now is None else now
        query = query_text.strip().lower()
        with self.database() as db:
            rows = db.execute("""SELECT d.*, d.id AS row_id, 'digest' AS kind,
                0 AS recommended_owner, v.vec, v.dim
                FROM digests d LEFT JOIN digest_vectors v
                ON d.id=v.digest_id AND (? IS NULL OR v.model=?)
                WHERE (NOT ? OR d.is_roam=0) AND ((? AND v.dim=?) OR (? != '' AND
                (instr(lower(d.title), ?) OR instr(lower(d.text), ?) OR instr(lower(d.bar), ?))))
                ORDER BY d.ts DESC, d.id DESC""",
                              (model, model, resident_reply, bool(query_vec), len(query_vec or ()),
                               query, query, query, query)).fetchall()
        results = []
        for row in rows:
            lexical = bool(query and any(query in row[key].lower() for key in ('bar', 'title', 'text')))
            vector = row['vec']
            similarity = cosine(query_vec, array('f', vector)) if (
                query_vec and vector and len(vector) == 4 * row['dim']) else 0.0
            if not lexical and not (math.isfinite(similarity) and similarity >= minimum):
                continue
            age = (now - row['ts']) / 86400
            weight = 1.0 if age <= 7 else 0.85 if age <= 30 else 0.68
            entry = {key: row[key] for key in row.keys() if key not in ('vec', 'dim')}
            results.append({**entry, 'similarity': similarity, 'score': max(similarity, 0.8 if lexical else 0) * weight})
        return sorted(results, key=lambda row: row['score'], reverse=True)[:limit]

    @_write()
    def upsert_peer(self, uid, *, self_uid, name='', bar='', title='', reply='', tid='', impression='', now=None):
        key = peer_key(uid)
        if not uid or not key or not self_uid or str(uid) == str(self_uid):
            return False
        now = time.time() if now is None else now

        def clean(value, limit):
            value = re.sub(r'(?:https?://|www\.)\S+', '', str(value), flags=re.I)
            return safe_text(redact_ids(value), self.credentials.values())[:limit]

        name, bar = clean(name, 100), clean(bar, 100)
        raw_impression = unicodedata.normalize('NFKC', str(impression))
        impression = clean(impression, 60) if not PEER_INSTRUCTION.search(raw_impression) else ''
        encounter = {'day': datetime.fromtimestamp(now).strftime('%m-%d'), 'bar': bar,
                     'title': clean(title, 50), 'my_reply': clean(reply, 80)}
        with self.database(write=True) as db:
            row = db.execute('SELECT * FROM peers WHERE peer_key=?', (key,)).fetchone()
            prior = row['name'] if row else ''
            prev_name = prior if prior and name and prior != name else row['prev_name'] if row else ''
            recent = json.loads(row['recent_json']) if row else []
            db.execute('INSERT OR REPLACE INTO peers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (key, name or prior, prev_name, bar, (row['meet_count'] if row else 0) + 1,
                        impression or (row['impression'] if row else ''),
                        json.dumps([encounter, *recent[:2]], ensure_ascii=False), tid, now))
        return True

    def lookup_peers(self, uids, *, self_uid='', limit=3):
        keys = list(dict.fromkeys(peer_key(uid) for uid in uids if uid and str(uid) != str(self_uid)))
        keys = [key for key in keys if key]
        if not keys or limit <= 0:
            return []
        with self.database() as db:
            rows = db.execute(f"""SELECT name, prev_name, meet_count, impression, recent_json
                FROM peers WHERE peer_key IN ({','.join('?' for _ in keys)})
                ORDER BY updated_at DESC LIMIT ?""", (*keys, limit))
            return [{**{'name': row['name'], '搭话次数': row['meet_count'],
                        '特点印象': row['impression'], '近期交集': json.loads(row['recent_json'])},
                     **({'曾用名': row['prev_name']} if row['prev_name'] else {})} for row in rows]

    def recall(self, now):
        with self.database() as db:
            return [row[0] for row in db.execute('''SELECT text FROM digests
                WHERE ts>=? ORDER BY id DESC LIMIT 5''', (now - 30 * 86400,))]

    def recall_entries(self, now, *, query='', tid='', include_shares=False):
        entries = '''WITH entries AS (
            SELECT id AS row_id, 'digest' AS kind, ts, tid, bar, title, text FROM digests
            WHERE is_roam=0 OR :include_shares
            UNION ALL
            SELECT rowid, CASE WHEN id GLOB 'new_thread:*' THEN 'thread' ELSE 'reply' END,
                COALESCE(NULLIF(ts, 0), CAST(strftime('%s', day, 'utc') AS REAL), 0),
                tid, bar, title, content
            FROM action WHERE status IN ('sent', 'verified_public', 'shadowbanned')
                AND (id NOT GLOB 'roam:*' OR :include_shares)
        )'''
        share_join = """LEFT JOIN seen AS shared ON shared.kind='owner_recommended'
                          AND shared.target=entries.tid AND :include_shares"""
        params = {'include_shares': include_shares, 'tid': tid, 'query': query.lower(),
                  'since': now - 30 * 86400, 'shared_tid': None}
        with self.database() as db:
            shared = None
            if include_shares and not (query or tid):
                shared = db.execute(entries + f'''
                    SELECT entries.*, shared.due AS ts_shared, 1 AS recommended_owner
                    FROM entries {share_join}
                    WHERE shared.due >= :since
                    ORDER BY shared.due DESC, entries.kind='digest' DESC, ts DESC, row_id DESC LIMIT 1
                ''', params).fetchone()
                if shared:
                    params['shared_tid'] = shared['tid']
            if tid:
                selection = 'entries.tid=:tid'
            elif query:
                selection = '''(instr(lower(title), :query) OR instr(lower(text), :query)
                                OR instr(lower(bar), :query))'''
            else:
                selection = '''ts>=:since AND (:shared_tid IS NULL OR entries.kind!='digest'
                                               OR entries.tid!=:shared_tid)'''
            rows = db.execute(entries + f'''
                SELECT entries.*, shared.target IS NOT NULL AS recommended_owner
                FROM entries {share_join} WHERE {selection}
                ORDER BY ts DESC, row_id DESC LIMIT :limit
            ''', {**params, 'limit': 6 if query or tid else 5}).fetchall()
            return ([shared] if shared else []) + rows

    @_write()
    def mark_owner_recommended(self, tid, now):
        with self.database(write=True) as db:
            db.execute('INSERT OR IGNORE INTO seen VALUES (?, ?, ?, ?, ?)',
                       ('owner_recommended', tid, day_at(now), now, 1))

    def action_page(self, limit, offset):
        with self.database() as db:
            rows = [dict(row) for row in db.execute(f"""SELECT {_ACTION_FIELDS}, s.target IS NOT NULL AS recommended_owner
                FROM action a LEFT JOIN seen s ON s.kind='owner_recommended' AND s.target=a.tid AND a.tid<>''
                ORDER BY ts DESC,row_id DESC LIMIT ? OFFSET ?""", (limit, offset))]
            titles = self._thread_titles(db, {row['tid'] for row in rows if not row['title']})
        for row in rows:
            row['title'] = row['title'] or titles.get(row['tid'], '')
        return rows

    def thread_page(self, *, limit, offset, query='', bar='', status='', day=''):
        filters, args = [], []
        if query:
            filters.append("""instr(lower(card.tid || ' ' || card.bar || ' ' || card.title || ' ' || card.digest_text),lower(?))>0
                OR EXISTS(SELECT 1 FROM floors f WHERE f.thread_key=card.thread_key AND
                    instr(lower(f.content || ' ' || f.reply_to_text || ' ' || f.peer_name ||
                                ' ' || f.error_detail || ' ' || f.title),lower(?))>0)""")
            args.extend((query, query))
        if bar:
            filters.append("rtrim(card.bar,'吧')=rtrim(?,'吧')")
            args.append(bar)
        if day:
            filters.append("card.latest_day>=?")
            args.append(day)
        entry_filters = {
            'new_thread': "f.kind='new_thread'", 'reply': "f.kind='reply' AND NOT f.is_sub_reply",
            'sub_reply': "f.is_sub_reply", 'abnormal': "f.status IN ('shadowbanned','rejected','unknown')",
        }
        if status == 'recommended':
            filters.append('card.recommended_owner')
        elif status == 'drawn':
            filters.append('card.has_drawn')
        elif status and status != 'all':
            match = entry_filters.get(status)
            if match is None:
                match = 'f.status=?'
                args.append(status)
            filters.append(f'EXISTS(SELECT 1 FROM floors f WHERE f.thread_key=card.thread_key AND ({match}))')
        where = ' WHERE ' + ' AND '.join(f'({condition})' for condition in filters) if filters else ''
        with self.database() as db:
            cards = [dict(row) for row in db.execute(f"""
                WITH ledger AS (SELECT {_ACTION_FIELDS}, {_THREAD_KEY} AS thread_key FROM action a),
                floors AS (
                    SELECT *,
                        FIRST_VALUE(bar) OVER (PARTITION BY thread_key
                            ORDER BY (bar<>'') DESC,ts DESC,row_id DESC) AS thread_bar,
                        FIRST_VALUE(title) OVER (PARTITION BY thread_key
                            ORDER BY (title<>'') DESC,ts DESC,row_id DESC) AS thread_title
                    FROM ledger
                ),
                grouped AS (
                    SELECT thread_key, tid, MAX(ts) AS ts, COUNT(*) AS floor_count,
                        MAX(thread_bar) AS bar, MAX(thread_title) AS title,
                        MAX(kind='new_thread') AS is_own_thread,
                        SUM(status IN ('shadowbanned','rejected','unknown')) AS abnormal_count,
                        MAX(drawn_id<>'') AS has_drawn
                    FROM floors GROUP BY thread_key,tid
                ), digest_rank AS (
                    SELECT *, row_number() OVER(PARTITION BY tid ORDER BY ts DESC,id DESC) AS rank
                    FROM digests WHERE tid<>''
                ), keys AS (
                    SELECT thread_key FROM grouped UNION SELECT tid FROM digest_rank
                ), card AS (
                    SELECT k.thread_key, COALESCE(g.tid,d.tid,'') AS tid,
                        COALESCE(NULLIF(g.bar,''),d.bar,'') AS bar,
                        COALESCE(NULLIF(g.title,''),d.title,'') AS title,
                        MAX(COALESCE(g.ts,0),COALESCE(d.ts,0)) AS latest_ts,
                        date(MAX(COALESCE(g.ts,0),COALESCE(d.ts,0)), 'unixepoch','localtime') AS latest_day,
                        COALESCE(d.text,'') AS digest_text, COALESCE(g.floor_count,0) AS floor_count,
                        COALESCE(g.abnormal_count,0) AS abnormal_count, COALESCE(g.has_drawn,0) AS has_drawn,
                        COALESCE(g.is_own_thread,0) AS is_own_thread, s.target IS NOT NULL AS recommended_owner
                    FROM keys k LEFT JOIN grouped g ON g.thread_key=k.thread_key
                    LEFT JOIN digest_rank d ON d.tid=k.thread_key AND d.rank=1
                    LEFT JOIN seen s ON s.kind='owner_recommended' AND s.target=COALESCE(g.tid,d.tid)
                )
                SELECT * FROM card{where} ORDER BY latest_ts DESC,thread_key DESC LIMIT ? OFFSET ?
                """, (*args, limit, offset))]
            if not cards:
                return cards
            by_key = {card['thread_key']: card for card in cards}
            for card in cards:
                card['entries'] = []
            tids = [card['tid'] for card in cards if card['tid']]
            orphans = [int(card['thread_key'][4:]) for card in cards if not card['tid']]
            for row in db.execute(f"""SELECT {_ACTION_FIELDS}, {_THREAD_KEY} AS thread_key FROM action a
                    WHERE a.tid IN (SELECT value FROM json_each(?))
                       OR a.rowid IN (SELECT value FROM json_each(?))
                    ORDER BY ts,row_id""", (json.dumps(tids), json.dumps(orphans))):
                entry = dict(row)
                card = by_key[entry.pop('thread_key')]
                entry['recommended_owner'] = card['recommended_owner']
                entry['title'] = entry['title'] or card['title']
                card['entries'].append(entry)
        return cards

    def peer_page(self, query, limit, offset):
        condition = "instr(lower(name || ' ' || prev_name || ' ' || bar || ' ' || impression),lower(?))>0"
        with self.database() as db:
            total = db.execute(f'SELECT count(*) FROM peers WHERE {condition}', (query,)).fetchone()[0]
            rows = [dict(row) for row in db.execute(f"""SELECT * FROM peers WHERE {condition}
                ORDER BY meet_count DESC,updated_at DESC,peer_key LIMIT ? OFFSET ?""", (query, limit, offset))]
        return rows, total

    def clock_activity(self, day, now, end):
        with self.database() as db:
            rows = [dict(row) for row in db.execute(f"""SELECT {_ACTION_FIELDS} FROM action a
                       WHERE a.day=? OR (a.status='sent' AND a.due>0 AND a.due<?)
                       ORDER BY ts,row_id""", (day, end))]
            rounds, last = db.execute("""SELECT COUNT(CASE WHEN day=? THEN 1 END),MAX(due)
                       FROM seen WHERE kind='round'""", (day,)).fetchone()
            claimed = {row[0] for row in db.execute("SELECT target FROM seen WHERE kind='round' AND day=?", (day,))}
            cooldown = self._state(db, 'breaker_until') or 0
        return rows, rounds, last or 0, claimed, max(now, cooldown)

    def feeds(self, *, limit=50, offset=0, which='all'):
        data = {'digests': [], 'actions': []}
        page = limit, min(offset, (1 << 63) - 1)
        with self.database() as db:
            if which in ('all', 'digests'):
                data['digests'] = [dict(row) for row in db.execute('''
                    SELECT id AS row_id, ts, text, bar, tid, title FROM digests
                    ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?''', page)]
            if which in ('all', 'actions'):
                rows = db.execute('''SELECT rowid AS row_id, tid, bar, title, day, due,
                    CASE WHEN id GLOB 'new_thread:*' THEN 'new_thread' ELSE 'reply' END AS kind,
                    COALESCE(spid, '') <> '' OR id GLOB 'notice:*' OR is_sub_reply AS is_sub_reply,
                    EXISTS(SELECT 1 FROM seen WHERE kind='owner_recommended'
                           AND target=action.tid) AS recommended_owner,
                    COALESCE(NULLIF(ts, 0), CAST(strftime('%s', day, 'utc') AS REAL), 0) AS ts,
                    status, content, error_detail FROM action
                    ORDER BY ts DESC, rowid DESC LIMIT ? OFFSET ?''', page)
                data['actions'] = [
                    {**dict(row), 'recommended_owner': bool(row['recommended_owner']),
                     'is_sub_reply': bool(row['is_sub_reply'])}
                    for row in rows
                ]
            entries = data['digests'] + data['actions']
            titles = self._thread_titles(db, {row['tid'] for row in entries if not row['title'].strip()})
            for row in entries:
                if not row['title'].strip():
                    row['title'] = titles.get(row['tid'], '')
        return data

    def health(self, now, auth_status, limit, *, persist=True):
        with self.database() as db:
            replies = db.execute("SELECT COUNT(*) FROM action WHERE day=? AND status<>'rejected' AND id NOT LIKE 'new_thread:%'", (day_at(now),)).fetchone()[0]
            verification_query = """SELECT COUNT(CASE WHEN status='verified_public' THEN 1 END),
                COUNT(CASE WHEN status='shadowbanned' THEN 1 END) FROM action"""
            public, hidden = db.execute(verification_query).fetchone()
            today_public, today_hidden = db.execute(verification_query + ' WHERE day=?', (day_at(now),)).fetchone()
            until = self._state(db, 'breaker_until')
            notices = []
            if auth_status in ('unconfigured', 'expired'):
                notices.append('tieba_auth_needed')
            if until > now:
                notices.append('tieba_write_breaker')
            data = {'auth_status': auth_status, 'daily_replies': replies, 'daily_limit': limit,
                    'daily_signs': self._count(db, day_at(now), 'sign'),
                    'daily_reads': self._count(db, day_at(now), 'read'),
                    'daily_model_calls': self._count(db, day_at(now), 'model'),
                    'verified_public': public, 'shadowbanned': hidden, 'breaker_until': until,
                    'today_verified_public': today_public, 'today_shadowbanned': today_hidden,
                    'breaker_reason': str(self._state(db, 'breaker_reason') or ''),
                    'soft_notice': ','.join(notices), 'updated_at': now}
        if persist:
            signal = auth_status, until, data['soft_notice']
            with self._lock:
                last_at, last_signal = self._last_health
                if signal != last_signal or now - last_at >= 30:
                    atomic_json(self.path.parent / 'health.json', {
                        **data, 'breaker_reason': safe_text(data['breaker_reason'], self.credentials.values()),
                    })
                    self._last_health = now, signal
        return data
