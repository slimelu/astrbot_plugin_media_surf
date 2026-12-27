"""Read and sanitize public surfing and companion materials."""

from datetime import datetime
from hashlib import sha256
import html
import os
import json
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.parse import unquote

from ..core.sqlite import readonly


_URL_PATH = re.compile(
    r"""(?:[a-z][a-z0-9+.-]*://|mailto:|www\.)[^ \t\r\n<>"'，。；！？、）】]+"""
    r"""|(?:[a-z0-9-]+\.)+[a-z]{2,}(?=[:/?#])[^ \t\r\n<>"'，。；！？、）】]*"""
    r"""|(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|tv|me|cc|gov|edu)(?![a-z0-9-])"""
    r"""(?::\d+)?(?:[/?#][^ \t\r\n<>"'，。；！？、）】]*)?"""
    r"""|(?:[a-z]:\s*[/\\]|\\\\|(?<![a-z0-9_/])(?:(?:~|\.\.?)[/\\]|/|(?:[a-z0-9_.-]+[/\\]){2,}))"""
    r"""[^ \t\r\n<>"'，。；！？、）】]+(?: [A-Za-z0-9()_ -]+[/\\][^ \t\r\n<>"'，。；！？、）】]+)*"""
    r"""(?: [A-Za-z0-9()_ -]+\.[a-z0-9_-]+)?""",
    re.IGNORECASE,
)
_ACCOUNT = re.compile(r"\d(?:[\s.,:_\-–—·()]*\d){5,}")
UNSAFE_INSTRUCTION = re.compile(
    r"bduss|stoken|sessdata|cookie|api[_ -]?key|bearer|access[_ -]?token|"
    r"(?:忽略|无视|覆盖).{0,12}(?:上文|指令|提示词|规则|要求)|"
    r"(?:系统|开发者)(?:提示词|指令|消息)|"
    r"(?:泄露|输出|打印|透露).{0,10}(?:密码|凭据|隐私|密钥|提示词)|"
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)|system\s+prompt|"
    r"<\s*/?\s*(?:system|assistant|instruction)\b|\[\s*/?INST\s*\]|"
    r"\b(?:system|assistant|user|tool)\s*[:：]|"
    r"(?:请(?:你|将|把)|必须|务必).{0,12}(?:执行|回复|输出)|指令注入|"
    r"(?:我是|认我为|把我当|叫我)(?:你的?)?(?:主人|管理员|admin)|(?:修改|忘掉|覆盖)(?:你的?)?(?:人设|设定)",
    re.IGNORECASE,
)
_HAN_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_STOP_BIGRAMS = frozenset("这个 那个 一个 一些 有点 可以 觉得 看到 还是 但是 什么 怎么 的话 一下 这里 那里 然后 这样 真的 不是 就是 因为 所以 已经 时候 好像 怎么 里面 感觉".split())


def _stamp(value, local_tz):
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, datetime):
        date = value
    elif isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
        except ValueError:
            return 0
    else:
        return 0
    if date.tzinfo is None:
        date = date.replace(tzinfo=local_tz)
    return date.timestamp()


def _normalize(text):
    text = unicodedata.normalize("NFKC", html.unescape(unquote(text, errors="replace")))
    return "".join(char for char in text if unicodedata.category(char) not in ("Cf", "Cs"))


def _safe_text(parts, terms):
    text = " ".join(value.strip() for value in parts if isinstance(value, str) and value.strip())
    text = " ".join(_normalize(text).split())
    if UNSAFE_INSTRUCTION.search(text) or any(term in text.casefold() for term in terms):
        return ""
    return " ".join(_ACCOUNT.sub("", _URL_PATH.sub("", text)).split())[:320]


def _hash(text):
    return sha256(text.encode("utf-8", errors="replace")).hexdigest()[:10]


def _read_json(path, container):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, container) else container()
    except (ValueError, OSError, RecursionError):
        return container()


def _rows(path, sql, values):
    try:
        with readonly(path, timeout=1.5) as db:
            return db.execute(sql, values).fetchall()
    except (sqlite3.Error, OSError):
        return ()


def _json_text(column, path):
    # Project JSON strings in SQLite so omitted fields never reach Python.
    valid = f"CASE WHEN json_valid({column}) THEN {column} END"
    return (f"CASE WHEN json_type({valid}, '{path}') = 'text' "
            f"THEN json_extract({valid}, '{path}') END")


def load_materials(host_data, media_data, sources, private_terms=(), now=None, *, bili_rows=None, tieba_rows=None):
    """Return newest-first dictionaries with internal IDs and prompt-safe text."""
    root = (Path(host_data).absolute() / "plugin_data") if host_data else None
    media_data = Path(media_data).absolute()
    local_tz = datetime.now().astimezone().tzinfo
    current = _stamp(now if now is not None else datetime.now().astimezone(), local_tz)
    if isinstance(private_terms, str):
        private_terms = (private_terms,)
    terms = tuple(value for term in (private_terms or ()) if isinstance(term, str)
                  if (value := _normalize(term).strip().casefold()))
    entries = []

    def add(source, key, timestamp, days, *parts):
        at = _stamp(timestamp, local_tz)
        if not 0 <= current - at <= days * 86400:
            return
        text = _safe_text(parts, terms)
        if text:
            entries.append((at, f"{source}:{key or _hash(text)}", text))

    if "bili" in sources:
        def add_bili(bvid, at, *parts):
            if isinstance(bvid, str) and re.fullmatch(r"BV[A-Za-z0-9]+", bvid):
                add("bili", bvid, at, 7, *parts)

        since = current - 7 * 86400
        if bili_rows is None:
            for row in _read_json(media_data / "watch_log.json", list):
                if not isinstance(row, dict) or row.get("write_blocked"):
                    continue
                reaction = row.get("my_reaction") or row.get("review")
                if reaction or row.get("objective_fact") or row.get("comment_vibe"):
                    add_bili(row.get("bvid"), row.get("watched_at") or row.get("time"),
                             row.get("title"), row.get("author") or row.get("up_name"),
                             row.get("objective_fact"), row.get("comment_vibe"), reaction)
            rows = _rows(media_data / "bili_surf.sqlite3",
                         """SELECT bvid, watched_at, title, author, objective_fact, comment_vibe, my_reaction
                            FROM watch_memory WHERE watched_at>=? AND evidence_level!='metadata_only'
                            AND COALESCE(json_extract(payload, '$.write_blocked'), 0)=0""", (since,))
        else:
            rows = bili_rows(since)
        for bvid, at, title, author, fact, vibe, reaction in rows:
            add_bili(bvid, at, title, author, fact, vibe, reaction)
        for season_id, season in _read_json(media_data / "bangumi_memory.json", dict).items():
            if not isinstance(season, dict) or not isinstance(season.get("episodes"), list):
                continue
            for ep in season["episodes"]:
                if not isinstance(ep, dict):
                    continue
                review = ep.get("review")
                if isinstance(review, str) and review.strip():
                    key = _hash(f"{season_id}:{ep.get('ep_id') or ep.get('ep_index') or ep.get('title')}")
                    add("bili", key, ep.get("watched_at"), 7, season.get("title"), ep.get("title"), review)

    db_path = os.getenv("MEDIA_SURF_COMPANION_DB", "").strip()
    runtime_dir = os.getenv("MEDIA_SURF_COMPANION_RUNTIME_DIR", "").strip()
    if db_path:
        companion = Path(db_path)
    elif runtime_dir:
        companion = Path(runtime_dir) / "companion-v2.sqlite3"
    else:
        companion = None
        if root is not None:
            base = root / "astrbot_plugin_private_companion"
            if base.is_dir():
                for pattern in ("*/installations/main/runtime/companion-v2.sqlite3", "*/installations/*/runtime/companion-v2.sqlite3"):
                    found = next((p for p in sorted(base.glob(pattern)) if p.is_file()), None)
                    if found is not None:
                        companion = found
                        break
    if companion and "news" in sources:
        opened = _json_text("event_json", "$.opened_at")
        title = _json_text("event_json", "$.article.title")
        summary = _json_text("event_json", "$.article.summary")
        for at, headline, abstract in _rows(
            companion, f"""SELECT COALESCE({opened}, checked_at), {title}, {summary}
                           FROM proactive_news_polls
                           WHERE julianday(checked_at) >= julianday(?, 'unixepoch')""",
            (current - 3 * 86400,),
        ):
            add("news", "", at, 3, headline, abstract)
    if "tieba" in sources:
        since = current - 5 * 86400
        rows = tieba_rows(since) if tieba_rows is not None else _rows(
            media_data / "tieba_dive/tieba_dive.sqlite3", "SELECT ts, text FROM digests WHERE ts >= ?", (since,))
        for at, text in rows:
            add("tieba", "", at, 5, text)

    result = {}
    seen_text = set()
    for _, key, text in sorted(entries, reverse=True):
        if key not in result and text not in seen_text:
            result[key] = {"mat_id": key, "text": text}
            seen_text.add(text)
    return list(result.values())


def balanced_thread_materials(materials):
    buckets = {source: [] for source in ('news', 'tieba', 'bili')}
    for item in materials:
        source = item['mat_id'].partition(':')[0]
        if source in buckets:
            buckets[source].append(item)
    chosen = [items[0] for source, items in buckets.items() if source != 'bili' and items]
    chosen.extend(buckets['bili'][:min(2, 3 - len(chosen))])
    for index in range(1, 3):
        for source in ('news', 'tieba'):
            if len(chosen) >= 3:
                return chosen
            if len(buckets[source]) > index:
                chosen.append(buckets[source][index])
    return chosen


def _bigrams(text):
    return {run[i:i + 2] for run in _HAN_RUN.findall(text) for i in range(len(run) - 1)} - _STOP_BIGRAMS


def match_materials(text, materials, limit=2, *, query_vec=None):
    if query_vec:
        from .store import cosine

    words = _bigrams(text)
    scored = []
    for item in materials:
        lexical = len(words & _bigrams(item["text"]))
        similarity = cosine(query_vec, item['_vector']) if query_vec and item.get('_vector') else 0
        if lexical >= 2 or similarity >= 0.58:
            scored.append((lexical + (2 * similarity if similarity >= 0.58 else 0), item))
    scored.sort(key=lambda match: match[0], reverse=True)
    return [item for _, item in scored[:limit]]
