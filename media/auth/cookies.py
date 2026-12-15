"""Atomic Bilibili cookie persistence."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

from ..core.logging import get_logger

logger = get_logger("MediaSurf/Cookies")

REQUIRED_COOKIE_KEY = "SESSDATA"
AUTH_FIELDS = (REQUIRED_COOKIE_KEY, "bili_jct", "DedeUserID", "refresh_token")


def credential_key(cookies: Mapping[str, str]) -> str:
    if not cookies.get(REQUIRED_COOKIE_KEY):
        return ""
    fields = [cookies.get(key, "") for key in AUTH_FIELDS]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def device_cookies(cookies: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key in ("buvid3", "buvid4")
            if isinstance(value := cookies.get(key), str) and value
            and not any(char in value for char in ";\r\n")}


def http_cookies(cookies: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in cookies.items()
            if key and key != "refresh_token" and not key.startswith("_") and value
            and all(char.isascii() and (char.isalnum() or char == "_") for char in key)
            and not any(char in value for char in ";\r\n")}


class CookieJar:
    """File-backed cookie store with atomic write semantics."""

    def __init__(self, data_dir: str | Path) -> None:
        self._path = Path(data_dir) / "bili_cookies.json"
        self._cookies: dict[str, str] = {}
        self._load()

    def save(self, cookies: Mapping[str, str]) -> bool:
        clean = {k: str(v) for k, v in cookies.items() if v}
        if not clean.get(REQUIRED_COOKIE_KEY):
            logger.warning("Skipping save: missing SESSDATA")
            return False
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(clean)
            with self._path.open("r", encoding="utf-8") as stream:
                if json.load(stream) != clean:
                    return False
        except (OSError, ValueError) as exc:
            logger.warning("Atomic cookie write or read failed: %s", type(exc).__name__)
            return False
        self._cookies = clean
        logger.info("Bilibili cookies saved")
        return True

    def get(self) -> dict[str, str]:
        return dict(self._cookies)

    def is_logged_in(self) -> bool:
        return bool(self._cookies.get(REQUIRED_COOKIE_KEY))

    def clear(self) -> bool:
        self._cookies = {}
        if not self._path.exists():
            return True
        erased = False
        try:
            self._atomic_write({})
            erased = True
        except OSError as exc:
            logger.warning("Cookie file reset failed: %s", type(exc).__name__)
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Cookie file removal failed: %s", type(exc).__name__)
            return erased
        return True

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, ValueError, RecursionError) as exc:
            logger.warning("Cookie load failed: %s", type(exc).__name__)
            return
        if not isinstance(data, dict):
            logger.warning("Cookie file format invalid; ignoring")
            return
        if data.get(REQUIRED_COOKIE_KEY):
            self._cookies = {k: str(v) for k, v in data.items() if v}
            logger.info("Bilibili cookies loaded")

    def _atomic_write(self, data: Mapping[str, str]) -> None:
        directory = self._path.parent
        fd, name = tempfile.mkstemp(dir=directory, prefix=".cookies.", suffix=".tmp")
        temp_path = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                json.dump(data, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(temp_path, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                temp_path.unlink()
            raise
        # tighten permissions; harmless on Windows where chmod is a stub
        with contextlib.suppress(OSError):
            os.chmod(self._path, 0o600)
