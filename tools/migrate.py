"""Migrate an offline dsh_media installation or the Bilibili + Tieba pair."""
import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if __package__ and "." in __package__:
    from ..media.bili_surf.settings import normalize_settings
    from ..media.bili_surf.store import COMPLETE, SurfStore, encoded
else:
    sys.path.insert(0, str(ROOT))
    from media.bili_surf.settings import normalize_settings
    from media.bili_surf.store import COMPLETE, SurfStore, encoded


DSH_PLUGINS = ("astrbot_plugin_dsh_media", "dsh_media")
LEGACY_FILES = ("seen_videos.json", "video_memory.json", "watch_log.json", "taste_profile.json")
LEGACY_PLUGIN = "astrbot_plugin_bili_scroll"
TIEBA_PLUGIN = "astrbot_plugin_tieba_dive"
TIEBA_DB = "tieba_dive.sqlite3"
TIEBA_FILES = ("credentials.json", "device.json", "health.json", "usage_log.jsonl")
TIEBA_RECEIPT = ".legacy-migration.json"
BILI_MATERIALS = ("bangumi_memory.json",)
MEDIA_PLUGIN = "astrbot_plugin_media_surf"
MIGRATION_SENTINEL_VERSION = "3.6.0"
MIGRATION_SENTINEL_FILE = ".full_migrate_sentinel.json"
MIGRATION_SENTINEL_SCOPE = "full"
_SENTINEL_FILES = frozenset({
    MIGRATION_SENTINEL_FILE,
    ".config_migrate_sentinel.json",
    ".migrate_sentinel.json",
})
COOKIE_KEYS = {
    "SESSDATA": "SESSDATA", "bili_jct": "BILI_JCT", "DedeUserID": "DEDE_USER_ID",
    "refresh_token": "REFRESH_TOKEN", "DedeUserID__ckMd5": "DEDE_USER_ID_CKMD5", "sid": "SID",
    "buvid3": "BUVID3", "buvid4": "BUVID4",
}
SETTING_KEYS = {
    "enabled": "ENABLE_PROACTIVE", "search_provider_id": "PROACTIVE_INTENT_PROVIDER_ID",
    "sleep_start": "SLEEP_START", "sleep_end": "SLEEP_END", "rounds_per_day": "PROACTIVE_TIMES_COUNT",
    "per_round_limit": "PROACTIVE_VIDEO_COUNT", "daily_watch_limit": "PROACTIVE_DAILY_LIMIT",
    "favorite_folder_id": "PROACTIVE_FAV_FOLDERS", "special_follow_uids": "PROACTIVE_FOLLOW_UIDS",
    "like_enabled": "PROACTIVE_LIKE", "like_min_score": "PROACTIVE_LIKE_MIN_SCORE",
    "favorite_enabled": "PROACTIVE_FAV", "favorite_min_score": "PROACTIVE_FAV_MIN_SCORE",
    "follow_enabled": "PROACTIVE_FOLLOW", "follow_min_score": "PROACTIVE_FOLLOW_MIN_SCORE",
    "comment_enabled": "PROACTIVE_COMMENT", "comment_min_score": "PROACTIVE_COMMENT_MIN_SCORE",
    "comment_daily_limit": "PROACTIVE_COMMENT_DAILY_LIMIT", "reply_enabled": "ENABLE_REPLY",
    "reply_daily_limit": "AUTONOMOUS_REPLY_DAILY_LIMIT", "dynamic_enabled": "ENABLE_DYNAMIC",
    "dynamic_daily_limit": "AUTONOMOUS_DYNAMIC_DAILY_LIMIT", "pm_enabled": "ENABLE_PRIVATE_MESSAGES",
    "pm_daily_limit": "AUTONOMOUS_PRIVATE_DAILY_LIMIT", "share_enabled": "ENABLE_OWNER_RECOMMEND",
}
ACTION_KINDS = {
    "like": "like", "favorite": "favorite", "follow": "follow", "proactive_comment": "comment",
    "comment_reply": "reply", "post_dynamic": "dynamic", "proactive_owner_recommend": "share",
}



class SourceChanged(RuntimeError):
    """A live writer changed files while the migration was taking a snapshot."""


def read_json(raw):
    return json.loads(raw.decode("utf-8-sig"))


def read_migration_sentinel(sentinel_path):
    try:
        data = json.loads(Path(sentinel_path).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _file_stat_marker(path):
    p = Path(path)
    if not p.is_file():
        return None
    try:
        st = p.stat()
        return {"path": str(p.resolve()), "mtime_ns": st.st_mtime_ns, "size": st.st_size}
    except OSError:
        return None


def sentinel_matches(
    sentinel_path,
    config_path,
    *,
    version=MIGRATION_SENTINEL_VERSION,
    scope=MIGRATION_SENTINEL_SCOPE,
    destination=None,
    mode=None,
    source_paths_to_check=None,
):
    cfg = Path(config_path)
    if not cfg.is_file():
        return False
    data = read_migration_sentinel(sentinel_path)
    if not data or data.get("version") != version or data.get("scope") != scope:
        return False
    try:
        st = cfg.stat()
        resolved = str(cfg.resolve())
    except OSError:
        return False
    if (
        data.get("config_path") != resolved
        or data.get("mtime_ns") != st.st_mtime_ns
        or data.get("size") != st.st_size
    ):
        return False
    if mode is not None and data.get("mode") != mode:
        return False
    if destination is not None:
        dest = Path(destination)
        if not dest.is_dir():
            return False
        markers = data.get("target_markers")
        if isinstance(markers, list):
            for rel in markers:
                if not isinstance(rel, str) or not (dest / rel).is_file():
                    return False
        if data.get("expect_nonempty_dest", False):
            try:
                if not any(p.name not in _SENTINEL_FILES for p in dest.iterdir()):
                    return False
            except OSError:
                return False
    if source_paths_to_check is not None:
        recorded = data.get("source_markers")
        expected = [m for p in source_paths_to_check if (m := _file_stat_marker(p)) is not None]
        if not isinstance(recorded, list) or not expected or recorded != expected:
            return False
    return True


def write_migration_sentinel(
    sentinel_path,
    config_path,
    *,
    version=MIGRATION_SENTINEL_VERSION,
    scope=MIGRATION_SENTINEL_SCOPE,
    mode="",
    source_paths_to_check=None,
    target_markers=(),
    expect_nonempty_dest=False,
):
    cfg = Path(config_path)
    if not cfg.is_file():
        return False
    try:
        st = cfg.stat()
        body = {
            "version": version,
            "scope": scope,
            "config_path": str(cfg.resolve()),
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
        }
        if mode:
            body["mode"] = mode
        if source_paths_to_check is not None:
            body["source_markers"] = [m for p in source_paths_to_check if (m := _file_stat_marker(p)) is not None]
        if target_markers:
            body["target_markers"] = list(target_markers)
        if expect_nonempty_dest:
            body["expect_nonempty_dest"] = True
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        replace_bytes(Path(sentinel_path), payload)
        return True
    except OSError:
        return False


def group_legacy_config(raw):
    """Move recognized flat keys and case aliases before the host prunes them."""
    if not isinstance(raw, dict):
        raise ValueError("expected a plugin configuration object")
    schema = read_json((ROOT / "_conf_schema.json").read_bytes())
    result = dict(raw)
    for section, spec in schema.items():
        items = spec["items"]
        keys = {name.lower(): name for name in items}
        grouped = dict(raw[section]) if isinstance(raw.get(section), dict) else {}
        for source in (grouped, result):
            for old in list(source):
                key = keys.get(old.lower())
                if not key or (source is grouped and key == old):
                    continue
                if source is result and section not in ("general", "discussion", "access", "summary", "search"):
                    if not (section == "hot_topics" and key == "fallback_proxy"):
                        continue
                value = source.pop(old)
                if key == "enable_owner_documents" and key in grouped:
                    # 3.1.0 generated two hidden True defaults on a fresh install.
                    # Preserve a single explicit setting, require opt-in for that pair.
                    if grouped[key] is True and value is True:
                        grouped[key] = False
                    continue
                # The old schema also populated empty/default aliases.
                if value is not None and grouped.get(key) in (None, "", [], items[key].get("default")):
                    grouped[key] = value
        if grouped:
            result[section] = grouped
    return result


def source_paths(host_data):
    source = host_data / "plugin_data" / LEGACY_PLUGIN
    return {
        "legacy_config": host_data / "config" / f"{LEGACY_PLUGIN}_config.json",
        **{name: source / name for name in (*LEGACY_FILES, *BILI_MATERIALS)},
        **{name: source / name for name in ("bilibot.sqlite3", "bilibot.sqlite3-wal", "bilibot.sqlite3-shm")},
        "media_config": host_data / "config" / f"{MEDIA_PLUGIN}_config.json",
        "media_cookies": host_data / "plugin_data" / MEDIA_PLUGIN / "bili_cookies.json",
    }


def fingerprint(paths):
    result = {}
    for name, path in paths.items():
        try:
            previous = path.stat()
            raw = path.read_bytes()
            after = path.stat()
        except FileNotFoundError:
            result[name] = None, None
            continue
        if (previous.st_size, previous.st_mtime_ns) != (len(raw), after.st_mtime_ns):
            raise SourceChanged("source changed during snapshot")
        result[name] = (after.st_mtime_ns, sha256(raw).digest()), raw
    return result


def replace_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".migration-", delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def timestamp(value):
    if isinstance(value, (float, int)):
        return float(value)
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError):
        return 0.0


def legacy_level(row):
    if row.get("content_analyzed") is False:
        return "metadata_only"
    return {"video_media": "visual_only", "subtitles": "audio_only",
            "transcript": "audio_only", "visual+audio": "visual+audio"}.get(
                row.get("analysis_basis"), "metadata_only"
            )


def optional_text(value):
    if not value:
        return ""
    return value if isinstance(value, str) else str(value)


def normalize_record(bvid, memory, watch):
    return {
        "bvid": bvid, "page": int(memory.get("page") or watch.get("page") or 1),
        "watched_at": timestamp(watch.get("time") or memory.get("time")),
        "title": memory.get("title") or watch.get("title"),
        "author": memory.get("owner_name") or watch.get("up_name"),
        "score": watch.get("score") or 0, "tname": memory.get("tname") or watch.get("tname"),
        "evidence_level": legacy_level(memory or watch),
        "objective_fact": optional_text(memory.get("summary") or watch.get("content_summary") or memory.get("desc")),
        "comment_vibe": optional_text(memory.get("comment_vibe") or watch.get("comment_vibe")),
        "my_reaction": optional_text(watch.get("review") or memory.get("analysis")),
    }


def legacy_actions(snapshot, sandbox):
    with TemporaryDirectory(prefix="snapshot-", dir=sandbox) as directory:
        copy = Path(directory) / "bilibot.sqlite3"
        for path in (copy, copy.with_name(copy.name + "-wal")):
            if raw := snapshot[path.name][1]:
                path.write_bytes(raw)
        if not copy.exists():
            raise FileNotFoundError("legacy action database")
        with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM actions ORDER BY updated_at,key")]


def legacy_settings(old, taste, current, access):
    result = {modern: old[legacy] for modern, legacy in SETTING_KEYS.items() if legacy in old}
    if isinstance(result.get("favorite_folder_id"), list):
        result["favorite_folder_id"] = next(iter(result["favorite_folder_id"]), "")
    if isinstance(result.get("favorite_folder_id"), str):
        result["favorite_folder_id"] = result["favorite_folder_id"].split(",")[0].strip()
    def topics(key):
        return [item.get("topic", "") if isinstance(item, dict) else item for item in taste.get(key, [])]
    for key, legacy in (("prefer_tags", "interests"), ("avoid_tags", "dislikes"), ("explore_seeds", "explore_seeds")):
        result[key] = topics(legacy)
    for name in ("OWNER_QQ_UMO", "OWNER_WECHAT_UMO"):
        if owner := str(old.get(name) or "").strip():
            result["owner_umo"] = owner
            result["owner_user_id"] = owner.rsplit(":", 1)[-1]
            break
    pools = old.get("PROACTIVE_VIDEO_POOLS")
    if isinstance(pools, str):
        pools = {piece.strip() for piece in re.split(r"[,，\s]+", pools) if piece.strip()}
    if isinstance(pools, (set, list, tuple, dict)):
        for field, aliases in (("rcmd", ("rcmd", "recommend")), ("following", ("following", "follow", "dynamic")),
                               ("search", ("search",)), ("popular", ("popular", "rank", "hot"))):
            result["source_" + field] = any(alias in pools for alias in aliases)
    result.update(current)
    settings = normalize_settings(result)
    if not settings["chat_groups"]:
        for value in access.get("allowed_groups") or []:
            group = str(value).strip()
            if not group:
                continue
            if ":GroupMessage:" not in group:
                owner_field = "owner_wechat_umo" if "chatroom" in group else "owner_qq_umo"
                platform = str(access.get(owner_field) or "").partition(":")[0]
                if platform:
                    group = f"{platform}:GroupMessage:{group}"
            settings["chat_groups"].append(group)
    return {**normalize_settings(settings), **current}


def import_history(db, seen, memory, watches, actions):
    latest = {}
    by_key = lambda bvid, page: (bvid, int(page or 1))
    for row in watches:
        key = by_key(row["bvid"], row.get("page"))
        old = latest.get(key, {})
        if (legacy_level(row) != "metadata_only", timestamp(row.get("time"))) >= (
            legacy_level(old) != "metadata_only", timestamp(old.get("time"))
        ):
            latest[key] = row
    canonical = {by_key(row.get("bvid") or bvid, row.get("page")): row for bvid, row in memory.items()}
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS legacy_records(
            source TEXT NOT NULL, record_key TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(source,record_key))""")
        db.conn.execute("CREATE TABLE IF NOT EXISTS legacy_actions(key TEXT PRIMARY KEY,payload TEXT NOT NULL)")
        for source, rows in (("seen_videos", seen.items()), ("video_memory", memory.items()), ("watch_log", enumerate(watches))):
            db.conn.executemany("INSERT OR IGNORE INTO legacy_records VALUES(?,?,?)",
                                ((source, str(key), encoded(row)) for key, row in rows))
        db.conn.executemany("INSERT OR IGNORE INTO legacy_actions VALUES(?,?)",
                            ((row["key"], encoded(row)) for row in actions))
    for bvid, page in canonical.keys() | latest.keys():
        key = bvid, page
        row = normalize_record(bvid, canonical.get(key, {}), latest.get(key, {}))
        row["page"] = page
        db.record_watch(row, migrated=True)
    active_seen = set()
    for bvid, row in seen.items():
        key = by_key(row.get("bvid") or bvid, row.get("page"))
        level = legacy_level(canonical.get(key) or latest.get(key) or {})
        if level in COMPLETE:
            active_seen.add(key)
            db.add_seen(key[0], timestamp(row.get("last_related_at")), page=key[1], evidence_level=level)
    for row in actions:
        kind = ACTION_KINDS.get(row["kind"])
        if kind:
            status = {"succeeded": "done", "unknown": "attempted"}.get(row["state"], "failed")
            db.add_action(kind, row["target_id"] or "", status=status,
                          at=row["finished_at"] or row["updated_at"],
                          payload={"legacy_state": row["state"]}, operation_key="legacy:" + row["key"])
    return canonical.keys() | latest.keys(), active_seen


def _verify_search(db, queries):
    for query, expected in queries.items():
        offset = 0
        while expected:
            hits = db.recall(query=query, limit=200, offset=offset)
            expected.difference_update((row["bvid"], row["page"]) for row in hits)
            if len(hits) < 200 or offset >= 1_000_000:
                break
            offset += len(hits)
        if expected:
            raise ValueError("full-text reconciliation failed")


def verify_migration(db, snapshot, cookies, seen, memory, watches, actions, canonical, expected_seen):
    expected = {"seen_videos": seen, "video_memory": memory,
                "watch_log": {str(i): row for i, row in enumerate(watches)}}
    for source, rows in expected.items():
        loaded = {key: json.loads(payload) for key, payload in db.conn.execute(
            "SELECT record_key,payload FROM legacy_records WHERE source=?", (source,))}
        if loaded != rows:
            raise ValueError("legacy record reconciliation failed")
    action_rows = {key: json.loads(payload) for key, payload in db.conn.execute("SELECT key,payload FROM legacy_actions")}
    if action_rows != {row["key"]: row for row in actions}:
        raise ValueError("legacy action reconciliation failed")
    active_seen = {(row[0], row[1]) for row in db.conn.execute("SELECT bvid,page FROM seen_videos")}
    if active_seen != expected_seen:
        raise ValueError("seen evidence reconciliation failed")
    memory_rows = {(row[0], row[1]) for row in db.conn.execute("SELECT bvid,page FROM watch_memory")}
    if memory_rows != canonical:
        raise ValueError("memory reconciliation failed")
    if getattr(db, "_has_fts5", True) and db.conn.execute("SELECT count(*) FROM watch_fts").fetchone()[0] != len(canonical):
        raise ValueError("full-text index size mismatch")
    queries = defaultdict(set)
    for bvid, page in canonical:
        queries[bvid].add((bvid, page))
    chinese = 0
    for row in db.conn.execute("SELECT bvid,page,title FROM watch_memory ORDER BY watched_at DESC"):
        if match := re.search(r"[\u3400-\u9fff]{2,}", row[2]):
            queries[match[0]].add((row[0], row[1]))
            chinese += 1
    _verify_search(db, queries)
    root = db.data_dir
    if ((root / "watch_log.json").read_bytes() != snapshot["watch_log.json"][1]
            or (root / "taste_profile.json").read_bytes() != snapshot["taste_profile.json"][1]
            or read_json((root / "bili_cookies.json").read_bytes()) != cookies):
        raise ValueError("export reconciliation failed")
    if db.export_watch_log() != watches:
        raise ValueError("runtime export reconciliation failed")
    replace_bytes(root / "watch_log.json", snapshot["watch_log.json"][1])
    return {"seen": len(seen), "active_seen": len(active_seen), "video_memory": len(memory),
            "watch_log": len(watches), "canonical": len(canonical),
            "actions": len(actions), "fts_bv": len(canonical), "fts_chinese": chinese,
            "credentials_match": True, "taste_exact": True, "watch_log_exact": True}


def _migrate_bili(host_data, destination, target_config, *, dry_run, snapshot=None):
    paths = source_paths(host_data)
    source_dir = paths["seen_videos.json"].parent
    if (destination.is_relative_to(source_dir) or target_config.is_relative_to(source_dir)
            or target_config == paths["legacy_config"]):
        raise ValueError("migration would write to the source")
    if dry_run and (destination.is_relative_to(host_data) or target_config.is_relative_to(host_data)):
        raise ValueError("dry run destination must be outside the host data tree")
    if snapshot is None:
        snapshot = fingerprint({key: path for key, path in paths.items() if not key.startswith("media_")})
    raw = {key: value[1] for key, value in snapshot.items()}
    old = read_json(raw["legacy_config"])
    seen, memory, watches, taste = (read_json(raw[name]) for name in LEGACY_FILES)
    cookies = {key: str(old[legacy]).strip() for key, legacy in COOKIE_KEYS.items() if old.get(legacy)}
    if not all(cookies.get(key) for key in ("SESSDATA", "bili_jct", "DedeUserID", "refresh_token")):
        raise ValueError("legacy Bilibili credentials incomplete")
    media_cookies = raw.get("media_cookies")
    if not dry_run and paths["media_cookies"].is_file():
        media_cookies = paths["media_cookies"].read_bytes()
    if media_cookies:
        current_cookies = read_json(media_cookies)
        for key in ("buvid3", "buvid4"):
            if not cookies.get(key) and (value := str(current_cookies.get(key) or "").strip()):
                cookies[key] = value
    existing = raw.get("media_config")
    if not dry_run:
        current_config = target_config if target_config.is_file() else paths["media_config"]
        if current_config.is_file():
            existing = current_config.read_bytes()
    config = group_legacy_config(read_json(existing)) if existing else {}
    access = config.setdefault("access", {})
    for field, legacy in (("owner_qq_umo", "OWNER_QQ_UMO"), ("owner_wechat_umo", "OWNER_WECHAT_UMO")):
        existing_owner = (access.get(legacy) or config.get(field) or config.get(legacy)
                          or (config.get("tieba_dive") or {}).get(legacy)
                          or (config.get("tieba_dive") or {}).get(field))
        if not access.get(field) and (owner := existing_owner or old.get(legacy)):
            access[field] = owner
    config["bili_surf"] = legacy_settings(old, taste, config.get("bili_surf") or {}, access)
    destination.mkdir(parents=True, exist_ok=True)
    with SurfStore(destination) as db:
        if previous := db.get("legacy_migration"):
            require_config_section(target_config, "bili_surf")
            if dry_run:
                current_paths = fingerprint(paths)
                if any(previous_value[0] != current_paths[key][0] for key, previous_value in snapshot.items()):
                    raise SourceChanged("source changed during migration")
            return {**previous, "already_migrated": True}
        actions = legacy_actions(snapshot, destination)
        canonical, expected_seen = import_history(db, seen, memory, watches, actions)
        for name in ("taste_profile.json", "watch_log.json"):
            replace_bytes(destination / name, raw[name])
        for name in BILI_MATERIALS:
            if raw[name] is not None:
                replace_bytes(destination / name, raw[name])
                if (destination / name).read_bytes() != raw[name]:
                    raise ValueError("Bilibili material reconciliation failed")
        replace_bytes(destination / "bili_cookies.json", encoded(cookies).encode("utf-8"))
        replace_bytes(target_config, encoded(config).encode("utf-8"))
        result = verify_migration(db, snapshot, cookies, seen, memory, watches, actions, canonical, expected_seen)
        if read_json(target_config.read_bytes()) != config:
            raise ValueError("config reconciliation failed")
        current = fingerprint({key: paths[key] for key in snapshot})
        if any(value[0] != current[key][0] for key, value in snapshot.items()):
            raise SourceChanged("source changed during migration")
        result.update(source_unchanged=True, source_files=sum(value is not None for value, _ in snapshot.values()))
        db.set("legacy_migration", result)
        return result



def tieba_sources(host_data):
    source = host_data / "plugin_data" / TIEBA_PLUGIN
    gallery = source / "drawn_gallery"
    files = {name: source / name for name in (*TIEBA_FILES, TIEBA_DB, TIEBA_DB + "-wal", TIEBA_DB + "-shm")}
    files.update({path.relative_to(source).as_posix(): path for path in gallery.rglob("*")
                  if path.is_file() and not any(piece.startswith(".") for piece in path.relative_to(gallery).parts)})
    files["config"] = host_data / "config" / f"{TIEBA_PLUGIN}_config.json"
    return files


def table_counts(db):
    tables = [name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]
    return {name: db.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
            for name in tables}


def backup_tieba(snapshot, output, scratch):
    source = scratch / TIEBA_DB
    source.write_bytes(snapshot[TIEBA_DB][1])
    if wal := snapshot[TIEBA_DB + "-wal"][1]:
        source.with_name(source.name + "-wal").write_bytes(wal)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        counts = table_counts(db)
        with closing(sqlite3.connect(output)) as target:
            db.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone() != ("ok",) or table_counts(target) != counts:
                raise ValueError("Tieba database reconciliation failed")
            target.execute("PRAGMA journal_mode=DELETE").fetchone()
    return counts


def source_matches(host_data, snapshot):
    current = fingerprint(tieba_sources(host_data))
    return {key: entry[0] for key, entry in current.items()} == {key: entry[0] for key, entry in snapshot.items()}


def require_config_section(path, section):
    if not path.is_file():
        raise ValueError("migration receipt has no target config")
    config = read_json(path.read_bytes())
    if not isinstance(config, dict) or not isinstance(config.get(section), dict):
        raise ValueError("migration receipt has no target config section")


def tieba_config(snapshot):
    config = read_json(snapshot["config"][1])
    if not isinstance(config, dict):
        raise ValueError("legacy Tieba config must be an object")
    return config


def previous_tieba_migration(target, target_config):
    if not target.exists():
        return None
    receipt = target / TIEBA_RECEIPT
    if not receipt.is_file():
        raise FileExistsError("Tieba destination already exists without a migration receipt")
    existing = read_json(receipt.read_bytes())
    if not isinstance(existing, dict) or not existing.get("source_unchanged") or not (target / TIEBA_DB).is_file():
        raise ValueError("invalid Tieba migration receipt")
    require_config_section(target_config, "tieba_dive")
    return existing


def migrate_tieba(host_data, destination, target_config, snapshot):
    target = destination / "tieba_dive"
    if (existing := previous_tieba_migration(target, target_config)) is not None:
        if not source_matches(host_data, snapshot):
            raise SourceChanged("Tieba source changed during verification")
        return existing, True

    config = group_legacy_config({"tieba_dive": tieba_config(snapshot)})["tieba_dive"]
    gallery_files = sorted(name for name in snapshot if name.startswith("drawn_gallery/"))
    with TemporaryDirectory(prefix="tieba-migration-", dir=destination) as folder:
        scratch = Path(folder)
        pending = scratch / "payload"
        pending.mkdir()
        counts = backup_tieba(snapshot, pending / TIEBA_DB, scratch)
        for name in (*TIEBA_FILES, *gallery_files):
            digest, data = snapshot[name]
            replace_bytes(pending / name, data)
            if sha256((pending / name).read_bytes()).digest() != digest[1]:
                raise ValueError("Tieba file reconciliation failed")
        credentials = read_json((pending / "credentials.json").read_bytes())
        original = read_json(snapshot["credentials.json"][1])
        bduss = credentials.get("BDUSS")
        if not isinstance(bduss, str) or not bduss or sha256(bduss.encode()).digest() != sha256(original["BDUSS"].encode()).digest():
            raise ValueError("Tieba credential reconciliation failed")
        result = {
            "tables": counts,
            "credentials_match": True,
            "gallery_files": len(gallery_files),
            "gallery_images": sum(Path(name).suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp"}
                                  for name in gallery_files),
            "gallery_exact": True,
            "config_keys": len(config),
            "source_unchanged": True,
            "source_files": sum(identity is not None for identity, _ in snapshot.values()),
        }
        replace_bytes(pending / TIEBA_RECEIPT, encoded(result).encode("utf-8"))
        if not source_matches(host_data, snapshot):
            raise SourceChanged("Tieba source changed during migration")

        previous = target_config.read_bytes()
        combined = read_json(previous)
        config = {**config, **(combined.get("tieba_dive") or {})}
        combined["tieba_dive"] = config
        replace_bytes(target_config, encoded(combined).encode("utf-8"))
        try:
            if read_json(target_config.read_bytes()).get("tieba_dive") != config:
                raise ValueError("Tieba configuration reconciliation failed")
            pending.rename(target)
        except BaseException:
            replace_bytes(target_config, previous)
            raise
    return result, False


def _migrate_pair(host_data, destination, target_config, *, dry_run):
    bili_before = fingerprint(source_paths(host_data))
    snapshot = fingerprint(tieba_sources(host_data))
    for name in ("config", TIEBA_DB, *TIEBA_FILES):
        if snapshot[name][0] is None:
            raise FileNotFoundError("legacy Tieba data is incomplete")
    tieba_config(snapshot)
    previous_tieba_migration(destination / "tieba_dive", target_config)
    bili = _migrate_bili(host_data, destination, target_config, dry_run=dry_run, snapshot=bili_before)
    tieba, already_migrated = migrate_tieba(host_data, destination, target_config, snapshot)
    current = fingerprint(source_paths(host_data))
    if any(entry[0] != current[key][0] for key, entry in bili_before.items()):
        raise SourceChanged("Bilibili source changed during dual-source verification")
    bili_migrated = bili.pop("already_migrated", False)
    result = {**bili, "tieba": tieba}
    if bili_migrated and already_migrated:
        result["already_migrated"] = True
    return result


def _tree(directory, *, ignore_sentinels=False):
    """Compare regular files without loading whole browser profiles into memory."""
    result = {}
    for path in directory.rglob("*"):
        if ignore_sentinels and path.parent == directory and path.name in _SENTINEL_FILES:
            continue
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("linked migration entry")
        name = path.relative_to(directory)
        if path.is_dir():
            result[name] = None
        elif path.is_file():
            with path.open("rb") as stream:
                result[name] = file_digest(stream, "sha256").digest()
        else:
            raise ValueError("unsupported migration entry")
    return result


def _migrate_dsh(source, config, destination, target_config):
    if not source.is_dir() or not config.is_file():
        raise FileNotFoundError("legacy media data or configuration missing")
    before = _tree(source)
    original = config.read_bytes()
    old = read_json(original)
    settings = group_legacy_config(old)
    result = {"source_unchanged": True, "source_files": sum(v is not None for v in before.values())}
    has_dest_data = any(p.name not in _SENTINEL_FILES for p in destination.iterdir())
    if target_config.exists() or has_dest_data:
        if target_config.is_file() and read_json(target_config.read_bytes()) == settings and _tree(destination, ignore_sentinels=True) == before:
            return {**result, "already_migrated": True}
        raise FileExistsError("media destination already contains different data")
    shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True)
    replace_bytes(target_config, original if old == settings else encoded(settings).encode())
    if _tree(destination, ignore_sentinels=True) != before or read_json(target_config.read_bytes()) != settings:
        raise ValueError("media snapshot reconciliation failed")
    if _tree(source) != before or config.read_bytes() != original:
        raise SourceChanged("media source changed during migration")
    return result


def _staged(host_data, destination, target_config, *, dry_run, bili_only=False, snapshot=None):
    host_data, destination, target_config = (Path(path).resolve() for path in (host_data, destination, target_config))
    dsh_dirs, dsh_configs = [], []
    for plugin in (LEGACY_PLUGIN, TIEBA_PLUGIN, *DSH_PLUGINS):
        source_dir = (host_data / "plugin_data" / plugin).resolve()
        source_config = (host_data / "config" / f"{plugin}_config.json").resolve()
        if (destination.is_relative_to(source_dir) or source_dir.is_relative_to(destination)
                or source_config.is_relative_to(destination) or target_config.is_relative_to(source_dir)
                or target_config == source_config):
            raise ValueError("migration would write to the source")
        if plugin in DSH_PLUGINS:
            if source_dir.exists():
                dsh_dirs.append(source_dir)
            if source_config.exists():
                dsh_configs.append(source_config)
    if dry_run and (destination.is_relative_to(host_data) or target_config.is_relative_to(host_data)):
        raise ValueError("dry run destination must be outside the host data tree")
    if target_config.is_relative_to(destination) or destination.is_relative_to(target_config):
        raise ValueError("use separate plugin data and config paths")
    if not bili_only and (dsh_dirs or dsh_configs):
        if not (dsh_dirs and dsh_configs):
            raise FileNotFoundError("incomplete legacy media source")
        if len(dsh_dirs) > 1 or len(dsh_configs) > 1:
            raise ValueError("multiple legacy media sources")

    sentinel_mode = "dsh" if dsh_dirs else "pair"
    sentinel_sources = (
        [dsh_configs[0]]
        if dsh_dirs
        else [host_data / "config" / f"{LEGACY_PLUGIN}_config.json", host_data / "config" / f"{TIEBA_PLUGIN}_config.json"]
    )
    sentinel_targets = () if dsh_dirs else ("bili_surf.sqlite3", f"tieba_dive/{TIEBA_DB}", f"tieba_dive/{TIEBA_RECEIPT}")

    if not bili_only and not dry_run and sentinel_matches(
        destination / MIGRATION_SENTINEL_FILE,
        target_config,
        destination=destination,
        mode=sentinel_mode,
        source_paths_to_check=sentinel_sources,
    ):
        return {"already_migrated": True, "sentinel_skipped": True}

    destination.parent.mkdir(parents=True, exist_ok=True)
    target_config.parent.mkdir(parents=True, exist_ok=True)
    with (TemporaryDirectory(prefix=".migration-", dir=destination.parent) as work,
          TemporaryDirectory(prefix=".migration-", dir=target_config.parent) as settings):
        pending = Path(work) / "data"
        # Keep the previous tree outside automatic cleanup until the swap or
        # rollback succeeds, even when a second filesystem operation fails.
        backup = Path(work).with_suffix(".previous")
        config = Path(settings) / "config.json"
        previous = _tree(destination) if destination.exists() else None
        previous_config = target_config.read_bytes() if target_config.exists() else None
        if previous is not None:
            shutil.copytree(destination, pending, symlinks=True)
        else:
            pending.mkdir()
        if previous_config is not None:
            replace_bytes(config, previous_config)
        if bili_only:
            result = _migrate_bili(host_data, pending, config, dry_run=dry_run, snapshot=snapshot)
        elif dsh_dirs:
            result = _migrate_dsh(dsh_dirs[0], dsh_configs[0], pending, config)
        else:
            result = _migrate_pair(host_data, pending, config, dry_run=dry_run)
        if result.get("already_migrated"):
            if not bili_only and not dry_run:
                write_migration_sentinel(
                    destination / MIGRATION_SENTINEL_FILE,
                    target_config,
                    mode=sentinel_mode,
                    source_paths_to_check=sentinel_sources,
                    target_markers=sentinel_targets,
                    expect_nonempty_dest=bool(result.get("source_files", 0) > 0) if dsh_dirs else True,
                )
            return result
        if (previous != (_tree(destination) if destination.exists() else None)
                or previous_config != (target_config.read_bytes() if target_config.exists() else None)):
            raise SourceChanged("destination changed during migration")
        # Each rename stays on the target filesystem. If the config swap fails,
        # undo the directory swap before disposing of the staging area.
        if previous is not None:
            os.replace(destination, backup)
        try:
            os.replace(pending, destination)
            try:
                os.replace(config, target_config)
            except BaseException:
                os.replace(destination, pending)
                raise
        except BaseException:
            if previous is not None:
                os.replace(backup, destination)
            raise
        if previous is not None:
            os.replace(backup, Path(work) / "previous")
        if not bili_only and not dry_run:
            write_migration_sentinel(
                destination / MIGRATION_SENTINEL_FILE,
                target_config,
                mode=sentinel_mode,
                source_paths_to_check=sentinel_sources,
                target_markers=sentinel_targets,
                expect_nonempty_dest=bool(result.get("source_files", 0) > 0) if dsh_dirs else True,
            )
        return result


def migrate_bili(host_data, destination, target_config, *, dry_run, snapshot=None):
    return _staged(host_data, destination, target_config, dry_run=dry_run, bili_only=True, snapshot=snapshot)


def migrate(host_data, destination, target_config, *, dry_run=False):
    return _staged(host_data, destination, target_config, dry_run=dry_run)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-data", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--target-config", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        result = migrate(args.host_data, args.destination, args.target_config, dry_run=args.dry_run)
    except (OSError, TypeError, ValueError, KeyError, AttributeError, sqlite3.Error, RuntimeError) as exc:
        print("migration failed (" + type(exc).__name__ + ")")
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
