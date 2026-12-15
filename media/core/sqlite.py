"""Connections for plugin-owned ledgers and read-only host databases."""

import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock


_wal_init = Lock()


def connect(path, *, shared=False):
    # sqlite3's timeout sets busy_timeout. Keep event-loop lookups short.
    db = sqlite3.connect(path, timeout=5 if shared else 0.25, check_same_thread=not shared)
    try:
        # Concurrent journal conversions can fail immediately, bypassing busy_timeout.
        with _wal_init:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
        if shared:
            db.execute("PRAGMA synchronous=NORMAL")
        db.row_factory = sqlite3.Row
        return db
    except BaseException:
        db.close()
        raise


def readonly(path, *, timeout=0.25):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout))
