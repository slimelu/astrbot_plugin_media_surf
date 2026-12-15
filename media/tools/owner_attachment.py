"""Owner attachment gate and bounded copy into the MCP inbox."""

from pathlib import Path
import re
import stat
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


def stash(inbox, document):
    if document.suffix.lower() not in SUFFIXES:
        raise ValueError("unsupported attachment")
    inbox.mkdir(parents=True, exist_ok=True)
    if inbox.resolve(strict=True) != inbox.absolute():
        raise ValueError("invalid inbox")
    now = time.time()
    for path in inbox.iterdir():
        try:
            if INBOX_NAME.fullmatch(path.name):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and now - info.st_mtime > TTL:
                    path.unlink()
        except OSError:
            continue
    stem = uuid4().hex
    target = inbox / (stem + document.suffix.lower())
    pending = inbox / (stem + ".part")
    try:
        with document.open("rb") as source, pending.open("xb") as output:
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
    return target.name
