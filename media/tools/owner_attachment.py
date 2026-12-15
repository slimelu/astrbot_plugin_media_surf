"""Owner attachment gate and bounded copy into the MCP inbox."""

import os
from pathlib import Path
import re
import stat
from threading import Timer
import time
from uuid import uuid4


SUFFIXES = {".pdf", ".docx", ".xlsx", ".xls", ".txt", ".md", ".csv", ".pptx"}
MAX_BYTES = 20 * 1024**2
TTL = 900
INBOX = "media_surf_owner_documents"
INBOX_NAME = re.compile(
    r"[a-f0-9]{32}\.(?:" + "|".join(suffix[1:] for suffix in sorted(SUFFIXES)) + r"|part)"
)


def qq_source(temp_dir, path):
    try:
        path = Path(path)
        resolved = path.resolve(strict=True)
        if (
            resolved.parent == temp_dir.resolve(strict=True)
            and path == resolved
            and resolved.suffix.lower() in SUFFIXES
            and resolved.is_file()
        ):
            return resolved
    except (OSError, ValueError):
        pass
    return None


def wechat_source(accounts, path):
    if not isinstance(path, str):
        return None
    try:
        path = Path(path)
        resolved = path.resolve(strict=True)
        parts = resolved.relative_to(accounts.resolve(strict=True)).parts
        if (
            parts[-4:-2] in (("msg", "file"), ("FileStorage", "File"))
            and re.fullmatch(r"\d{4}-\d{2}", parts[-2])
            and path == resolved and resolved.suffix.lower() in SUFFIXES and resolved.is_file()
        ):
            return resolved
    except (OSError, ValueError):
        pass
    return None


def _expire(path, schedule=True):
    try:
        if path.parent.resolve(strict=True) != path.parent.absolute():
            return
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return
        remaining = info.st_mtime + TTL - time.time()
        if remaining <= 0:
            path.unlink()
        elif schedule:
            if os.name != "nt" and stat.S_IMODE(info.st_mode) != 0o600:
                path.chmod(0o600)
            # stash runs in a worker thread without an asyncio event loop.
            timer = Timer(remaining, _expire, args=(path,))
            timer.daemon = True
            timer.start()
    except OSError:
        # Already removed or temporarily open on Windows. A later sweep can retry.
        pass


def cleanup_inbox(inbox, *, startup=False):
    try:
        if inbox.resolve(strict=True) != inbox.absolute():
            return
        if startup and os.name != "nt":
            inbox.chmod(0o700)
        for path in inbox.iterdir():
            if INBOX_NAME.fullmatch(path.name):
                _expire(path, schedule=startup)
    except OSError:
        pass


def stash(inbox, document):
    if document.suffix.lower() not in SUFFIXES:
        raise ValueError("unsupported attachment")
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    if inbox.resolve(strict=True) != inbox.absolute():
        raise ValueError("invalid inbox")
    if os.name != "nt":
        inbox.chmod(0o700)
    cleanup_inbox(inbox)
    stem = uuid4().hex
    target = inbox / (stem + document.suffix.lower())
    pending = inbox / (stem + ".part")
    try:
        with document.open("rb") as source, open(
            pending, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)
        ) as output:
            size = 0
            for block in iter(lambda: source.read(256 * 1024), b""):
                size += len(block)
                if size > MAX_BYTES:
                    raise ValueError("attachment too large")
                output.write(block)
            if not size:
                raise ValueError("empty attachment")
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    _expire(target)
    return target.name
